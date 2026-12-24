"""Track ratings and liked song retrieval."""

from flask import jsonify
from flask import request
import asyncio


def register_like_routes(app, runtime):
    @app.route("/alexa/like/", methods=["GET", "POST"])
    async def alexa_like():
        # A top-level cross-site GET can carry a SameSite=Lax browser cookie.
        # Keep the key-authenticated skill's GET contract; browser mutations must
        # use the JSON POST path protected by the session middleware.
        if request.method == 'GET' and not (runtime._valid_key_supplied() or request.environ.get('musicbox.alexa_token_authorized')):
            return runtime.error_response('Use POST to change liked songs.', 405)
        from ytmusicapi.auth.types import AuthType
        yt = runtime._get_ytmusic_home()
        if yt.auth_type == AuthType.UNAUTHORIZED:
            yt = runtime._local_library()
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            video_id = (body.get('video_id') or '').strip()
            action = (body.get('action') or 'LIKE').upper()
        else:
            video_id = request.args.get('video_id', '').strip()
            action = request.args.get('action', 'LIKE').upper()
        if not video_id:
            np = runtime._get_now_playing()
            video_id = np.get('video_id') or ''
        if not video_id:
            return jsonify({'error': 'No video_id provided and nothing playing'}), 400
        if not runtime._valid_video_id(video_id):
            return runtime.error_response('Invalid video id.', 400)
        if action not in ('LIKE', 'DISLIKE', 'INDIFFERENT'):
            return jsonify({'error': 'action must be LIKE, DISLIKE, or INDIFFERENT'}), 400
        try:
            if isinstance(yt, runtime.LocalLibrary):
                await asyncio.to_thread(yt.rate_song, video_id, action, request.get_json(silent=True) or runtime._metadata_from_queue(video_id) or {})
            else:
                await asyncio.to_thread(yt.rate_song, video_id, action)
            with runtime._playlist_tracks_cache_lock:
                runtime._playlist_tracks_cache.pop((runtime._current_identity(), 'LM'), None)
            runtime._liked_cache().update(video_id, action == 'LIKE')

            runtime._bump_liked_version()
            return jsonify({'ok': True, 'action': action, 'video_id': video_id})
        except Exception as e:
            runtime.logger.error('[alexa/like] rate_song failed video_id=%s: %s', video_id, e)
            return jsonify({'error': str(e)}), 500

    @app.route("/api/liked_songs/", methods=["GET"])
    async def api_get_liked_songs():
        """Return a lightweight list of liked video IDs for the web remote's
        heart-icon state. Uses the authenticated ytmusicapi instance so the
        caller must have a valid session or API key."""
        from ytmusicapi.auth.types import AuthType
        yt = runtime._get_ytmusic_home()
        if yt.auth_type == AuthType.UNAUTHORIZED:
            return jsonify({'liked_songs': [t['videoId'] for t in runtime._local_library().get_liked_songs(None)['tracks']]})
        try:
            identity = runtime._current_identity()
            def load():
                raw = runtime._get_ytmusic_home(identity).get_liked_songs(None)
                return [t['videoId'] for t in (raw.get('tracks') or []) if t.get('videoId')]
            video_ids, stale = await asyncio.to_thread(runtime._liked_cache(identity).get, load)
            pending = {key: value['rating'] for key, value, _ in runtime._local_library().rows('like')}
            video_ids = [key for key in video_ids if pending.get(key, 'LIKE') == 'LIKE']
            video_ids = list(dict.fromkeys(video_ids + [key for key, rating in pending.items() if rating == 'LIKE']))
            return jsonify({'liked_songs': video_ids, 'stale': stale})

        except Exception as e:
            runtime.logger.debug('[api/liked_songs] refresh unavailable: %s', type(e).__name__)
            return jsonify({'error': 'Liked songs temporarily unavailable', 'retryable': True}), 503

    return api_get_liked_songs
