"""Play requests, YouTube link parsing and query resolution."""

from flask import jsonify
from flask import request
from urllib.parse import parse_qs
from urllib.parse import unquote
from urllib.parse import urlparse
import asyncio
import re
import time


def register_play_routes(app, runtime):
    _YT_VIDEO_RE = re.compile(r'(?:youtu\.be/|[?&]v=|/watch/|/shorts/)([\w-]{11})')
    _YT_LIST_RE = re.compile(r'[?&]list=([\w-]+)')
    _YT_URL_LIKE_RE = re.compile(r'(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com/|youtu\.be/)', re.I)

    def extract_youtube_video_id(url: str):
        """Return an exact YouTube video id from common URL shapes, or None."""
        url = (url or '').strip()
        if not re.match(r'https?://', url, re.I) and _YT_URL_LIKE_RE.match(url):
            url = f"https://{url}"
        try:
            parsed = urlparse(url)
        except Exception:
            return None
        host = (parsed.netloc or '').lower().split(':', 1)[0]
        path = unquote(parsed.path or '').strip('/')
        query = parse_qs(parsed.query or '')
        candidate = None

        if query.get('v'):
            candidate = query['v'][0]
        elif host.endswith('youtu.be') and path:
            candidate = path.split('/')[0]
        elif host.endswith('youtube.com') or host.endswith('music.youtube.com') or host.endswith('m.youtube.com'):
            parts = [p for p in path.split('/') if p]
            if len(parts) >= 2 and parts[0] in {'shorts', 'embed', 'live'}:
                candidate = parts[1]
            elif len(parts) >= 2 and parts[0] == 'watch':
                candidate = parts[1]

        if not candidate:
            match = _YT_VIDEO_RE.search(url)
            candidate = match.group(1) if match else None
        if not candidate:
            return None
        candidate = candidate.split('&', 1)[0].split('?', 1)[0]
        return candidate if runtime._valid_video_id(candidate) else None

    def resolve_play_query(query: str):
        """(spoken_query, error). Plain text passes straight through; a YouTube /
        YT Music link is looked up and turned into a searchable song phrase."""
        if not re.match(r'https?://', query, re.I):
            return query, None
        ytmusic = runtime._get_ytmusic()
        video_match = _YT_VIDEO_RE.search(query)
        list_match = _YT_LIST_RE.search(query)
        # A watch link may carry both v= and list=; the specific video wins.
        if video_match:
            video_id = video_match.group(1)
            # Strategy 1: get_song (direct player endpoint)
            try:
                info = ytmusic.get_song(video_id)
                details = (info or {}).get('videoDetails') or {}
                title = details.get('title')
                author = (details.get('author') or '')
                if author.endswith(' - Topic'):
                    author = author[:-len(' - Topic')]
                if title:
                    return (f"{title} {author}").strip(), None
            except Exception:
                runtime.logger.warning("[resolve] get_song(%s) failed, trying fallback", video_id)
                runtime.logger.exception("")
            # Strategy 2: get_watch_playlist (proven to work on VPS)
            try:
                radio = ytmusic.get_watch_playlist(videoId=video_id)
                tracks = (radio or {}).get('tracks') or []
                if tracks:
                    t = tracks[0]
                    title = t.get('title') or ''
                    artist = ' '.join(a.get('name') or '' for a in (t.get('artists') or []))
                    if title:
                        return (f"{title} {artist}").strip(), None
            except Exception:
                runtime.logger.warning("[resolve] get_watch_playlist(%s) failed, trying search", video_id)
                runtime.logger.exception("")
            # Strategy 3: search by video ID
            try:
                results = ytmusic.search(video_id, ignore_spelling=True)
                for r in (results or [])[:3]:
                    if r.get('videoId') == video_id or r.get('title'):
                        title = r.get('title') or ''
                        artist = ' '.join(a.get('name') or '' for a in (r.get('artists') or []))
                        if title:
                            return (f"{title} {artist}").strip(), None
            except Exception:
                runtime.logger.exception("")
            return None, "Couldn't resolve that YouTube link."
        if list_match:
            try:
                playlist = ytmusic.get_playlist(list_match.group(1), 1)
            except Exception:
                runtime.logger.exception("")
                return None, "Couldn't read that playlist link."
            tracks = (playlist or {}).get('tracks') or []
            if not tracks:
                return None, "That playlist looks empty."
            first = tracks[0]
            title = first.get('title') or ''
            artist = " ".join(a.get('name') or '' for a in (first.get('artists') or []))
            if not title:
                return None, "Couldn't read that playlist link."
            return (f"{title} {artist}").strip(), None
        return None, "That link isn't a YouTube or YT Music song or playlist."

    def _quick_song_lookup(query):
        """Fast metadata lookup for the now-playing display on the web remote."""
        try:
            ytmusic = runtime._get_ytmusic()
            results = ytmusic.search(query, filter='songs', ignore_spelling=True)
            if results:
                track = results[0]
                thumbnails = track.get('thumbnails') or []
                return {
                    'title': track.get('title', query),
                    'artist': ' & '.join(a.get('name', '') for a in (track.get('artists') or [])),
                    'thumbnail': thumbnails[-1].get('url', '') if thumbnails else '',
                    'duration_ms': runtime.Supporting.duration_ms(track),
                }
        except Exception:
            runtime.logger.exception("")
        return {'title': query, 'artist': '', 'thumbnail': ''}

    @app.route("/alexa/play/", methods=["POST"])
    async def alexa_play():
        body = request.get_json(silent=True) or {}
        # str(): a non-string JSON "query" would 500 on .strip() instead of 400.
        serial = runtime._effective_serial(body.get("serial"))
        query = str(body.get("query") or "").strip()
        if not serial or not query:
            return runtime.error_response('missing "serial" or "query"', 400)
        with runtime._np_lock:
            runtime._now_playing['_alexa_auth_blocked'] = False
            runtime._now_playing['alexa_intent_at'] = time.time()
            requested_intent = runtime._now_playing['alexa_intent_at']
            requested_output = runtime._playback_output.snapshot()['output_token']
        runtime.logger.info("[alexa/play] query=%r serial=%s", query, serial)
        # For plain-text queries (non-URLs), skip the blocking resolve and fire
        # everything in the background so the web remote gets an instant response.
        # Exact YouTube URLs bypass fuzzy search; playlist-only links still use the
        # older resolver below.
        is_link = bool(re.match(r'https?://', query, re.I) or _YT_URL_LIKE_RE.match(query))
        direct_video_id = runtime.extract_youtube_video_id(query) if is_link else None
        list_match = _YT_LIST_RE.search(query) if is_link else None
        if direct_video_id:
            optimistic_info = {
                'title': 'YouTube link',
                'artist': '',
                'thumbnail': '',
                'video_id': direct_video_id,
                'duration_ms': 0,
            }
            runtime._update_now_playing(playing=False,
                                title=optimistic_info['title'],
                                artist='',
                                thumbnail='',
                                video_id=direct_video_id,
                                duration_ms=0,
                                position_ms=0,
                                started_at=time.time(),
                                playback_confirmed=False,
                                queue=[],
                                queue_index=0)

            def _bg_play_direct_link():
                try:
                    metadata = runtime._lookup_video_metadata(direct_video_id) or {
                        'title': 'YouTube video',
                        'artist': '',
                        'thumbnail': '',
                        'video_id': direct_video_id,
                        'duration_ms': 0,
                    }
                    thumb = runtime._thumbnail_url(metadata.get('thumbnail'))
                    queue_item = {
                        'title': metadata.get('title', 'YouTube video'),
                        'artist': metadata.get('artist', ''),
                        'thumbnail': thumb,
                        'video_id': direct_video_id,
                        'duration_ms': metadata.get('duration_ms', 0),
                    }
                    queue, queue_index = [queue_item], 0
                    # A watch link opened from inside a playlist (v= and list=)
                    # queues the rest of that playlist, like YouTube does. Radio
                    # ids (list=RD...) aren't readable playlists; the fetch fails
                    # and we keep the single-track queue.
                    if list_match:
                        try:
                            tracks = asyncio.run(runtime.Supporting.get_playlist_tracks(list_match.group(1)))
                        except Exception:
                            runtime.logger.exception("")
                            tracks = None
                        if tracks:
                            pl_queue = [{
                                'title': t['title'],
                                'artist': t['artist'],
                                'thumbnail': runtime._thumbnail_url(t.get('thumbnail')),
                                'video_id': t['video_id'],
                                'duration_ms': t.get('duration_ms', 0),
                            } for t in tracks]
                            idx = next((i for i, t in enumerate(pl_queue)
                                        if t['video_id'] == direct_video_id), None)
                            if idx is not None:
                                queue, queue_index = pl_queue, idx
                                # Override fallback metadata with the real playlist item's metadata
                                queue_item = pl_queue[idx]
                                thumb = queue_item.get('thumbnail', '')
                    runtime._update_now_playing(playing=False,
                                        title=queue_item.get('title', 'YouTube video'),
                                        artist=queue_item.get('artist', ''),
                                        thumbnail=thumb,
                                        video_id=direct_video_id,
                                        duration_ms=queue_item['duration_ms'],
                                        position_ms=0,
                                        playback_confirmed=False,
                                        queue=queue,
                                        queue_index=queue_index)
                    # Dispatch now and let the download overlap Amazon's
                    # command→NLU→Lambda round trip; /proxy/ blocks until the
                    # file is ready, so the Echo just waits for the first byte.
                    runtime._ensure_audio_ready_for_play(direct_video_id)
                    error = runtime._dispatch_play_with_retry(serial, direct_video_id)
                    if error:
                        runtime.logger.error("[alexa/play] direct link play failed: %s", error)
                        runtime._update_now_playing(playing=False)
                    elif not runtime._ensure_audio_ready_for_play(direct_video_id, wait=True):
                        runtime.logger.error("[alexa/play] direct link download failed video_id=%s", direct_video_id)
                        runtime._update_now_playing(playing=False)
                    else:
                        runtime.logger.info("[alexa/play] direct link sent successfully video_id=%s", direct_video_id)
                        runtime._record_listen(direct_video_id, queue_item.get('title', ''),
                                       queue_item.get('artist', ''), thumb)
                        runtime._prewarm_queue_audio(queue, queue_index)
                except Exception:
                    runtime.logger.exception("")
                    runtime._update_now_playing(playing=False)

            runtime._bg_thread(_bg_play_direct_link)
            runtime.logger.info("[alexa/play] dispatched direct link video_id=%s", direct_video_id)
            return jsonify({'ok': True, 'now_playing': optimistic_info})

        # Playlist-only link: queue the playlist's own tracks (in order) instead of
        # collapsing it to a text search for the first song, which would leave a
        # 1-song queue that the skill then fills with radio recommendations.
        if list_match:
            tracks = await runtime.Supporting.get_playlist_tracks(list_match.group(1))
            if tracks:
                queue = [{
                    'title': t['title'],
                    'artist': t['artist'],
                    'thumbnail': runtime._thumbnail_url(t.get('thumbnail')),
                    'video_id': t['video_id'],
                    'duration_ms': t.get('duration_ms', 0),
                } for t in tracks]
                # Shuffle collection playback before choosing the first track.  The
                # old client started track 1 and shuffled only the remaining queue,
                # which was not true "Shuffle play" behavior.
                if body.get('shuffle'):
                    import random as _random
                    _random.shuffle(queue)
                first = queue[0]
                runtime._update_now_playing(playing=False,
                                    title=first['title'],
                                    artist=first['artist'],
                                    thumbnail=first['thumbnail'],
                                    video_id=first['video_id'],
                                    duration_ms=first['duration_ms'],
                                    position_ms=0,
                                    started_at=time.time(),
                                    playback_confirmed=False,
                                    queue=queue,
                                    queue_index=0)

                def _bg_play_playlist():
                    try:
                        runtime._ensure_audio_ready_for_play(first['video_id'])
                        error = runtime._dispatch_play_with_retry(serial, first['video_id'])
                        if error:
                            runtime.logger.error("[alexa/play] playlist play failed: %s", error)
                            runtime._update_now_playing(playing=False)
                        elif not runtime._ensure_audio_ready_for_play(first['video_id'], wait=True):
                            runtime.logger.error("[alexa/play] playlist download failed video_id=%s", first['video_id'])
                            runtime._update_now_playing(playing=False)
                        else:
                            runtime.logger.info("[alexa/play] playlist sent successfully (%d tracks)", len(queue))
                            runtime._record_listen(first['video_id'], first.get('title', ''),
                                           first.get('artist', ''),
                                           first.get('thumbnail', ''))
                            runtime._prewarm_queue_audio(queue, 0)
                    except Exception:
                        runtime.logger.exception("")
                        runtime._update_now_playing(playing=False)

                runtime._bg_thread(_bg_play_playlist)
                runtime.logger.info("[alexa/play] dispatched playlist (%d tracks) video_id=%s", len(queue), first['video_id'])
                return jsonify({'ok': True, 'now_playing': first})
            # Unreadable playlist (private, radio-only id, etc.): fall through to
            # the older resolver so the user still gets a sensible error/first song.

        if is_link:
            spoken, error = await asyncio.to_thread(resolve_play_query, query)
            if error:
                runtime.logger.error("[alexa/play] resolve_play_query failed: %s", error)
                return runtime.error_response(error, 502)
            runtime.logger.info("[alexa/play] resolved link to: %r", spoken)
        else:
            spoken = query

        # Optimistic now-playing: show what we know immediately (the query text).
        # The real metadata fills in via the background lookup → SSE push.
        optimistic_info = {'title': spoken, 'artist': '', 'thumbnail': ''}
        runtime._update_now_playing(playing=False, title=spoken, artist='',
                            thumbnail='', duration_ms=0, position_ms=0,
                            started_at=time.time(), playback_confirmed=False)

        # Resolve once on Flask, start warming the audio, then ask the custom skill
        # to play that exact video id. This avoids a second Lambda-side YT search on
        # first play and gives the cache a head start before Echo fetches /proxy/.
        def _bg_prepare_and_play():
            try:
                response = runtime._prepare_stream_list_cache(spoken, 'songs')
                meta = (response or {}).get('song_info', {}).get('metadata', {})
                if not meta.get('title'):
                    error = runtime.alexa_remote.remote.play_query(serial, spoken)
                    if error:
                        runtime.logger.error("[alexa/play] play_query failed: %s", error)
                        runtime._stop_alexa_auth_failure(error, expected_intent=requested_intent,
                                                 expected_output=requested_output)
                        runtime._update_now_playing(playing=False)
                    return
                thumb = ''
                t = meta.get('thumbnail')
                if isinstance(t, dict):
                    thumb = t.get('url', '')
                elif isinstance(t, str):
                    thumb = t
                fields = {
                    'title': meta['title'],
                    'artist': meta.get('artist', ''),
                    'thumbnail': thumb,
                    'video_id': meta.get('video_id', ''),
                }
                if meta.get('duration_ms'):
                    fields['duration_ms'] = meta['duration_ms']
                runtime._update_now_playing(**fields)
                video_id = meta.get('video_id', '')
                if runtime._valid_video_id(video_id):
                    runtime._ensure_audio_ready_for_play(video_id)
                    error = runtime._dispatch_play_with_retry(serial, video_id)
                    if not error and not runtime._ensure_audio_ready_for_play(video_id, wait=True):
                        runtime.logger.error("[alexa/play] download failed video_id=%s", video_id)
                        runtime._update_now_playing(playing=False)
                        return
                else:
                    error = runtime.alexa_remote.remote.play_query(serial, spoken)
                if error:
                    runtime.logger.error("[alexa/play] play failed: %s", error)
                    runtime._stop_alexa_auth_failure(error, expected_intent=requested_intent,
                                             expected_output=requested_output)
                    runtime._update_now_playing(playing=False)
                else:
                    runtime.logger.info("[alexa/play] sent successfully")
                    runtime._record_listen(video_id, fields.get('title', ''),
                                   fields.get('artist', ''), thumb)
            except Exception:
                runtime.logger.exception("")
                runtime._update_now_playing(playing=False)

        runtime._bg_thread(_bg_prepare_and_play)

        runtime.logger.info("[alexa/play] dispatched to background")
        return jsonify({'ok': True, 'now_playing': optimistic_info})

    return extract_youtube_video_id
