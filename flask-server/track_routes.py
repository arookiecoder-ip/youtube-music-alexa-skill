"""Track listens, metadata and browser lyrics."""

from flask import jsonify
from flask import request
import asyncio


def register_track_routes(app, runtime):
    @app.route("/api/track/<video_id>/listen", methods=["POST"])
    def api_track_listen(video_id):
        """Phone playback uses the same YouTube history reporting as confirmed Echo plays."""
        if not runtime._logged_in() or runtime._jam_guest():
            return jsonify({'error': 'Account sign-in required.'}), 401
        if not runtime._valid_video_id(video_id):
            return jsonify({'error': 'Invalid video id.'}), 400
        from ytmusicapi.auth.types import AuthType
        body = request.get_json(silent=True) or {}
        identity = runtime._current_identity()
        expected_account = body.get('account_id') if isinstance(body, dict) else None
        if expected_account is not None and expected_account != runtime._identity_account_id(identity):
            return runtime.error_response('The signed-in account changed.', 409, code='history_account_changed')

        # Return success only after Google confirms the write. The phone retains
        # pending local history on failures and retries after reconnect.
        def submit():
            yt = runtime._get_ytmusic_home(identity)
            if yt.auth_type == AuthType.UNAUTHORIZED:
                raise PermissionError('YouTube Music authentication required.')
            song = yt.get_song(video_id)
            if not song:
                return runtime.error_response('Song unavailable.', 502)
            if (song.get('playabilityStatus') or {}).get('status') == 'LOGIN_REQUIRED':
                raise PermissionError('YouTube Music authentication required.')
            tracking = song.get('playbackTracking')
            playback = tracking.get('videostatsPlaybackUrl') if isinstance(tracking, dict) else None
            if not isinstance(playback, dict) or not playback.get('baseUrl'):
                # Google can return playable metadata without history tracking.
                # Keep the history write pending; this is not a backend outage or
                # confirmation that Google accepted the listen.
                return runtime.error_response('YouTube history sync is pending. Playback can continue.',
                                      409, code='history_sync_pending', retryable=True)
            result = yt.add_history_item(song)
            status = getattr(result, 'status_code', 0)
            if status in (401, 403):
                raise PermissionError('YouTube Music authentication required.')
            if status != 204:
                return runtime.error_response('Google rejected history sync.', 502)
            return jsonify({'ok': True})
        try:
            return runtime._with_youtube_auth_renewal(submit, identity)
        except PermissionError:
            return jsonify({'error': 'YouTube Music authentication required.'}), 403
        except Exception:
            runtime.logger.exception('Google history sync failed')
            return runtime.error_response('History sync failed. Retry later.', 502)


    @app.route("/api/track/<video_id>/metadata", methods=["GET"])
    async def api_track_metadata(video_id):
        """Read-only duration/credits lookup for artist previews with missing lengths."""
        if not runtime._valid_video_id(video_id):
            return jsonify({'error': 'Invalid video id.'}), 400
        metadata = await asyncio.to_thread(runtime._lookup_video_metadata, video_id)
        if not metadata:
            return jsonify({'error': 'Song metadata unavailable.'}), 404
        return jsonify(metadata)

    @app.route('/api/track/<video_id>/lyrics', methods=['GET'])
    def api_track_lyrics(video_id):
        if not runtime._valid_video_id(video_id):
            return runtime.error_response('Invalid video id.', 400)
        try:
            result = runtime._browser_lyrics.get(runtime._current_identity(), video_id, runtime._get_ytmusic_home(),
                                         refresh=request.args.get('refresh') == '1')
            return runtime._no_store(jsonify(result))
        except Exception:
            runtime.logger.warning('Browser lyrics lookup is temporarily unavailable')
            return runtime.error_response('Lyrics could not load. Try again shortly.', 503)
