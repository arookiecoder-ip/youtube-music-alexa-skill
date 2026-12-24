"""Output selection and confirmed Echo handoff."""

from flask import jsonify
from flask import request
import time


def register_output_routes(app, runtime):
    def _claim_alexa_output(serial='', wait=True, expected_owner=None, expected_token=None, source_paused=False):
        def changed():
            with runtime._np_lock:
                if runtime._playback_output.snapshot()['playback_output'] != 'alexa':
                    return  # A newer phone intent already superseded this handoff.
                runtime._reset_progress(runtime._computed_position_ms())
                runtime._now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
                # A start created before this confirmed handoff cannot reclaim
                # Alexa ownership merely because its webhook arrives late.
                runtime._now_playing['alexa_intent_at'] = time.time()
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                runtime._now_playing['updated_at'] = time.time()
            runtime._notify_sse()
        return runtime._playback_output.alexa(serial or '', on_change=changed, wait=wait,
                                       expected_owner=expected_owner, expected_token=expected_token, source_paused=source_paused)

    @app.errorhandler(runtime.OutputConflict)
    def handle_output_conflict(error):
        return jsonify({'error': {'code': 'output_changed', 'message': str(error)},
                        **runtime._playback_output.snapshot()}), 409


    _HANDOFF_PAUSE_TIMEOUT = 0.4

    def _pause_echo_for_handoff(serial):
        """Try to stop the source, without trapping playback on an unavailable Echo."""
        if getattr(runtime.alexa_remote.remote, "connection_state", None) is False:
            return None
        if runtime._get_now_playing().get("_alexa_auth_blocked") or runtime._known_alexa_auth_failure():
            return None
        started = time.monotonic()
        before = runtime._playback_output.snapshot()
        with runtime._np_lock:
            video = runtime._now_playing.get('video_id', '')
            token = runtime._now_playing.get('alexa_token') or ''
            previous_stop = runtime._now_playing.get('_alexa_stop_ack')
            intent = runtime._now_playing.get('alexa_intent_at')
        pause = getattr(runtime.alexa_remote.remote, 'handoff_pause', None)
        try:
            error = pause(serial) if pause else runtime.alexa_remote.remote.command(serial, 'pause')
        except Exception:
            runtime.logger.warning('Alexa source pause failed during output handoff', exc_info=True)
            error = 'Alexa could not confirm the source pause.'
        deadline = time.monotonic() + runtime._HANDOFF_PAUSE_TIMEOUT
        while True:
            output = runtime._playback_output.snapshot()
            with runtime._np_lock:
                stopped = runtime._now_playing.get('_alexa_stop_ack') or {}
                matching = (stopped is not previous_stop and stopped.get('received_at', 0) >= started
                            and stopped.get('video_id') == video
                            and (stopped.get('serial') == serial or (token and stopped.get('token') == token))
                            and (not token or stopped.get('token') == token))
                changed = (runtime._now_playing.get('video_id', '') != video
                           or (runtime._now_playing.get('alexa_token') or '') != token
                           or runtime._now_playing.get('alexa_intent_at') != intent)
            if (output['output_token'] != before['output_token']
                    or output.get('output_serial') != before.get('output_serial') or changed):
                return 'Playback changed while waiting for Alexa to stop. Retry the switch.'
            if error:
                return error
            if matching:
                return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(.05)

    @app.route('/api/app/output/', methods=['GET', 'POST'], strict_slashes=False)
    def app_playback_output():
        if request.method == 'GET':
            return jsonify(runtime._playback_output.snapshot())
        body = request.get_json(silent=True) or {}
        owner = body.get('output_owner')
        if not isinstance(owner, str) or not 1 <= len(owner) <= 128:
            return runtime.error_response('output_owner required', 400)
        action = body.get('action')
        if action == 'claim':
            source_playing = bool(runtime._get_now_playing().get('playing'))
            def pause_echo():
                if not runtime._alexa_access_enabled():
                    return
                current = runtime._get_now_playing()
                if not current.get('playing') and not current.get('playback_processing'):
                    return
                serial = runtime._playback_output.snapshot()['output_serial'] or body.get('serial')
                if not serial:
                    raise runtime.OutputConflict('Choose an Alexa device before moving active playback to the phone.')
                runtime._cancel_pending_dispatch(serial)
                error = runtime._pause_echo_for_handoff(serial)
                if error and error.startswith('Playback changed'):
                    raise runtime.OutputConflict(error)
            result = runtime._playback_output.phone(owner, pause_echo, str(body.get('serial') or ''))
            with runtime._np_lock:
                runtime._reset_progress(runtime._computed_position_ms())
                runtime._now_playing.pop('playback_error', None)
                runtime._now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                runtime._now_playing['updated_at'] = time.time()
            runtime._bump_playback_generation()
            runtime._notify_sse()
            if body.get('include_state') is True:
                with runtime._np_lock:
                    snapshot = runtime._np_snapshot(body.get('serial'))
                snapshot['playing'] = source_playing
                return jsonify(**result, now_playing=snapshot)
            return jsonify(result)
        if action == 'heartbeat':
            return jsonify(runtime._playback_output.heartbeat(owner, body.get('output_token')))
        if action == 'ack':
            position = body.get('position_ms')
            playing = body.get('playing')
            if position is not None and (isinstance(position, bool) or not isinstance(position, int) or position < 0):
                return runtime.error_response('invalid pause acknowledgement position', 400)
            if playing is not None and not isinstance(playing, bool):
                return runtime.error_response('invalid pause acknowledgement state', 400)
            with runtime._np_lock:
                result = runtime._playback_output.acknowledge(owner, body.get('output_token'))
                # Commit the actual paused source cursor before the target can read it.
                if position is not None:
                    runtime._reset_progress(position)
                if result['playback_output'] == 'phone':
                    if playing is not None:
                        runtime._now_playing['playing'] = playing
            runtime._notify_sse()
            return jsonify(result)
        return runtime.error_response('invalid output action', 400)

    return _claim_alexa_output, _HANDOFF_PAUSE_TIMEOUT, _pause_echo_for_handoff
