"""Skill playlist, genre, video and windowed queue responses."""

from flask import jsonify
from flask import request
import asyncio
import time


def register_skill_playlist_routes(app, runtime):
    @app.route("/get_playlist_info/", methods=["GET"])
    async def get_playlist_info():
        start_time = time.time()
        playlist_id = request.args.get("id")
        if not playlist_id:
            return runtime.error_response('missing required parameter "id"', 400)
        response = await runtime.Supporting.get_playlist_info(playlist_id)
        runtime.logger.info('Completed request in %.2f seconds.', time.time() - start_time)
        if response is None:
            return runtime.error_response('playlist not found', 404)
        return jsonify(response)

    def _parse_limit_arg():
        try:
            return max(0, int(request.args.get("limit", 0) or 0))
        except (TypeError, ValueError):
            return 0

    async def _stream_playlist_payload(playlist_id, limit):
        """Resolve a playlist into the skill's SongInfoList payload, mirroring the
        full track list into the web remote's queue. Returns None when the playlist
        is unknown/empty. Shared by /stream_playlist/ and /play_genre/."""
        runtime._claim_alexa_output()
        response = await runtime.Supporting.stream_playlist(playlist_id)
        if response is None:
            return None
        # Mirror the full playlist into the web remote's queue so a voice-started
        # playlist shows the real track list (and so /queue_tracks/ can serve the
        # skill continuation batches beyond its window below).
        try:
            queue = []
            for item in response['playlist']:
                t = item.get('thumbnail')
                thumb = t.get('url', '') if isinstance(t, dict) else (t if isinstance(t, str) else '')
                queue.append({
                    'title': item.get('title', ''),
                    'artist': item.get('artist', ''),
                    'thumbnail': thumb,
                    'video_id': item.get('video_id', ''),
                    'duration_ms': item.get('duration_ms', 0),
                })
            runtime._update_now_playing(queue=queue, queue_index=0)
        except Exception:
            runtime.logger.exception("stream_playlist: queue mirror failed")
        # The skill persists its playlist copy to DynamoDB, where a 400KB item cap
        # makes a 1000-track list fatal — it asks for a window (limit) and pages
        # the rest through /queue_tracks/ as playback approaches the window's end.
        full_length = len(response['playlist'])
        if limit:
            response = dict(response, playlist=response['playlist'][:limit])
        response = dict(response,
                        queue_id=playlist_id,
                        next_offset=min(limit, full_length) if limit else full_length)
        return response

    @app.route("/stream_playlist/", methods=["GET"])
    async def stream_playlist():
        start_time = time.time()
        playlist_id = request.args.get("id")
        if not playlist_id:
            return runtime.error_response('missing required parameter "id"', 400)
        limit = _parse_limit_arg()
        response = await _stream_playlist_payload(playlist_id, limit)
        runtime.logger.info('Completed request in %.2f seconds.', time.time() - start_time)
        if response is None:
            return runtime.error_response('playlist not found or empty', 404)
        return jsonify(response)

    @app.route("/play_genre/", methods=["GET"])
    async def play_genre():
        """Genre playback for the skill: search YT Music for a '<genre> music'
        playlist and stream the best match (same payload shape as
        /stream_playlist/). 404 when no usable playlist is found — the skill then
        falls back to a plain song search."""
        start_time = time.time()
        genre = (request.args.get("genre") or '').strip()
        if not genre:
            return runtime.error_response('missing required parameter "genre"', 400)
        limit = _parse_limit_arg()
        ytmusic = runtime.YTMusic()
        try:
            results = await asyncio.to_thread(
                ytmusic.search, query=f'{genre} music', filter='playlists', ignore_spelling=True)
        except Exception:
            runtime.logger.exception("play_genre: playlist search failed")
            results = None
        # Only try the first few hits, and stop starting new attempts once the
        # time budget is spent: each attempt costs a full playlist fetch, and
        # Alexa abandons the skill's request after ~8 seconds — a response that
        # arrives later is thrown away, so 404-ing early lets the skill's plain
        # song-search fallback still fit inside the window.
        _GENRE_TIME_BUDGET = 5.0
        for result in (results or [])[:3]:
            if time.time() - start_time > _GENRE_TIME_BUDGET:
                runtime.logger.warning('play_genre (%s): time budget exhausted, giving up', genre)
                break
            playlist_id = result.get('playlistId') or result.get('browseId') or ''
            if playlist_id.startswith('VL'):
                playlist_id = playlist_id[2:]
            if not playlist_id:
                continue
            response = await _stream_playlist_payload(playlist_id, limit)
            if response:
                runtime.logger.info('Completed play_genre (%s) in %.2f seconds.', genre, time.time() - start_time)
                return jsonify(response)
        return runtime.error_response('no playlist found for that genre', 404)

    @app.route("/get_stream/", methods=["GET"])
    async def get_stream():
        start_time = time.time()
        video_id = request.args.get("video_id")
        if not video_id:
            return runtime.error_response('missing required parameter "video_id"', 400)
        if not runtime._valid_video_id(video_id):
            return runtime.error_response('invalid "video_id"', 400)
        runtime._claim_alexa_output()
        response = await runtime.Supporting.get_stream(video_id)
        runtime.logger.info('Completed request in %.2f seconds.', time.time() - start_time)
        if response is None:
            return runtime.error_response('stream unavailable', 404)
        return jsonify(response)

    @app.route("/stream_video/", methods=["GET"])
    async def stream_video():
        start_time = time.time()
        video_id = request.args.get("video_id")
        if not video_id:
            return runtime.error_response('missing required parameter "video_id"', 400)
        if not runtime._valid_video_id(video_id):
            return runtime.error_response('invalid "video_id"', 400)
        metadata = await asyncio.to_thread(runtime._lookup_video_metadata, video_id)
        if not metadata:
            metadata = {
                'title': 'YouTube video',
                'artist': '',
                'video_id': video_id,
                'thumbnail': None,
                'duration_ms': 0,
            }
        stream = await runtime.Supporting.get_stream(video_id)
        if not stream:
            return runtime.error_response('stream unavailable', 404)
        queue = runtime._current_queue_for_video(video_id) or [metadata]
        # Window the skill's copy around the requested track (DynamoDB 400KB item
        # cap — see /stream_playlist/). The skill pages the rest via /queue_tracks/.
        if len(queue) > runtime._SKILL_QUEUE_WINDOW:
            idx = next((i for i, item in enumerate(queue)
                        if item.get('video_id') == video_id), 0)
            start = max(0, idx - runtime._SKILL_QUEUE_BEHIND)
            queue = queue[start:start + runtime._SKILL_QUEUE_WINDOW]
        from urllib.parse import urlsplit
        destination = urlsplit(stream.get('audio_url', ''))
        runtime.logger.info('Echo stream destination: video=%s host=%s path=%s', video_id, destination.hostname, destination.path)
        runtime.logger.info('Completed stream_video in %.2f seconds.', time.time() - start_time)
        return jsonify({'song_info': {'metadata': metadata, 'stream': stream}, 'playlist': queue})


    # How much of a long queue the Alexa skill gets per response. The skill keeps a
    # sliding window in DynamoDB (400KB item cap) and fetches continuation batches
    # from /queue_tracks/ as playback nears the end of what it holds.
    _SKILL_QUEUE_WINDOW = 100
    _SKILL_QUEUE_BEHIND = 25

    @app.route("/queue_tracks/", methods=["GET"])
    async def queue_tracks():
        """Continuation batch for the skill's sliding playlist window: the tracks
        that follow `after` (a video_id) in the web remote's current queue. Returns
        an empty list when the video isn't in the queue any more (queue replaced by
        a newer play) — the skill then falls back to radio continuation."""
        after = request.args.get("after") or ''
        try:
            limit = min(200, max(1, int(request.args.get("limit", 75) or 75)))
        except (TypeError, ValueError):
            limit = 75
        queue_id = (request.args.get("queue_id") or '').strip()
        try:
            offset = max(0, int(request.args.get("offset", 0) or 0))
        except (TypeError, ValueError):
            offset = 0

        # A playlist cursor is stable even when the web queue changes and when a
        # song appears more than once. Prefer it over searching the global queue by
        # video id, which can loop back to the first duplicate or page the wrong
        # user's/newer play.
        if queue_id:
            playlist = await runtime.Supporting.get_playlist_tracks(queue_id)
            if playlist is None:
                return jsonify({'tracks': [], 'next_offset': offset})
            batch = playlist[offset:offset + limit]
            return jsonify({'tracks': batch, 'next_offset': offset + len(batch)})

        with runtime._np_lock:
            queue = list(runtime._now_playing.get('queue') or [])
            current_index = runtime._now_playing.get('queue_index') if runtime._now_playing.get('video_id') == after else None
        idx = current_index if (isinstance(current_index, int) and 0 <= current_index < len(queue)
                                and queue[current_index].get('video_id') == after) else next(
            (i for i in range(len(queue) - 1, -1, -1) if queue[i].get('video_id') == after), -1)
        tracks = []
        if idx >= 0:
            for item in queue[idx + 1:idx + 1 + limit]:
                tracks.append({
                    'title': item.get('title', ''),
                    'artist': item.get('artist', ''),
                    'video_id': item.get('video_id', ''),
                    'thumbnail': runtime._thumbnail_metadata(item.get('thumbnail')),
                    'duration_ms': item.get('duration_ms', 0),
                    'entry_id': item.get('entry_id'),
                })
        return jsonify({'tracks': tracks, 'next_offset': offset + len(tracks)})

    return _SKILL_QUEUE_WINDOW, _SKILL_QUEUE_BEHIND
