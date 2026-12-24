"""Playback sleep timers and expiry handling."""

from flask import jsonify
from flask import request
import json
import time


def register_timer_routes(app, runtime, *, now=time.time):
    @app.route('/api/app/sleep-timer/', methods=['GET', 'POST', 'DELETE'])
    def playback_sleep_timer():
        identity = runtime._current_identity()
        if request.method == 'DELETE':
            runtime._playback_timers.cancel(identity)
            return jsonify(ok=True)
        if request.method == 'POST':
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                return runtime.error_response('Expected a JSON object.', 400)
            if body.get('minutes') == 0 and not isinstance(body.get('minutes'), bool):
                runtime._playback_timers.cancel(identity)
                return jsonify(ok=True, deadline_ms=0, remaining_ms=0)
            room, member = runtime._jam_access_token()
            if room:
                target = dict(room=room, member=member['id'] if member else None,
                              user_id=member['user_id'] if member else None)
            else:
                target = runtime._playback_output.snapshot()
                if target['handoff_pending']:
                    return runtime.error_response('Wait for the playback device to finish switching.', 409)
                if target['playback_output'] == 'alexa' and not target.get('output_serial'):
                    return runtime.error_response('Choose an active Alexa device before setting a timer.', 409)
                if target['playback_output'] == 'phone' and not target.get('output_owner'):
                    return runtime.error_response('Choose an active playback device before setting a timer.', 409)
            try:
                timer = runtime._playback_timers.set(identity, body.get('minutes'), target)
            except ValueError as exc:
                return runtime.error_response(str(exc), 400)
        else:
            timer = runtime._playback_timers.get(identity)
        target = json.loads(timer['target']) if timer else {}
        return jsonify(deadline_ms=int(timer['deadline'] * 1000) if timer else 0,
                       remaining_ms=max(0, int((timer['deadline'] - now()) * 1000)) if timer else 0,
                       playback_output='jam' if target.get('room') else target.get('playback_output', ''),
                       output_owner=target.get('output_owner', ''))

    def _expire_playback_timer(timer):
        identity = timer['identity']
        current = runtime._playback_timers.get(identity)
        if not current or current['id'] != timer['id']:
            return
        # A long outage must not pause unrelated playback hours after the deadline.
        if now() - timer['deadline'] > 300:
            runtime._playback_timers.cancel(identity, timer['id'])
            return
        target = timer['target']
        identity_token = runtime._PLAYER_IDENTITY.set(identity)
        try:
            if target.get('room'):
                room, member = target['room'], target.get('member')
                if runtime._jam_token_valid(room) and (not member or runtime._jam_members.get(member, room, target['user_id'])):
                    runtime._jam_rooms.transact(room, 'pause', {}, member=member)
                    runtime._jam_drive(room)
            else:
                output = runtime._playback_output.snapshot()
                if output.get('handoff_pending'):
                    raise RuntimeError('Sleep timer is waiting for an output handoff')
                room = runtime._get_now_playing().get('_jam_driver_room')
                if room and runtime._jam_token_valid(room):
                    # A personal timer cannot take over a newly joined shared room.
                    runtime._playback_timers.cancel(identity, timer['id'])
                    return
                if runtime._sleep_same_output(target, output):
                    if output['playback_output'] == 'phone':
                        # Receiver commands are bound to the current playback lease;
                        # an offline/replaced phone cannot pause a later session.
                        runtime._mobile_devices.command(output['output_owner'], output['output_token'], 'pause', {}, timer['id'])
                    else:
                        with app.test_request_context('/alexa/command/', method='POST', json={
                                'serial': target['output_serial'], 'action': 'pause'}):
                            response = app.make_response(runtime.alexa_command())
                            if response.status_code >= 400:
                                raise RuntimeError('Sleep timer could not confirm Alexa pause')
            runtime._playback_timers.cancel(identity, timer['id'])
        finally:
            runtime._PLAYER_IDENTITY.reset(identity_token)

    def _playback_timer_loop():
        while True:
            time.sleep(1)
            try:
                for timer in runtime._playback_timers.due():
                    try:
                        _expire_playback_timer(timer)
                    except Exception:
                        runtime.logger.warning('Sleep timer pause will retry', exc_info=True)
            except Exception:
                runtime.logger.warning('Sleep timer scheduler unavailable', exc_info=True)

    return _expire_playback_timer, _playback_timer_loop
