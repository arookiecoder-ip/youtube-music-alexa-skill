"""Metadata recovery and radio queue refresh."""

import asyncio
import time


def build_queue_advance(runtime):
    def _lookup_and_update_np(video_id):
        """Fill missing current/queue metadata without moving a playback cursor."""
        if not runtime._valid_video_id(video_id):
            return
        flight_key = (runtime._current_identity(), video_id)
        with runtime._np_lookup_lock:
            if flight_key in runtime._np_lookup_inflight:
                return
            runtime._np_lookup_inflight.add(flight_key)
        try:
            metadata = runtime._lookup_video_metadata(video_id)
            if not metadata:
                return
            metadata = dict(metadata)
            if metadata.get('thumbnail'):
                metadata['thumbnail'] = runtime._thumbnail_url(metadata['thumbnail'])
            with runtime._np_lock:
                if runtime._now_playing.get('video_id') != video_id:
                    return
                def missing_fields(target):
                    fields = {}
                    title = str(target.get('title') or '').strip()
                    if (not title or title == video_id or title.lower() in
                            ('youtube video', 'youtube track', 'untitled', 'loading…')):
                        if metadata.get('title'):
                            fields['title'] = metadata['title']
                    for key in ('artist', 'artists', 'thumbnail', 'duration_ms'):
                        if not target.get(key) and metadata.get(key):
                            fields[key] = metadata[key]
                    return fields

                # A poll may still be serializing the old queue. Publish a new
                # list only when an occurrence changes, preserving entry IDs.
                queue = runtime._now_playing.get('queue') or []
                updated = None
                for index, row in enumerate(queue):
                    if row.get('video_id') == video_id and (fields := missing_fields(row)):
                        if updated is None:
                            updated = list(queue)
                        updated[index] = {**row, **fields}
                if updated is not None:
                    runtime._now_playing['queue'] = updated
                runtime._now_playing.update(missing_fields(runtime._now_playing), updated_at=time.time())
            runtime._notify_sse()
            # Channel IDs are useful but cannot delay the title and duration above.
            try:
                watch = runtime._get_ytmusic().get_watch_playlist(videoId=video_id, limit=25) or {}
                row = next((item for item in watch.get('tracks', []) if item.get('videoId') == video_id), None)
                credits = runtime._artist_entries_from_item(row) if row else []
            except Exception:
                credits = []
            if credits:
                with runtime._np_lock:
                    if runtime._now_playing.get('video_id') != video_id:
                        return
                    known = {str(item.get('name', '')).strip().lower(): item for item in runtime._now_playing.get('artists', []) if isinstance(item, dict)}
                    merged = [dict(item, id=item.get('id') or known.get(str(item.get('name', '')).strip().lower(), {}).get('id', '')) for item in credits]
                    runtime._now_playing.update(artists=merged, updated_at=time.time())
                    if not runtime._now_playing.get('artist'):
                        runtime._now_playing['artist'] = runtime._artist_credit_from_list(merged)
                runtime._notify_sse()
        except Exception:
            runtime.logger.exception('Current metadata enrichment failed')
        finally:
            with runtime._np_lookup_lock:
                runtime._np_lookup_inflight.discard(flight_key)

    def _refresh_radio_queue(video_id, force=False):
        """Populate recommendations for the web remote after playback is real.

        Lambda also expands the queue, but that update can arrive late or not at all
        if Alexa routing is flaky. The proxy/webhook path knows the current video id,
        so it can refresh the visible recommendations independently.

        force=True skips the "queue already looks fine" shortcut below and always
        rebuilds -- used by "Play Radio" on a track that's already sitting in the
        current queue, where the whole point is to replace that queue with a fresh
        one seeded from just this track (otherwise the shortcut kept the old queue
        unchanged, so "Play Radio" silently did nothing but play the same track in
        the same queue).
        """
        room=runtime._get_now_playing().get('_jam_driver_room')
        if room and runtime._jam_token_valid(room):return False
        if not runtime._valid_video_id(video_id):
            return False
        # Single-flight per (account, video_id) plus a success cooldown: /proxy/,
        # play_queue, and the 'started' webhook can each trigger a rebuild within one
        # play cycle, and every rebuild is a full YTMusic radio fetch. force=True
        # still bypasses the cooldown (Play Radio must replace the queue) but never
        # runs two builds of the same track at once. The account is part of the key
        # because radio seeds are personalized: one account's build fills one queue.
        flight_key = (runtime._current_identity(), video_id)
        with runtime._radio_refresh_lock:
            if flight_key in runtime._radio_refresh_inflight:
                return False
            if not force:
                with runtime._radio_refresh_done_lock:
                    last = runtime._radio_refresh_done.get(flight_key, 0.0)
                if time.time() - last < runtime._RADIO_REFRESH_COOLDOWN:
                    return False
            runtime._radio_refresh_inflight.add(flight_key)
        succeeded = False
        try:
            cur = runtime._get_now_playing()
            if cur.get('video_id') != video_id:
                return False
            cur_queue = cur.get('queue') or []
            # A populated queue is only authoritative if the current track is in
            # it. Otherwise it's left over from a previous play (e.g. an app play
            # followed by a fresh voice request) and must be rebuilt around the
            # new track.
            if not force and len(cur_queue) > 1 and any(q.get('video_id') == video_id for q in cur_queue):
                succeeded = True
                return True
            playlist = asyncio.run(runtime.Supporting.get_radio_queue(video_id))
            if not playlist:
                return False
            queue = []
            seen = set()
            for item in playlist:
                vid = item.get('video_id', '')
                if not vid or vid in seen:
                    continue
                seen.add(vid)
                t = item.get('thumbnail')
                thumb = t.get('url', '') if isinstance(t, dict) else (t if isinstance(t, str) else '')
                radio_artist, radio_artists = runtime._track_artist_fields(item)
                queue.append({
                    'title': item.get('title', ''),
                    'artist': radio_artist,
                    'artists': radio_artists,
                    'thumbnail': thumb,
                    'video_id': vid,
                    'duration_ms': item.get('duration_ms', 0),
                })
            if len(queue) <= 1:
                return False
            idx = next((i for i, item in enumerate(queue) if item.get('video_id') == video_id), 0)
            cur = runtime._get_now_playing()
            cur_queue = cur.get('queue') or []
            queue_stale = not any(q.get('video_id') == video_id for q in cur_queue)
            room=cur.get('_jam_driver_room')
            if room and runtime._jam_token_valid(room):return False
            if cur.get('video_id') == video_id and (force or len(cur_queue) <= 1 or queue_stale):
                fields = {'queue': queue, 'queue_index': idx}
                # If the now-playing track still has no duration (came from a
                # recommendation/chart with duration_ms=0), fill it from the radio
                # queue's matching entry so the progress bar gets a total.
                match = next((q for q in queue if q.get('video_id') == video_id), None)
                if match:
                    if not int(cur.get('duration_ms') or 0) and int(match.get('duration_ms') or 0):
                        fields['duration_ms'] = match['duration_ms']
                    if not cur.get('title') or cur.get('title') in ['YouTube video', 'YouTube link']:
                        fields['title'] = match.get('title', '')
                        fields['artist'] = match.get('artist', '')
                        if match.get('thumbnail'):
                            fields['thumbnail'] = match.get('thumbnail')
                    if match.get('artists') and not cur.get('artists'):
                        fields['artists'] = match.get('artists', [])
                        fields['artist'] = match.get('artist', cur.get('artist', ''))
                runtime._update_now_playing(**fields)
                runtime._prewarm_queue_audio(queue, idx)
                # The radio API occasionally omits a thumbnail for a given
                # recommendation (e.g. an alternate upload of a song that has one
                # elsewhere in the same queue) -- patch those in the background so
                # "Up Next" doesn't permanently show a blank banner for them.
                missing = [q['video_id'] for q in queue if not q.get('thumbnail')][:5]
                for vid in missing:
                    runtime._bg_thread(runtime._backfill_queue_thumbnail, args=(vid,))
                succeeded = True
                return True
        except Exception:
            runtime.logger.exception("")
        finally:
            with runtime._radio_refresh_lock:
                runtime._radio_refresh_inflight.discard(flight_key)
            if succeeded:
                with runtime._radio_refresh_done_lock:
                    runtime._radio_refresh_done[flight_key] = time.time()
                    if len(runtime._radio_refresh_done) > 256:
                        for stale in list(runtime._radio_refresh_done)[:-128]:
                            del runtime._radio_refresh_done[stale]
        return False

    def _backfill_queue_thumbnail(video_id):
        try:
            metadata = runtime._lookup_video_metadata(video_id)
            thumb = runtime._thumbnail_url((metadata or {}).get('thumbnail'))
            if not thumb:
                return
            with runtime._np_lock:
                queue = list(runtime._now_playing.get('queue') or [])
                changed = False
                for index, item in enumerate(queue):
                    if item.get('video_id') == video_id and not item.get('thumbnail'):
                        queue[index] = dict(item, thumbnail=thumb)
                        changed = True
                if changed:
                    runtime._now_playing['queue'] = queue
                    runtime._now_playing['updated_at'] = time.time()
            if changed:
                runtime._notify_sse()
        except Exception:
            runtime.logger.exception("")


    return _lookup_and_update_np, _refresh_radio_queue, _backfill_queue_thumbnail
