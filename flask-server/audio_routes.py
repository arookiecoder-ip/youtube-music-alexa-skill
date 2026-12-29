"""Authenticated audio delivery, proxy streams and audio search."""

from catalog_clients import BoundedCache
from flask import Response
from flask import jsonify
from flask import request
from urllib.parse import quote
import hashlib
import sys
import time


def register_audio_routes(app, runtime):
    def _prefetch_owner_locked():
        return (runtime._current_identity(), runtime._playback_output.snapshot()['output_token'],
                runtime._now_playing.get('video_id'), runtime._now_playing.get('alexa_token'),
                runtime._now_playing.get('alexa_intent_at'))

    def _stream_capability_digest():
        cap = request.args.get('cap')
        return hashlib.sha256(cap.encode()).digest() if cap else None

    def _observe_echo_get(video_id):
        # Track playback state. Check queue first for instant metadata.
        with runtime._np_lock:
            current_video_id = runtime._now_playing.get('video_id')
            current_confirmed = bool(
                runtime._now_playing.get('playing') and runtime._now_playing.get('playback_confirmed')
                or '_alexa_finished_token' in runtime._now_playing)
        if video_id != current_video_id and current_confirmed:
            # The Echo is buffering the NEXT track while the current one plays.
            # Don't switch the card yet, but remember what it buffered: if the
            # Lambda's PlaybackStarted webhook for it gets lost (fire-and-forget,
            # short timeout), this is the only record of what actually plays next.
            with runtime._np_lock:
                # Alexa reloads the playlist after it has already buffered segments.
                # First-byte confirmation runs once per capability, so a reload
                # must not erase delivery or extend the age of that evidence.
                owner = runtime._prefetch_owner_locked()
                capability = _stream_capability_digest()
                previous = runtime._playback_revision_state.prefetched_next or {}
                if (previous.get('video_id') != video_id or previous.get('owner') != owner
                        or previous.get('capability') != capability):
                    runtime._playback_revision_state.prefetched_next = dict(video_id=video_id, at=time.time(), delivered=False,
                                            owner=owner, capability=capability)
            sys.stderr.write(f"[np] proxy prefetch ignored: current={current_video_id} requested={video_id}\n")
            sys.stderr.flush()
        elif video_id != current_video_id:
            # Check if the new video_id is in our queue (instant metadata, no lookup needed)
            queue = runtime._get_now_playing().get('queue', [])
            found_in_queue = False
            for i, item in enumerate(queue):
                if item.get('video_id') == video_id:
                    runtime._update_now_playing(playing=False, video_id=video_id,
                                        title=item['title'], artist=item['artist'],
                                        thumbnail=item['thumbnail'],
                                        duration_ms=item.get('duration_ms', 0),
                                        playback_confirmed=False,
                                        queue_index=i)
                    sys.stderr.write(f"[np] proxy metadata: queue hit #{i}: {item['title']!r}\n")
                    sys.stderr.flush()
                    found_in_queue = True
                    break
            if not found_in_queue:
                # queue_index=-1: the old highlight would point at the wrong row
                # until _refresh_radio_queue rebuilds the queue for this track.
                # This transition can happen before PlaybackStarted installs the
                # skill's authoritative queue.  Never carry the previous track's
                # metadata under the new video_id: the later webhook would see the
                # id as unchanged and could otherwise leave the old hero/mini
                # player visible indefinitely.
                runtime._update_now_playing(playing=False, video_id=video_id,
                                    title='', artist='', thumbnail='', duration_ms=0,
                                    playback_confirmed=False, queue_index=-1)
                runtime._bg_thread(runtime._lookup_and_update_np, args=(video_id,))
                sys.stderr.write(f"[np] proxy metadata: new video_id={video_id} (not in queue, looking up)\n")
                sys.stderr.flush()
        # Always look up duration if we don't have it yet. The queue and
        # find_stream_list paths set title/artist but never duration_ms, so
        # without this the progress bar has no total time.
        if not runtime._get_now_playing().get('duration_ms'):
            runtime._bg_thread(runtime._lookup_and_update_np, args=(video_id,))
        runtime._bg_thread(runtime._refresh_radio_queue, args=(video_id,))

    @app.route("/proxy/", methods=["GET"])
    def proxy_stream():
        video_id = request.args.get("video_id")
        if not runtime._valid_video_id(video_id):
            return runtime.error_response('missing or invalid "video_id"', 400)
        if runtime._now_playing.get('_alexa_auth_blocked'):
            return runtime.error_response('Alexa authentication failed. Reconnect Amazon or correct the skill settings before retrying.',
                                  403, code='alexa_authentication_required')
        output = runtime._playback_output.snapshot()
        if output['playback_output'] == 'phone':
            return runtime.error_response('Phone owns playback; stale Echo stream ignored.', 409)
        if 'segment' in request.args:
            if request.args.get('hls') != 'audio.m3u8' or not request.environ.get('musicbox.echo_capability'):
                return runtime.error_response('Invalid segment request', 403)
            playlist = runtime._echo_hls.get(runtime._audio_job_key(video_id), pin=True)
            payload = playlist and playlist.segments.get(request.args['segment'])
            if not payload:
                return runtime.error_response('Segment expired', 410)
            delivery = _stream_capability_digest()
            segment = runtime.SegmentRelay(payload, lambda: runtime._echo_hls.first_delivery(playlist, delivery))
            return runtime._serve_youtube_stream(video_id, confirm=True, cancellable=True, segment=segment)
        runtime._playback_output.wait_released(output['output_token'])
        if request.method != 'HEAD':
            _observe_echo_get(video_id)
        if request.args.get('hls') == 'audio.m3u8' and request.environ.get('musicbox.echo_capability'):
            playlist = runtime._echo_hls.get(runtime._audio_job_key(video_id), pin=True)
            if playlist:
                url = f"/proxy/?video_id={video_id}&cap={quote(request.args['cap'])}&hls=audio.m3u8"
                return Response(playlist.manifest(url), mimetype='application/vnd.apple.mpegurl',
                                headers={'Cache-Control': 'private, no-store'})
        return runtime._serve_youtube_stream(video_id, confirm=True, cancellable=True)


    # ---- /audio/: side-effect-free audio for app clients (e.g. the JUKE app) ----
    # /proxy/ is the Echo's endpoint: every request rewrites now-playing, refreshes
    # the radio queue and confirms Echo playback, so an app fetching through it
    # would hijack the Echo's state. /audio/ serves the same yt-dlp cache with none
    # of that, plus things a phone app needs: search by text (with a duration hint
    # to pick the right version), YouTube links, a JSON resolve mode, stable
    # validators and byte ranges on cached files, and cache/metadata headers.

    _AUDIO_SEARCH_TTL = 1800.0
    _audio_search_cache = BoundedCache(runtime._operational, maxsize=512, name="audio_search")

    def _audio_truthy(value) -> bool:
        return (value or '').strip().lower() in ('1', 'true', 'yes', 'on')

    def _audio_search_song(query: str, duration_s: int = 0):
        """Best YouTube Music song for `query`, or None.

        With `duration_s` (the length the app expects, e.g. from Spotify), the
        first of the top results whose length is within max(8 s, 7 %) wins, else
        the closest one. That keeps live/remix/extended uploads from beating the
        studio track. Cached for _AUDIO_SEARCH_TTL so repeated lookups are free.
        """
        key = (query.strip().lower(), int(duration_s or 0))
        hit = runtime._audio_search_cache.get(key, max_age=_AUDIO_SEARCH_TTL)
        if hit and time.time() - hit[0] < _AUDIO_SEARCH_TTL:
            return hit[1]
        ytmusic = runtime._get_ytmusic()
        results, error = runtime._with_retry(
            lambda: ytmusic.search(query, filter='songs', limit=5, ignore_spelling=True))
        if error:
            runtime.logger.warning("audio: search failed for %r: %s", query, error)
            return None
        songs = []
        for item in results or []:
            vid = item.get('videoId')
            if not runtime._valid_video_id(vid):
                continue
            songs.append({
                'video_id': vid,
                'title': item.get('title', ''),
                'artist': runtime._artist_credit_from_list(item.get('artists')),
                'duration_ms': int(item.get('duration_seconds') or 0) * 1000,
            })
            if len(songs) == 5:
                break
        if not songs:
            return None
        best = songs[0]
        if duration_s:
            target_ms = int(duration_s) * 1000
            tolerance = max(8000, target_ms * 0.07)
            timed = [s for s in songs if s['duration_ms']]
            within = [s for s in timed if abs(s['duration_ms'] - target_ms) <= tolerance]
            if within:
                best = within[0]
            elif timed:
                best = min(timed, key=lambda s: abs(s['duration_ms'] - target_ms))
        runtime._audio_search_cache.set(key, (time.time(), best))
        return best

    def _audio_meta_headers(video_id, meta):
        headers = {'X-Video-Id': video_id}
        if meta:
            # Percent-encoded: HTTP header values are Latin-1, titles are not.
            headers['X-Title'] = quote(meta.get('title') or '', safe='')
            headers['X-Artist'] = quote(meta.get('artist') or '', safe='')
            if meta.get('duration_ms'):
                headers['X-Duration-Ms'] = str(meta['duration_ms'])
        return headers

    @app.route("/audio/", methods=["GET", "HEAD"])
    def audio_stream():
        """Stream app audio by video_id, YouTube URL, or search query.

        info=1 returns metadata only; prefetch=1 prepares a URL and returns 202.
        The legacy wait hint never causes a complete-file download. HEAD and
        single byte ranges work on upstream streams and retained current bytes.
        Explicit downloads use the same stream with an attachment filename.
        """
        video_id = request.args.get("video_id")
        meta = None
        if not video_id and request.args.get("url"):
            video_id = runtime.extract_youtube_video_id(request.args.get("url"))
            if not video_id:
                return runtime.error_response('"url" is not a YouTube video link', 400)
        if not video_id and request.args.get("q"):
            try:
                duration_s = max(0, int(float(request.args.get("duration") or 0)))
            except ValueError:
                return runtime.error_response('invalid "duration"', 400)
            meta = runtime._audio_search_song(request.args["q"], duration_s)
            if not meta:
                return runtime.error_response('no matching song', 404)
            if duration_s and meta.get('duration_ms'):
                # The resolver falls back to the closest match when nothing is within
                # tolerance; refuse to serve a audibly wrong version as the requested
                # song so the app falls through to its next source instead.
                tolerance_ms = max(8000, int(duration_s) * 1000 * 0.07)
                if abs(meta['duration_ms'] - int(duration_s) * 1000) > tolerance_ms:
                    return runtime.error_response('no version matches the expected duration', 422,
                                          code='match_rejected')
            video_id = meta['video_id']
        if not runtime._valid_video_id(video_id):
            return runtime.error_response('provide "video_id", "url" or "q"', 400)
        if _audio_truthy(request.args.get('info')):
            base = runtime.PUBLIC_BASE_URL or request.url_root.rstrip('/')
            return jsonify(dict(meta or {'video_id': video_id},
                cached=runtime._youtube_stream_for().current.has(video_id),
                audio_url=f'{base}/audio/?video_id={video_id}'))
        if _audio_truthy(request.args.get('prefetch')):
            runtime._ensure_audio_ready_for_play(video_id, prefetch=True)
            return jsonify({'video_id':video_id, 'cached':False, 'streaming':True}), 202
        if _audio_truthy(request.args.get('audio_tracks')):
            try:
                media = runtime._youtube_stream_for().resolve(video_id)
                return jsonify({'audio_tracks': media.get('audio_tracks', []), 'selected': media.get('audio_track', '')})
            except runtime.StreamError as error:
                return runtime.error_response('Audio languages are temporarily unavailable.', error.status, code=error.code)
        response = runtime._serve_youtube_stream(video_id, meta=meta, audio_track=request.args.get('audio_track'))
        if request.headers.get('X-MusicBox-Download') == '1' and response.status_code in (200,206):
            response.headers['Content-Disposition'] = f'attachment; filename="{video_id}.m4a"'
        return response





    def _stream_superseded(video_id) -> bool:
        """True when nothing is waiting for this cold-cache stream any more.

        A stream is still wanted when its track is the current one, or when it is
        the next track the Echo is legitimately buffering ahead (see the
        `_prefetched_next` bookkeeping in proxy_stream).
        """
        with runtime._np_lock:
            if runtime._now_playing.get('video_id') == video_id:
                return False
        prefetched = runtime._playback_revision_state.prefetched_next or {}
        if prefetched.get('video_id') == video_id:
            return False
        return True





    def _serve_youtube_stream(video_id, confirm=False, cancellable=False, meta=None, audio_track=None, segment=None):
        generation = runtime._current_playback_generation()
        started = time.monotonic()
        # Snapshot before resolution/open: a pause or handoff during that network
        # wait must not let this older request adopt the newer playback intent.
        with runtime._np_lock:
            echo_output_token = runtime._playback_output.snapshot()['output_token'] if confirm else None
            echo_intent = runtime._now_playing.get('alexa_intent_at') if confirm else None
        capability = _stream_capability_digest() if confirm else None
        allow_confirmation = confirm
        if confirm and runtime._multiuser_layer is not None and request.args.get('cap'):
            revision = runtime._multiuser_layer.alexa_identity.stream_control_revision(request.args['cap'], video_id)
            if revision and revision != 'i' + format(int((echo_intent or 0) * 1000000), 'x'):
                # An old stream's later byte-range request must not confirm the
                # replacement seek/resume merely because the video ID is unchanged.
                allow_confirmation = False
        opening = None
        if allow_confirmation and request.method != 'HEAD' and segment is None:
            # The signed URL can be ready before the upstream network opens.
            with runtime._np_lock:
                opening = runtime._now_playing.setdefault('_echo_opening', {})
                key = (video_id, echo_intent, echo_output_token)
                opening[key] = opening.get(key, 0) + 1
        stream_identity = runtime._current_identity()
        try:
            relay = segment or runtime._youtube_stream_for().open(video_id, method=request.method,
                byte_range=request.headers.get('Range'), if_range=request.headers.get('If-Range'),
                **({'audio_track': audio_track} if audio_track else {}))
        except runtime.StreamError as error:
            if confirm and allow_confirmation and error.code == 'track_unavailable':
                with runtime._np_lock:
                    output = runtime._playback_output.snapshot()
                    if (output['playback_output'] == 'alexa'
                            and output['output_token'] == echo_output_token
                            and runtime._now_playing.get('alexa_intent_at') == echo_intent):
                        current = runtime._now_playing.get('video_id')
                        if current == video_id:
                            runtime._now_playing['_alexa_stream_failure'] = dict(video_id=video_id,
                                intent_at=echo_intent, output_token=echo_output_token, code=error.code)
                        else:
                            pending = runtime._now_playing.get('_alexa_pending') or {}
                            if (pending.get('current_video') == current and pending.get('next_video') == video_id
                                    and pending.get('intent_at') == echo_intent and pending.get('output_token') == echo_output_token
                                    and pending.get('queue_signature') == runtime._alexa_queue_signature_locked()):
                                pending['unavailable_video'] = video_id
            # Upstream URLs/cookies never cross the API or enter the journal.
            response, status = runtime.error_response('Audio stream is temporarily unavailable.', error.status,
                code=error.code, retryable=error.status in (502, 503))
            response.status_code = status
            response.headers.update(error.headers)
            if error.status == 503:
                response.headers.setdefault('Retry-After', '2')
            return response
        finally:
            if opening is not None:
                with runtime._np_lock:
                    opening[key] -= 1
                    if not opening[key]:
                        del opening[key]

        def generate():
            # The body is iterated after the view returns, so re-bind the account this
            # stream was opened for: its output lease, stream slot and now-playing are
            # the only ones this loop may read or touch.
            runtime._PLAYER_IDENTITY.set(stream_identity)
            first = True
            try:
                for block in relay.chunks():
                    if confirm:
                        with runtime._np_lock:
                            owner = runtime._playback_output.snapshot()
                            if (owner['playback_output'] != 'alexa'
                                    or owner['output_token'] != echo_output_token
                                    or runtime._now_playing.get('_alexa_auth_blocked')
                                    or (first and runtime._now_playing.get('alexa_intent_at') != echo_intent)):
                                return
                    if (cancellable and runtime._generation_superseded(generation)
                            and runtime._stream_superseded(video_id)):
                        return
                    if first and block and (segment is None or segment.first_delivery()):
                        first = False
                        if confirm:
                            with runtime._np_lock:
                                if (runtime._playback_revision_state.prefetched_next and runtime._playback_revision_state.prefetched_next.get('video_id') == video_id
                                        and runtime._playback_revision_state.prefetched_next.get('capability') == capability
                                        and ('owner' not in runtime._playback_revision_state.prefetched_next or runtime._playback_revision_state.prefetched_next['owner'] == runtime._prefetch_owner_locked())
                                        and video_id != runtime._now_playing.get('video_id')):
                                    runtime._playback_revision_state.prefetched_next['delivered'] = True
                                pending = runtime._now_playing.get('_alexa_pending') or {}
                                if (pending.get('next_video') == video_id
                                        and pending.get('intent_at') == echo_intent
                                        and pending.get('output_token') == echo_output_token):
                                    pending['audio_delivered'] = True
                        if allow_confirmation:
                            runtime._confirm_stream_delivery(video_id)
                        # A next-track Echo prefetch must not replace the song
                        # still playing. URL preparation and HEAD never get here.
                        if request_download is False and segment is None:
                            with runtime._np_lock:
                                if runtime._now_playing.get('video_id') == video_id:
                                    runtime._youtube_stream_for().current.activate(video_id)
                        runtime.logger.info('[stream-timing] youtube first byte %.0fms for %s',
                                    (time.monotonic() - started) * 1000, video_id)
                        if allow_confirmation and isinstance(echo_intent, (int, float)) and echo_intent > 0:
                            runtime.logger.info('[startup-timing] video=%s intent to first audio byte %.0fms',
                                        video_id, max(0, time.time() - echo_intent) * 1000)
                    relay.remember(block)
                    yield block
            finally:
                relay.close()

        request_download = request.headers.get('X-MusicBox-Download') == '1'
        headers = _audio_meta_headers(video_id, meta)
        headers.update(relay.headers)
        response = Response(runtime._IdentityIterator(generate(), stream_identity) if request.method != 'HEAD' else (),
                            status=relay.status, headers=headers)
        # Closing an uniterated response (HEAD, device abort before first yield)
        # must release its upstream socket and stream slot too.
        response.call_on_close(relay.close)
        if request.method == 'HEAD':
            relay.close()
        return response





    # ---- per-play background job dedup ----
    # A single play fans out from /proxy/, /alexa/play_queue/, and the skill's
    # 'started' webhook, and each site spawns its own background threads. Without
    # dedup, one track meant up to 3-4 concurrent metadata lookups and radio
    # builds, each making independent YTMusic network calls (and, before the cache
    # was bounded, each creating its own permanently-cached YTMusic client). These
    # single-flight/cooldown guards collapse that to exactly one run per video_id.
    # The keys carry the identity as well: a queue or now-playing repair is decided
    # per account, so one account's in-flight build must not silently skip another's.

    return (
        _prefetch_owner_locked,
        proxy_stream,
        _audio_search_cache,
        _audio_search_song,
        _stream_superseded,
        _serve_youtube_stream,
    )
