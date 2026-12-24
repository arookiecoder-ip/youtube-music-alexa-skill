"""Echo transport authorization and dispatch failure handling."""

from datetime import datetime
from flask import request
import time


def build_echo_dispatch(runtime):
    def _accept_verified_alexa_retry():
        """Only a fresh, authenticated user play can release an auth-failure latch."""
        kind = request.headers.get('X-Alexa-Request-Type', '')
        intent = request.headers.get('X-Alexa-Intent-Name', '')
        manual = (kind == 'IntentRequest' and intent in {
            'PlaySongIntent', 'PlayArtistIntent', 'PlayAlbumIntent', 'StartPlaylistIntent', 'PlayAudio',
            'PlayGenreIntent', 'AMAZON.ResumeIntent', 'AMAZON.NextIntent', 'AMAZON.PreviousIntent',
            'SeekIntent', 'FastForwardIntent', 'RewindIntent', 'AMAZON.StartOverIntent', 'AMAZON.RepeatIntent'})
        if not manual and kind != 'PlaybackController.PlayCommandIssued':
            return False
        try:
            raw = request.headers.get('X-Alexa-Request-Timestamp', '')
            at = datetime.fromisoformat(raw.replace('Z', '+00:00')).timestamp()
        except (ValueError, TypeError, OverflowError):
            return False
        if not time.time()-60 <= at <= time.time()+5:
            return False
        with runtime._np_lock:
            since = runtime._now_playing.get('alexa_intent_at') or 0
            threshold = int(since) if '.' not in raw else since
            if not runtime._now_playing.get('_alexa_auth_blocked') or at < threshold:
                return False
            runtime._now_playing.update(_alexa_auth_blocked=False, playback_error=None, alexa_intent_at=time.time())
            runtime._now_playing.pop('_playback_error_event', None)
            if intent in ('AMAZON.ResumeIntent', 'PlayAudio') or kind == 'PlaybackController.PlayCommandIssued':
                video_id = runtime._now_playing.get('video_id')
                if runtime._valid_video_id(video_id):
                    # Resume the preserved failed selection, not an older DynamoDB song.
                    serial = runtime._playback_output.snapshot().get('output_serial') or None
                    runtime._arm_play(serial, video_id, runtime._computed_position_ms(), kind='resume')
        return True

    def _known_alexa_auth_failure():
        """A revoked last-used skill credential cannot justify a music fallback."""
        layer = runtime._multiuser_layer
        token_id = runtime._now_playing.get('_alexa_verified_token_id')
        if layer is None or not token_id:
            return None
        from multiuser.alexa_access import AccessDenied
        try:
            user, _credential = layer.alexa_access.current(token_id)
        except AccessDenied:
            return runtime._alexa_auth_error('', 'alexa_access_denied')
        if runtime._player_identity_for_user_id(user['id']) != runtime._current_identity():
            return runtime._alexa_auth_error('', 'alexa_access_denied')
        return None

    def _stop_alexa_auth_failure(error, code=None, expected_video=None, expected_intent=None, expected_output=None):
        failure = runtime._alexa_auth_error(error, code)
        if failure is None:
            return False
        with runtime._np_lock:
            output = runtime._playback_output.snapshot()
            if (output['playback_output'] != 'alexa'
                    or (expected_video is not None and runtime._now_playing.get('video_id') != expected_video)
                    or (expected_intent is not None and runtime._now_playing.get('alexa_intent_at') != expected_intent)
                    or (expected_output is not None and output['output_token'] != expected_output)):
                return False
            if runtime._now_playing.get('_alexa_auth_blocked'):
                return True
            runtime._reset_progress(runtime._computed_position_ms())
            runtime._now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
                                playback_error=failure, _alexa_auth_failure=failure, _alexa_auth_blocked=True, updated_at=time.time())
            runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
            runtime._now_playing['failed_playback_revision'] = runtime._now_playing['playback_revision']
            # Retire workers and callbacks from this attempt, even for the same song.
            runtime._now_playing['alexa_intent_at'] = time.time()
            with runtime._PENDING_DISPATCH_LOCK:
                pending = list(runtime._PENDING_DISPATCH.values())
                runtime._PENDING_DISPATCH.clear()
            with runtime._ARMED_PLAYS_LOCK:
                runtime._ARMED_PLAYS.clear()
            with runtime._TRIGGER_INFLIGHT_LOCK:
                runtime._TRIGGER_INFLIGHT.clear()
        for entry in pending:
            entry['timer'].cancel()
        runtime._notify_sse()
        return True

    def _report_alexa_auth_denial(user_id, code):
        # A late callback cannot cancel a newer user intent. Old clients without a
        # request timestamp remain rejected but cannot write playback diagnostics.
        try:
            raw = request.headers.get('X-Alexa-Request-Timestamp', '')
            at = datetime.fromisoformat(raw.replace('Z', '+00:00')).timestamp()
        except (ValueError, TypeError, OverflowError):
            return False
        if at > time.time() + 5:
            return False
        if time.time() - at > 60:
            request.environ['musicbox.alexa_denial_stale'] = True
            return False
        identity_token = runtime._PLAYER_IDENTITY.set(runtime._player_identity_for_user_id(user_id))
        try:
            with runtime._np_lock:
                intent = runtime._now_playing.get('alexa_intent_at') or 0
                threshold = int(intent) if '.' not in raw else intent
                if at < threshold:
                    request.environ['musicbox.alexa_denial_stale'] = True
                    return False
                if not (runtime._now_playing.get('playback_processing') or runtime._now_playing.get('playing')):
                    return False
                kind = request.headers.get('X-Alexa-Request-Type', '')
                if kind.startswith(('AudioPlayer.', 'PlaybackController.')):
                    supplied = request.headers.get('X-Alexa-Playback-Token', '')
                    parts = supplied.split('|')
                    actual = runtime._now_playing.get('alexa_token')
                    # A failure while buffering the successor can name that song
                    # while currentPlaybackState still proves the active stream.
                    current = request.headers.get('X-Alexa-Current-Playback-Token')
                    queued_current = kind == 'AudioPlayer.PlaybackFailed' and actual and current == actual
                    if (len(parts) < 2 or parts[1] != runtime._now_playing.get('video_id')) and not queued_current:
                        request.environ['musicbox.alexa_denial_stale'] = True
                        return False
                    if actual and actual != supplied and not runtime._now_playing.get('playback_processing') and not queued_current:
                        request.environ['musicbox.alexa_denial_stale'] = True
                        return False
                out = runtime._playback_output.snapshot()
                if out['playback_output'] != 'alexa':
                    return False
                video, output = runtime._now_playing.get('video_id'), out['output_token']
            stopped = runtime._stop_alexa_auth_failure('', code, video, intent, output)
            if not stopped:
                request.environ['musicbox.alexa_denial_stale'] = True
            return stopped
        finally:
            runtime._PLAYER_IDENTITY.reset(identity_token)

    def _fail_play_dispatch(video_id, intent, output_token, error):
        """A late offline response must never stop a newer song or phone handoff."""
        if runtime._alexa_auth_error(error):
            return runtime._stop_alexa_auth_failure(error, expected_video=video_id,
                expected_intent=intent, expected_output=output_token)
        with runtime._np_lock:
            output = runtime._playback_output.snapshot()
            if (output['playback_output'] != 'alexa' or output['output_token'] != output_token
                    or runtime._now_playing.get('video_id') != video_id
                    or runtime._now_playing.get('alexa_intent_at') != intent):
                return False
            runtime._reset_progress(runtime._computed_position_ms())
            runtime._now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
                playback_error={'type': 'dispatch_error', 'message': str(error)})
            runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
            runtime._now_playing['updated_at'] = time.time()
        runtime._notify_sse()
        return True

    def _device_dispatch_failed(error):
        """A command to the Echo failed (usually offline/unreachable). Playback is
        no longer under our control, so stop claiming it's live — this freezes the
        progress bar on every open remote instead of ticking on forever — then
        surface a clear 502."""
        failure = runtime._alexa_auth_error(error)
        if failure:
            runtime._stop_alexa_auth_failure(error)
            return runtime.error_response(failure['message'], 403, code=failure['code'])
        with runtime._np_lock:
            runtime._reset_progress(runtime._computed_position_ms())
            runtime._now_playing.update(playing=False, playback_processing=False, playback_confirmed=False)
        runtime._update_now_playing(playing=False, playback_processing=False, playback_confirmed=False)
        return runtime.error_response(error or 'Device is offline or unreachable.', 502)

    return (
        _accept_verified_alexa_retry,
        _known_alexa_auth_failure,
        _stop_alexa_auth_failure,
        _report_alexa_auth_denial,
        _fail_play_dispatch,
        _device_dispatch_failed,
    )
