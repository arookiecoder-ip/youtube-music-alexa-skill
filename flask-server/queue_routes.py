"""Queue playback, insertion, removal, reordering and shuffle."""

from flask import jsonify
from flask import request
import asyncio
import secrets
import time


def register_queue_routes(app, runtime):
    @app.route("/alexa/shuffle_queue/", methods=["POST"])
    def alexa_shuffle_queue():
        """Shuffle the queue while keeping the currently playing song in place.
        Updates now_playing and triggers lazy pre-download for the new order."""
        import random as _random
        cur = runtime._get_now_playing()
        queue = list(cur.get('queue') or [])
        queue_index = cur.get('queue_index', -1)
        if len(queue) <= 1:
            return jsonify({'ok': True, 'queue': queue, 'queue_index': queue_index})

        # Pull the current song out, shuffle the rest, put it back
        if 0 <= queue_index < len(queue):
            current = queue.pop(queue_index)
            _random.shuffle(queue)
            queue.insert(0, current)  # current song goes to front
            new_index = 0
        else:
            _random.shuffle(queue)
            new_index = queue_index

        # The web remote chose this order; mark it authoritative until the skill's
        # next 'started' snapshot agrees with it (see alexa_state_event).
        runtime._update_now_playing(queue=queue, queue_index=new_index,
                            queue_web_dirty=True)
        # Re-trigger lazy pre-download in the new order
        runtime._prewarm_queue_audio(queue, current_index=new_index, limit=4)
        if runtime._jam_guest():
            return jsonify({'ok': True, 'queue_index': new_index})
        return jsonify({'ok': True, 'queue': queue, 'queue_index': new_index})

    @app.route("/alexa/play_queue/", methods=["POST"])
    def alexa_play_queue():
        runtime._playback_failover_budget.reset()
        body = request.get_json(silent=True) or {}

        # Claim the intent before any slow work (playlist expansion below can take
        # seconds). A superseded click must not expand a playlist, install a queue,
        # move now-playing, dispatch to Alexa, or record a listen -- otherwise the
        # Echo plays every song in a rapid-click burst and the UI replays them.
        _intent_seq = runtime._play_intent_seq_arg(body)
        if not runtime._claim_play_intent(runtime._effective_serial(body.get("serial")), _intent_seq, body.get("intent_client")):
            runtime.logger.info("play_queue: ignoring superseded click (intent_seq=%s)", _intent_seq)
            return jsonify({'ok': True, 'superseded': True})

        if body.get('serial'):
            runtime._claim_alexa_output(runtime._effective_serial(body.get('serial')))

        _intent_queue_session = str(body.get('queue_session_id') or secrets.token_hex(16))[:128]
        queue_items = body.get('queue_items')
        playlist_id = str(body.get('playlist_id') or '').strip()
        if playlist_id.startswith('VL'):
            playlist_id = playlist_id[2:]
        # A playlist row can start playback from any of its tracks. Resolve its
        # complete contents here (including pages the browser has not loaded), so
        # that selecting one song never degrades into a single-song radio queue.
        if playlist_id:
            try:
                queue_items = asyncio.run(runtime.Supporting.get_playlist_tracks(playlist_id))
            except Exception:
                runtime.logger.exception("play_queue: failed to load playlist %s", playlist_id)
                return runtime.error_response('Could not load playlist tracks', 502)
        if isinstance(queue_items, list):
            if len(queue_items) > 5000:
                return runtime.error_response('queue_items exceeds 5000', 400)

            validated_items = []
            for raw_item in queue_items:
                # Keep compatibility with the original list-of-video-ids payload,
                # while allowing collection callers to install rich metadata in a
                # single atomic request.  Atomic installation prevents the radio
                # builder from racing a sequence of queue_add calls.
                if isinstance(raw_item, str):
                    item = {'video_id': raw_item, 'title': raw_item}
                elif isinstance(raw_item, dict):
                    item = raw_item
                else:
                    return runtime.error_response('invalid videoId in queue_items', 400)
                vid = str(item.get('video_id') or item.get('videoId') or '').strip()
                if not runtime._valid_video_id(vid):
                    # Rich collection payloads can contain unavailable/private
                    # rows with no usable video id. Skip only that row rather than
                    # rejecting every playable track in the album/playlist.
                    if isinstance(raw_item, dict):
                        continue
                    return runtime.error_response('invalid videoId in queue_items', 400)
                artists = item.get('artists') or []
                artist = item.get('artist') or ''
                if not artist and isinstance(artists, list):
                    artist = ', '.join(
                        str(a.get('name') if isinstance(a, dict) else a)
                        for a in artists if a
                    )
                thumbnail = item.get('thumbnail') or item.get('thumbnails') or ''
                try:
                    duration_ms = int(item.get('duration_ms') or 0)
                except (TypeError, ValueError):
                    duration_ms = 0
                artist, artist_entries = runtime._track_artist_fields(dict(item, artist=artist))
                validated_items.append({
                    'video_id': vid,
                    'title': str(item.get('title') or vid),
                    'artist': artist,
                    'artists': artist_entries,
                    'thumbnail': runtime._thumbnail_url(thumbnail),
                    'duration_ms': duration_ms,
                })

            if not validated_items:
                return runtime.error_response('queue_items is empty', 400)

            if body.get('shuffle'):
                import random as _random
                _random.shuffle(validated_items)

            target_idx = 0
            target_video_id = str(body.get('target_video_id') or '').strip()
            matched_target = False
            if target_video_id:
                matching_index = next((i for i, item in enumerate(validated_items)
                                       if item['video_id'] == target_video_id), None)
                if matching_index is not None:
                    target_idx = matching_index
                    matched_target = True
            if not matched_target:
                try:
                    requested_index = int(body.get('start_index') or 0)
                except (TypeError, ValueError):
                    requested_index = 0
                if 0 <= requested_index < len(validated_items):
                    target_idx = requested_index

            first = validated_items[target_idx]
            with runtime._np_lock:
                runtime._now_playing['_alexa_auth_blocked'] = False
            runtime._update_now_playing(queue_session_id=_intent_queue_session, playing=False, playback_processing=True,
                                title=first['title'], artist=first['artist'],
                                artists=first.get('artists', []),
                                thumbnail=first['thumbnail'], video_id=first['video_id'],
                                duration_ms=first['duration_ms'], position_ms=0,
                                playback_confirmed=False,
                                queue=validated_items, queue_index=target_idx,
                                # The web remote installed this queue; it is
                                # authoritative until the skill's next snapshot
                                # agrees (see alexa_state_event).
                                queue_web_dirty=True)

            serial = runtime._effective_serial(body.get("serial"))
            if serial:
                # Captured *after* the _update_now_playing above, so this is the
                # generation for this track: a later click supersedes it and this
                # download drops instead of competing with the newer one.
                generation = runtime._current_playback_generation()
                runtime._ensure_audio_ready_for_play(first['video_id'], wait=False,
                                            generation=generation)
                # Coalesced: a rapid click burst sends one trigger phrase for the
                # song the user landed on, instead of one per click (which made the
                # Echo play every song in the burst in turn).
                replaced = runtime._schedule_play_dispatch(serial, first['video_id'])
                if replaced:
                    runtime.logger.info("play_queue: coalesced pending dispatch %s -> %s",
                                replaced, first['video_id'])
                if not runtime._jam_guest():
                    runtime._record_listen(first['video_id'], first['title'],
                                   first['artist'], first['thumbnail'])
                runtime._prewarm_queue_audio(validated_items, target_idx)

            response = {
                'ok': True,
                'queue_index': target_idx,
                'now_playing': first,
            }
            # Bulk installs (Play All / shuffle on very large playlists) pay for
            # the full queue three times: request upload, server validation, and
            # this response echoed back. Clients that already hold the tracks
            # (they just uploaded them) can opt out of the echo: the queue is
            # still installed in full, only the response stays small.
            if body.get('brief_response'):
                response['queue_count'] = len(validated_items)
            else:
                response['queue'] = validated_items
            return jsonify(response)

        serial = runtime._effective_serial(body.get("serial"))
        video_id = body.get("video_id")
        # Set by callers that are about to append more tracks right after this call
        # (e.g. "Play All"/shuffle-play on a saved playlist) -- suppresses the
        # auto radio-queue build below, which otherwise races the client's
        # subsequent queue_add calls: seeing a still-single-item queue, it mistakes
        # the playlist-in-progress for a bare single-track play and overwrites it
        # with generated recommendations instead of the rest of the playlist.
        suppress_radio = bool(body.get("suppress_radio"))
        # "Play Radio" on a track already sitting in the current queue: the whole
        # point is to replace that queue with a fresh one seeded from just this
        # track, so it must skip the "already in queue, reuse as-is" branch below
        # (which otherwise left the old queue untouched and _refresh_radio_queue's
        # own "queue already looks fine" shortcut then made the rebuild a no-op).
        force_radio = bool(body.get("force_radio"))
        if not serial or not video_id:
            return runtime.error_response('missing "serial" or "video_id"', 400)
        if not runtime._valid_video_id(video_id):
            return runtime.error_response('invalid "video_id"', 400)

        with runtime._np_lock:
            runtime._now_playing['_alexa_auth_blocked'] = False

        cur = runtime._get_now_playing()
        # The snapshot is shallow. Do not edit a queue currently being served
        # to a polling client, or bypass the queue revision check.
        queue = list(cur.get('queue') or [])
        # A song can appear more than once in the queue (added twice, or a repeat
        # elsewhere in a playlist). Matching by video_id alone always resolves to
        # the *first* occurrence, so clicking a later duplicate would silently
        # play/highlight the earlier one instead. When the client knows exactly
        # which row was clicked, it passes queue_index -- use that (after
        # confirming it still points at this video_id; the queue can shift
        # between the client's last snapshot and this request) and only fall back
        # to the by-id search otherwise.
        item = None
        # Search/library and playlist fast starts install a fresh queue, even when
        # their first video already occurs in the previous queue.
        if (not force_radio and not body.get("new_queue")
                and not (suppress_radio and body.get("queue_index") is None)):
            try:
                queue_index = int(body.get("queue_index"))
            except (TypeError, ValueError):
                queue_index = None
            if queue_index is not None and 0 <= queue_index < len(queue) and queue[queue_index].get('video_id') == video_id:
                item = queue[queue_index]
            if item is None:
                item = next((q for q in queue if q.get('video_id') == video_id), None)
        if not item:
            # The web remote's search results pass their metadata along, so a
            # fresh play doesn't need a blocking ytmusic lookup here.
            title = str(body.get("title") or "").strip()
            if title:
                try:
                    duration_ms = int(body.get("duration_ms") or 0)
                except (TypeError, ValueError):
                    duration_ms = 0
                item = {
                    'title': title,
                    'artist': str(body.get("artist") or ""),
                    'thumbnail': str(body.get("thumbnail") or ""),
                    'video_id': video_id,
                    'duration_ms': duration_ms,
                }
            else:
                metadata = runtime._lookup_video_metadata(video_id)
                if not metadata:
                    return runtime.error_response('That queue item is no longer available.', 404)
                item = metadata
            queue = [item]
            target_idx = 0
        else:
            # queue.index(item) would resolve to the *first* dict-equal entry,
            # which is exactly wrong for a repeated song -- reuse queue_index
            # directly when that's how `item` was actually found above.
            if queue_index is not None and 0 <= queue_index < len(queue) and queue[queue_index] is item:
                target_idx = queue_index
            else:
                target_idx = queue.index(item)

        # Preserve the structured artist IDs supplied by the browser. The old
        # direct-play path kept only the display string, so the playback page had
        # to search that name and could land on another artist with the same name.
        item = dict(item)
        if body.get('artists'):
            item['artists'] = body.get('artists')
        if body.get('artist_id') or body.get('artistId') or body.get('channelId'):
            item['artist_id'] = (body.get('artist_id') or body.get('artistId') or
                                 body.get('channelId'))
        item['artist'], item['artists'] = runtime._track_artist_fields(item)
        if queue and 0 <= target_idx < len(queue):
            queue[target_idx] = item

        thumb = runtime._thumbnail_url(item.get('thumbnail'))
        runtime._update_now_playing(queue_session_id=_intent_queue_session, playing=False, playback_processing=True,
                            title=item.get('title', ''),
                            artist=item.get('artist', ''),
                            artists=item.get('artists', []),
                            thumbnail=thumb,
                            video_id=video_id,
                            duration_ms=item.get('duration_ms', 0),
                            position_ms=0,
                            playback_confirmed=False,
                            queue=queue,
                            queue_index=target_idx,
                            # A fresh single-track play replaces the queue; keep it
                            # authoritative until the skill syncs (see
                            # alexa_state_event).
                            queue_web_dirty=True)
        # Prepare against the installed selection so newer clicks can cancel this work.
        runtime._ensure_audio_ready_for_play(video_id, wait=False,
                                     generation=runtime._current_playback_generation())
        # Coalesced: a burst sends one trigger for the row the user landed on.
        replaced = runtime._schedule_play_dispatch(serial, video_id)
        if replaced:
            runtime.logger.info("play_queue: coalesced pending dispatch %s -> %s",
                        replaced, video_id)

        # Provider client initialization/history must not hold up the play trigger or response.
        if not runtime._jam_guest():
            runtime._bg_thread(runtime._record_listen, args=(video_id, item.get('title', ''),
                                            item.get('artist', ''), thumb))

        # Recommendations/charts carry no duration, so the progress bar would show
        # --:-- with no total. Look the real metadata (incl. length) up in the
        # background and patch it into now-playing without blocking playback.
        if not int(item.get('duration_ms') or 0):
            runtime._bg_thread(runtime._lookup_and_update_np, args=(video_id,))
        # Build the "Up Next" radio queue for this track right away. When a song is
        # played from a recommendation/search it lands here with a single-item
        # queue; without this the UP NEXT panel stays empty until (and unless) the
        # skill's started webhook happens to rebuild it. Skipped when the caller
        # is about to build a real queue itself (see suppress_radio above).
        if not suppress_radio:
            runtime._bg_thread(runtime._refresh_radio_queue, args=(video_id, force_radio))
        return jsonify({'ok': True, 'now_playing': {
            'title': item.get('title', ''),
            'artist': item.get('artist', ''),
            'artists': item.get('artists', []),
            'thumbnail': thumb,
            'video_id': video_id,
            'duration_ms': item.get('duration_ms', 0),
        }, 'queue_index': target_idx})

    @app.route("/alexa/queue_add/", methods=["POST"])
    def alexa_queue_add():
        """Add one song or a complete collection without starting playback.

        Body params:
          serial      – device serial (required)
          video_id    – YouTube video id (required)
          position    – 'next' (insert after current track) or 'last' (append to end)
          title, artist, thumbnail, duration_ms – optional metadata
        """
        body = request.get_json(silent=True) or {}
        serial = body.get("serial")
        video_id = body.get("video_id")
        position = body.get("position", "last")  # 'next' or 'last'
        if not serial:
            return runtime.error_response('missing "serial"', 400)
        if position not in ('next', 'last'):
            return runtime.error_response('"position" must be "next" or "last"', 400)

        # Collection hero "Add to queue" uses one atomic append. Sending tracks
        # one-by-one is both slow and unsafe: the browser's single-item queue lock
        # intentionally drops overlapping requests. Playlist ids are resolved on
        # the server so paginated playlists include tracks not rendered yet.
        queue_items = body.get('queue_items')
        playlist_id = str(body.get('playlist_id') or '').strip()
        if playlist_id.startswith('VL'):
            playlist_id = playlist_id[2:]
        if playlist_id:
            try:
                queue_items = asyncio.run(runtime.Supporting.get_playlist_tracks(playlist_id))
            except Exception:
                runtime.logger.exception("queue_add: failed to load playlist %s", playlist_id)
                return runtime.error_response('Could not load that playlist.', 502)

        if isinstance(queue_items, list):
            if not queue_items:
                return runtime.error_response('collection has no playable tracks', 400)
            if len(queue_items) > 5000:
                return runtime.error_response('queue_items exceeds 5000', 400)
            added_items = []
            for raw_item in queue_items:
                if not isinstance(raw_item, dict):
                    return runtime.error_response('invalid track in queue_items', 400)
                vid = str(raw_item.get('video_id') or raw_item.get('videoId') or '').strip()
                if not runtime._valid_video_id(vid):
                    # YouTube Music occasionally leaves unavailable/private rows in
                    # a collection. They cannot be queued, but must not prevent the
                    # remaining playable tracks from being appended.
                    continue
                artists = raw_item.get('artists') or []
                artist = raw_item.get('artist') or ''
                if not artist and isinstance(artists, list):
                    artist = ', '.join(
                        str(a.get('name') if isinstance(a, dict) else a)
                        for a in artists if a
                    )
                thumbnail = raw_item.get('thumbnail') or raw_item.get('thumbnails') or ''
                if isinstance(thumbnail, list) and thumbnail:
                    thumbnail = thumbnail[-1]
                try:
                    duration_ms = int(raw_item.get('duration_ms') or 0)
                except (TypeError, ValueError):
                    duration_ms = 0
                normalized_artist, normalized_artists = runtime._track_artist_fields(dict(raw_item, artist=artist))
                added_items.append({
                    'title': str(raw_item.get('title') or vid),
                    'artist': normalized_artist,
                    'artists': normalized_artists,
                    'thumbnail': runtime._thumbnail_url(thumbnail),
                    'video_id': vid,
                    'duration_ms': duration_ms,
                })

            if not added_items:
                return runtime.error_response('collection has no playable tracks', 400)

            with runtime._np_lock:
                expected_session = body.get('expected_queue_session')
                if expected_session and (runtime._now_playing.get('queue_session_id') != expected_session or runtime._playback_output.snapshot()['playback_output'] != 'alexa'):
                    return runtime.error_response('playlist playback was superseded', 409)
                queue = list(runtime._now_playing.get('queue') or [])
                current_idx = runtime._now_playing.get('queue_index', -1)
                if position == 'next':
                    insert_at = (current_idx + 1) if current_idx >= 0 else 0
                    queue[insert_at:insert_at] = added_items
                else:
                    insert_at = len(queue)
                    queue.extend(added_items)
                runtime._now_playing['queue'] = queue
                runtime._now_playing['queue_web_dirty'] = True
                runtime._now_playing['updated_at'] = time.time()

            runtime._prewarm_queue_audio(queue, current_index=current_idx, limit=4)
            runtime._notify_sse()
            return jsonify({
                'ok': True,
                'added_count': len(added_items),
                'skipped_count': len(queue_items) - len(added_items),
                'queue_position': insert_at,
            })

        if not video_id or not runtime._valid_video_id(video_id):
            return runtime.error_response('missing or invalid "video_id"', 400)

        # Build the item from the body metadata, or look it up
        title = str(body.get("title") or "").strip()
        if title:
            try:
                duration_ms = int(body.get("duration_ms") or 0)
            except (TypeError, ValueError):
                duration_ms = 0
            new_item = {
                'title': title,
                'artist': str(body.get("artist") or ""),
                'artists': body.get('artists') or [],
                'artist_id': body.get('artist_id') or body.get('artistId') or body.get('channelId') or '',
                'thumbnail': str(body.get("thumbnail") or ""),
                'video_id': video_id,
                'duration_ms': duration_ms,
            }
            new_item['artist'], new_item['artists'] = runtime._track_artist_fields(new_item)
        else:
            metadata = runtime._lookup_video_metadata(video_id)
            if not metadata:
                return runtime.error_response('Could not find metadata for that video.', 404)
            new_item = metadata
            # Ensure thumbnail is a string URL for consistency
            if isinstance(new_item.get('thumbnail'), dict):
                new_item['thumbnail'] = new_item['thumbnail'].get('url', '')

        # Pre-warm the audio cache in the background. Best-effort: a queue add is
        # not the track the user is waiting on, so it must not run during a
        # rate-limit cooldown or survive a jump to a different song.
        runtime._ensure_audio_ready_for_play(video_id, wait=False, prefetch=True,
                                    generation=runtime._current_playback_generation())

        with runtime._np_lock:
            expected_session = body.get('expected_queue_session')
            if expected_session and (runtime._now_playing.get('queue_session_id') != expected_session or runtime._playback_output.snapshot()['playback_output'] != 'alexa'):
                return runtime.error_response('playlist playback was superseded', 409)
            queue = list(runtime._now_playing.get('queue') or [])
            current_idx = runtime._now_playing.get('queue_index', -1)

            if position == 'next':
                # Insert right after the currently playing track
                insert_at = (current_idx + 1) if current_idx >= 0 else 0
                queue.insert(insert_at, new_item)
                # If current_idx was valid and we inserted before it would shift,
                # the current_idx stays the same (we inserted after it).
                queue_pos = insert_at
            else:
                # Append to the end
                queue.append(new_item)
                queue_pos = len(queue) - 1

            runtime._now_playing['queue'] = queue
            runtime._now_playing['queue_web_dirty'] = True
            runtime._now_playing['updated_at'] = time.time()

        runtime._notify_sse()
        return jsonify({
            'ok': True,
            'queue_position': queue_pos,
            'title': new_item.get('title', ''),
        })

    @app.route("/alexa/queue_remove/", methods=["POST"])
    def alexa_queue_remove():
        """Remove a song from the queue by its index.

        Body params:
          index     – 0-based index of the item to remove (required)
          video_id  – id of the song the client meant to remove (optional). The
                      client resolves the index from its last snapshot; if the
                      queue changed since (another removal, a reorder), that index
                      may now point at a different song. When provided, verify the
                      slot still holds this song and re-resolve by id otherwise.
        """
        body = request.get_json(silent=True) or {}
        try:
            idx = int(body.get("index", -1))
        except (TypeError, ValueError):
            return runtime.error_response('invalid "index"', 400)
        video_id = body.get("video_id") or ''

        with runtime._np_lock:
            queue = list(runtime._now_playing.get('queue') or [])
            current_idx = runtime._now_playing.get('queue_index', -1)

            if idx < 0 or idx >= len(queue):
                return runtime.error_response('index out of range', 400)

            if video_id and queue[idx].get('video_id') != video_id:
                idx = next((i for i, q in enumerate(queue)
                            if q.get('video_id') == video_id), -1)
                if idx == -1:
                    return runtime.error_response('That song is no longer in the queue', 409)

            # Don't allow removing the currently playing track
            if idx == current_idx:
                return runtime.error_response('Cannot remove the currently playing track', 400)

            removed = queue.pop(idx)

            # Adjust current_idx if we removed before it
            if current_idx >= 0 and idx < current_idx:
                current_idx -= 1

            runtime._now_playing['queue'] = queue
            runtime._now_playing['queue_index'] = current_idx
            runtime._now_playing['queue_web_dirty'] = True
            runtime._now_playing['updated_at'] = time.time()

        runtime._notify_sse()
        return jsonify({
            'ok': True,
            'removed_title': removed.get('title', ''),
        })

    @app.route("/alexa/queue_reorder/", methods=["POST"])
    def alexa_queue_reorder():
        """Move a queue item from one position to another.

        Body params:
          from_index  – current 0-based index of the item
          to_index    – target 0-based index
        """
        body = request.get_json(silent=True) or {}
        try:
            from_idx = int(body.get("from_index", -1))
            to_idx = int(body.get("to_index", -1))
        except (TypeError, ValueError):
            return runtime.error_response('invalid indices', 400)

        with runtime._np_lock:
            queue = list(runtime._now_playing.get('queue') or [])
            current_idx = runtime._now_playing.get('queue_index', -1)

            if from_idx < 0 or from_idx >= len(queue):
                return runtime.error_response('from_index out of range', 400)
            if to_idx < 0 or to_idx >= len(queue):
                return runtime.error_response('to_index out of range', 400)
            if from_idx == to_idx:
                return jsonify({'ok': True})

            item = queue.pop(from_idx)
            queue.insert(to_idx, item)

            # Track how the current playing index moved
            if current_idx >= 0:
                if current_idx == from_idx:
                    # The playing track was the one moved
                    current_idx = to_idx
                else:
                    # Something else moved around the playing track
                    if from_idx < current_idx <= to_idx:
                        current_idx -= 1
                    elif to_idx <= current_idx < from_idx:
                        current_idx += 1

            runtime._now_playing['queue'] = queue
            runtime._now_playing['queue_index'] = current_idx
            runtime._now_playing['queue_web_dirty'] = True
            runtime._now_playing['updated_at'] = time.time()

        runtime._notify_sse()
        return jsonify({'ok': True})
