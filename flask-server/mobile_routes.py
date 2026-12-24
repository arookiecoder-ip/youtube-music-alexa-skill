"""Mobile device presence, browser handoff and control routing."""

from flask import jsonify
from flask import request
import copy
import json
import time


def register_mobile_routes(app, runtime):
    def _pause_echo_for_mobile(serial):
        current = runtime._get_now_playing()
        if not current.get('playing') and not current.get('playback_processing'):
            return
        serial = runtime._playback_output.snapshot()['output_serial'] or serial
        if not serial:
            raise runtime.OutputConflict('Choose an Alexa device first.')
        runtime._cancel_pending_dispatch(serial)
        error = runtime._pause_echo_for_handoff(serial)
        if error and error.startswith('Playback changed'):
            raise runtime.OutputConflict(error)
        # Target selection takes priority when the source cannot confirm a stop.
        with runtime._np_lock:
            runtime._reset_progress(runtime._computed_position_ms())
            runtime._now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)

    def _finish_browser_close(owner, token):
        output = runtime._playback_output.snapshot()
        if output['output_token'] != token or output['output_owner'] != owner:
            return
        runtime._reconcile_mobile_output(quiet=True)
        # Re-registration during refresh preserves this tab's silent selection.
        if owner not in {device['id'] for device in runtime._mobile_devices.list(include_unavailable=True)}:
            runtime._playback_output.close_phone(owner)
        runtime._notify_sse()

    def _reconcile_mobile_output(closed_owner='', quiet=False):
        output = runtime._playback_output.snapshot()
        if output['playback_output'] != 'phone':
            return
        online = {d['id'] for d in runtime._mobile_devices.list(include_unavailable=True)}
        owner, controller = output['output_owner'], output['output_controller']
        with runtime._np_lock:
            closing = runtime._now_playing.get('_browser_closing')
            closing = closing if closing and closing['owner'] == owner and closing['token'] == output['output_token'] else None
            if closing:
                if owner in online:
                    runtime._now_playing.pop('_browser_closing', None)
                    return
                if time.monotonic() < closing['until']:
                    return
                closed_owner = owner
                quiet = True
        if owner in online and owner != closed_owner:
            with runtime._np_lock:
                runtime._now_playing.pop('_disconnected_phone_token', None)
                for key in ('playback_error', '_playback_error_event'):
                    error = runtime._now_playing.get(key)
                    source = error.get('source', error) if isinstance(error, dict) else {}
                    if isinstance(source, dict) and source.get('type') == 'device_offline' and source.get('offline_owner') == owner:
                        runtime._now_playing.pop(key, None)
            return
        # Presence can arrive after the first lease claim. Do not declare a live
        # lease disconnected solely because registration has not arrived yet.
        if owner and owner != closed_owner and output['phone_lease_ms'] > 0:
            return
        with runtime._np_lock:
            # An idle selection or an already closed output is not a new playback
            # failure. Repeated reads must not create another disconnect toast.
            if not owner:
                return
        # Only a currently foreground device may receive automatic failover.
        # A live lease fences network failures; a confirmed close releases it early.
        target = runtime._mobile_devices.foreground_candidate(owner, controller) if owner else ''
        if target and not output['handoff_pending']:
            with runtime._np_lock:
                saved = runtime._now_playing.get('_offline_phone_playing')
                was_playing = closing['playing'] if closing else saved[1] if saved and saved[0] == output['output_token'] else bool(runtime._now_playing.get('playing') or runtime._now_playing.get('playback_processing'))
                cursor = runtime._now_playing.get('_phone_report_cursor')
                position = (cursor[2] if owner != closed_owner and cursor and cursor[:2] == (output['output_token'], owner)
                            else runtime._computed_position_ms())
                if runtime._playback_output.fallback_phone(output['output_token'], target, source_closed=owner == closed_owner):
                    runtime._reset_progress(position)
                    runtime._now_playing.pop('_offline_phone_playing', None)
                    runtime._now_playing.pop('playback_error', None)
                    runtime._now_playing.pop('_playback_error_event', None)
                    runtime._now_playing.update(playing=was_playing, playback_confirmed=not was_playing,
                        playback_processing=was_playing, updated_at=time.time())
                    runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                    changed = True
                else:
                    return  # A concurrent explicit device choice wins.
            if changed:
                runtime._notify_sse()
                return
        # No eligible current device: retain the cursor without starting hidden clients.
        with runtime._np_lock:
            if runtime._playback_output.snapshot()['output_token'] != output['output_token']:
                return
            if not runtime._now_playing.get('video_id') and not runtime._now_playing.get('playing') and not runtime._now_playing.get('playback_processing'):
                return
            if runtime._now_playing.get('_disconnected_phone_token') == output['output_token']:
                return
            runtime._now_playing['_disconnected_phone_token'] = output['output_token']
            runtime._reset_progress(runtime._computed_position_ms())
            runtime._now_playing.pop('_offline_phone_playing', None)
            runtime._now_playing.update(playing=False, playback_confirmed=True, playback_processing=False,
                playback_error=None if quiet else {'type': 'device_offline', 'offline_owner': owner,
                    'message': 'The playback device disconnected. Choose an online device and tap play.'})
        runtime._notify_sse()

    def _mobile_handoff_snapshot(expected_token):
        """Read the stopped source cursor and queue under the same state lock."""
        with runtime._np_lock:
            current = runtime._playback_output.snapshot()
            if current['output_token'] != expected_token or current['handoff_pending']:
                raise runtime.OutputConflict('A newer device switch superseded this handoff.')
            snapshot = copy.deepcopy(runtime._np_snapshot('phone'))
            # Output ownership has its own lock and can change while queue state
            # is copied. Never pair that newer ownership with an older response.
            if runtime._playback_output.snapshot()['output_token'] != expected_token:
                raise runtime.OutputConflict('A newer device switch superseded this handoff.')
            return snapshot

    @app.route('/api/app/devices/', methods=['GET', 'POST'], strict_slashes=False)
    def app_mobile_devices():
        if request.method == 'GET':
            runtime._reconcile_mobile_output()
            return jsonify(devices=runtime._mobile_devices.list(), **runtime._playback_output.snapshot())
        body = request.get_json(silent=True) or {}
        owner = body.get('device_id')
        session_id = body.get('session_id')
        if not isinstance(owner, str) or not 1 <= len(owner) <= 128:
            return runtime.error_response('device_id required', 400)
        action = body.get('action')
        try:
            # With no loaded track there is no renderer to pause or hand off.
            # Commit only the destination, fencing concurrent play/device intents.
            if action in ('transfer', 'alexa'):
                with runtime._np_lock:
                    if (not runtime._now_playing.get('video_id') and not runtime._now_playing.get('playing')
                            and not runtime._now_playing.get('playback_processing')):
                        if action == 'transfer':
                            target = body.get('target_id')
                            if not isinstance(target, str) or not 1 <= len(target) <= 128:
                                return runtime.error_response('target_id required', 400)
                            runtime._mobile_devices.require_online(target)
                        else:
                            target = body.get('serial')
                            if not isinstance(target, str) or not target or target.startswith('mobile:'):
                                return runtime.error_response('Choose an Alexa device.', 400)
                        result = runtime._playback_output.select_idle_output(
                            'phone' if action == 'transfer' else 'alexa', target, body.get('output_token'))
                    else:
                        result = None
                if result is not None:
                    runtime._notify_sse()
                    return jsonify(result)
            if action == 'visibility':
                return jsonify(ok=runtime._mobile_devices.visibility(owner, session_id, body.get('foreground'), body.get('visibility_revision'), body.get('playing')))
            if action == 'foreground':
                # A foreground visit is a preference change, never a play command.
                # Keep active/buffering audio and recently paused sessions elsewhere.
                runtime._mobile_devices.online(owner, session_id, body.get('name'), [], body.get('volume'), foreground=True, visibility_revision=body.get('visibility_revision'))
                jam_room=runtime._now_playing.get('_jam_driver_room')
                if jam_room and runtime._jam_token_valid(jam_room):
                    # Foreground discovery is not an explicit Jam device change. A phone
                    # reconnect (or stale Echo availability) must not seize the renderer.
                    room_state=runtime._jam_rooms.transact(jam_room)
                    if any(o['device'] in room_state['selected'] and json.loads(o['details']).get('server_echo') and
                           json.loads(o['details']).get('identity')==runtime._current_identity() for o in runtime._jam_rooms.outputs(jam_room)):
                        return jsonify(default_selected=False, **runtime._playback_output.snapshot())
                offline_alexa = body.get('offline_alexa')
                verified_offline = False
                all_offline = False
                if isinstance(offline_alexa, str) and offline_alexa:
                    devices, error = runtime.alexa_remote.remote.devices()
                    all_offline = not error and isinstance(devices, list) and bool(devices) and not any(d.get('online') for d in devices)
                    verified_offline = not error and isinstance(devices, list) and any(
                        d.get('serial') == offline_alexa and d.get('online') is False for d in devices)
                with runtime._np_lock:
                    before = runtime._playback_output.snapshot()
                    current = runtime._now_playing
                    unavailable = verified_offline and before['playback_output'] == 'alexa' and (before['output_serial'] == offline_alexa or not before['output_serial'] and all_offline)
                    # A saved queue requires explicit resume, even if its browser closed.
                    # Only an empty initial session may follow a foreground visit.
                    selected_session = bool(current.get('video_id') or current.get('queue'))
                    blocked = (current.get('playing') or current.get('playback_processing') or before['handoff_pending'] or
                        selected_session)
                    selected = not before['handoff_pending'] and (unavailable or not blocked)
                    changed = selected and not (before['playback_output'] == 'phone' and before['output_owner'] == owner)
                    result = runtime._playback_output.select_idle_phone(owner, before['output_token']) if changed else before
                    if selected:
                        if unavailable:
                            runtime._reset_progress(runtime._computed_position_ms())
                        current.pop('playback_error', None)
                        current.pop('_disconnected_phone_token', None)
                        current.update(playing=False, playback_confirmed=True, playback_processing=False)
                    snapshot = runtime._np_snapshot(body.get('serial'))
                if selected:
                    runtime._notify_sse()
                return jsonify(default_selected=selected, now_playing=snapshot, **result)
            if action == 'online':
                commands = runtime._mobile_devices.online(owner, session_id, body.get('name'), body.get('ack', []), body.get('volume'), body.get('volume_steps'), foreground=body.get('foreground'), visibility_revision=body.get('visibility_revision'), kind=body.get('kind'), playing=body.get('playing'))
                retry_ms = 50
                busy = body.get('busy_commands')
                busy = set(busy[:32]) if isinstance(busy, list) and all(isinstance(value, str) for value in busy[:32]) else set()
                if body.get('wait') is True and not any(command['id'] not in busy for command in commands) and body.get('output_token') == runtime._playback_output.snapshot()['output_token']:
                    # Opt-in keeps older clients' six-second HTTP deadline compatible.
                    requested_wait = body.get('wait_seconds', 2)
                    wait_seconds = min(8, max(0, requested_wait)) if isinstance(requested_wait, (int, float)) and not isinstance(requested_wait, bool) else 2
                    if not runtime._mobile_devices.wait_bounded(body.get('revision'), wait_seconds):
                        retry_ms = 750
                    commands = runtime._mobile_devices.pending_commands(owner, session_id)
                    runtime._reconcile_mobile_output()
                runtime._reconcile_mobile_output()
                output = runtime._playback_output.snapshot()
                extra = {}
                # Send the full queue once to the newly granted destination. Stable
                # presence requests remain small, including while paused or playing.
                if (body.get('include_handoff_state') is True and output['playback_output'] == 'phone'
                        and output['output_owner'] == owner and not output['handoff_pending']
                        and body.get('accepted_token') != output['output_token']):
                    extra['now_playing'] = runtime._mobile_handoff_snapshot(output['output_token'])
                return jsonify(devices=runtime._mobile_devices.list(), commands=commands, revision=runtime._mobile_devices.revision, presence_wait_seconds=8, presence_retry_ms=retry_ms, **extra, **output)
            if action == 'resume':
                # Explicit Play may recover an orphaned output, but background
                # presence never grants another phone permission to start audio.
                runtime._mobile_devices.online(owner, session_id, body.get('name'), [])
                with runtime._np_lock:
                    before = runtime._playback_output.snapshot()
                    if body.get('output_token') != before['output_token']:
                        raise runtime.OutputConflict('Playback changed. Refresh and retry.')
                    if before['playback_output'] != 'phone' or before['handoff_pending']:
                        raise runtime.OutputConflict('Playback moved to another output.')
                    target = before['output_owner']
                    online = {d['id'] for d in runtime._mobile_devices.list(include_unavailable=True)}
                    if target and target in online and target != owner:
                        runtime._mobile_devices.command(target, before['output_token'], 'play', {}, body.get('command_id'))
                        return jsonify(default_selected=False, **before)
                    if target != owner and before['phone_lease_ms'] > 0:
                        raise runtime.OutputConflict('Waiting for the previous playback device to stop. Retry playback.')
                    result = before if target == owner else runtime._playback_output.select_idle_phone(owner, before['output_token'])
                    runtime._now_playing.pop('playback_error', None)
                    runtime._now_playing.pop('_disconnected_phone_token', None)
                    snapshot = runtime._np_snapshot(body.get('serial'))
                runtime._notify_sse()
                return jsonify(default_selected=True, now_playing=snapshot, **result)
            if action == 'offline':
                removed = runtime._mobile_devices.offline(owner, session_id)
                if removed:
                    with runtime._np_lock:
                        output = runtime._playback_output.snapshot()
                        deliberate = (body.get('reason') == 'pagehide' and owner.startswith('browser-')
                            and output['playback_output'] == 'phone' and output['output_owner'] == owner
                            and not output['handoff_pending'] and body.get('output_token') == output['output_token'])
                        if deliberate:
                            position = body.get('position_ms')
                            if isinstance(position, int) and not isinstance(position, bool) and position >= 0:
                                runtime._reset_progress(position)
                            else:
                                runtime._reset_progress(runtime._computed_position_ms())
                            runtime._now_playing['_browser_closing'] = {'owner':owner, 'token':output['output_token'],
                                'until':time.monotonic() + .8,
                                'playing':bool(runtime._now_playing.get('playing') or runtime._now_playing.get('playback_processing'))}
                            runtime._now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
                            runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                            runtime._now_playing['updated_at'] = time.time()
                            error = runtime._now_playing.get('playback_error') or {}
                            if isinstance(error, dict) and error.get('type') == 'device_offline':
                                runtime._now_playing.pop('playback_error', None)
                                runtime._now_playing.pop('_playback_error_event', None)
                    if deliberate:
                        runtime._delayed(.85, runtime._finish_browser_close, (owner, output['output_token']))
                    runtime._reconcile_mobile_output(closed_owner=owner, quiet=deliberate)
                    if not deliberate:
                        runtime._playback_output.close_phone(owner)
                    with runtime._np_lock:
                        latest = runtime._playback_output.snapshot()
                        if latest['playback_output'] == 'phone' and not latest['output_owner']:
                            runtime._reset_progress(runtime._computed_position_ms())
                            runtime._now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
                    runtime._notify_sse()
                return jsonify(ok=True)
            if action in ('alexa', 'alexa_handoff'):
                before = runtime._playback_output.snapshot()
                if body.get('output_token') != before['output_token']:
                    raise runtime.OutputConflict('Playback changed before this switch.')
                serial = str(body.get('serial') or '')
                if not serial or serial.startswith('mobile:'):
                    return runtime.error_response('Choose an Alexa device.', 400)
                fast = action == 'alexa_handoff'
                if fast:
                    if (before['playback_output'] != 'phone' or before['output_owner'] != owner
                            or body.get('source_paused') is not True or before['handoff_pending']):
                        raise runtime.OutputConflict('Only the paused source phone may acknowledge this handoff.')
                    position, was_playing = body.get('position_ms'), body.get('playing')
                    if isinstance(position, bool) or not isinstance(position, int) or position < 0 or not isinstance(was_playing, bool):
                        return runtime.error_response('Invalid paused handoff cursor.', 400)
                    with runtime._np_lock:
                        # Bind the frozen cursor to the selected queue entry before
                        # releasing its owner. A stale switch must not seek a new song.
                        index = runtime._now_playing.get('queue_index', -1)
                        queue = runtime._now_playing.get('queue') or []
                        entry = queue[index] if 0 <= index < len(queue) else {}
                        if (runtime._now_playing.get('video_id') != body.get('video_id') or
                                (entry.get('entry_id') and entry['entry_id'] != body.get('current_entry_id'))):
                            raise runtime.OutputConflict('The song changed before this device switch.')
                        # Ownership and cursor commit under the same lock.
                        # Already holding _np_lock: do not invoke the ordinary
                        # claim callback, which acquires it again and notifies SSE.
                        # The acknowledged source needs no wait; commit ownership,
                        # cursor and paused state atomically, then notify below.
                        result = runtime._playback_output.alexa(serial, wait=False,
                            expected_owner=owner, expected_token=before['output_token'], source_paused=True)
                        runtime._reset_progress(position)
                        runtime._now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
                        runtime._now_playing['alexa_intent_at'] = time.time()
                        runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                        runtime._now_playing['updated_at'] = time.time()
                else:
                    was_playing = bool(runtime._get_now_playing().get('playing'))
                    if before['playback_output'] == 'alexa' and before['output_serial'] and before['output_serial'] != serial:
                        runtime._pause_echo_for_mobile(before['output_serial'])
                    result = runtime._claim_alexa_output(serial)
                if was_playing:
                    current = runtime._get_now_playing()
                    video = current.get('video_id')
                    if runtime._valid_video_id(video):
                        with runtime._np_lock:
                            position = runtime._computed_position_ms()
                        runtime._update_now_playing(playing=True, playback_confirmed=False, playback_processing=True)
                        runtime._schedule_play_dispatch(serial, video, position, delay=0)
                runtime._notify_sse()
                return jsonify(result)
            target = body.get('target_id')
            if action in ('transfer', 'command') and (not isinstance(target, str) or not 1 <= len(target) <= 128):
                return runtime.error_response('target_id required', 400)
            if action == 'transfer':
                before = runtime._playback_output.snapshot()
                was_playing = bool(runtime._get_now_playing().get('playing'))
                runtime._mobile_devices.require_online(target)
                result = runtime._playback_output.transfer_phone(target, body.get('output_token'),
                    lambda: runtime._pause_echo_for_mobile(str(body.get('serial') or '')), on_change=runtime._notify_sse, controller=owner if any(d['id'] == owner for d in runtime._mobile_devices.list()) else '')
                if before['playback_output'] == 'alexa' and runtime._playback_output.snapshot()['output_token'] == result['output_token']:
                    with runtime._np_lock:
                        runtime._now_playing.update(playing=was_playing, playback_confirmed=True, playback_processing=False)
                runtime._notify_sse()
                if body.get('include_state') is True:
                    return jsonify(**result, now_playing=runtime._mobile_handoff_snapshot(result['output_token']))
                return jsonify(result)
            if action == 'command':
                output = runtime._playback_output.snapshot()
                if output['playback_output'] != 'phone' or output['output_owner'] != target or output['handoff_pending']:
                    raise runtime.OutputConflict('Playback output changed. Refresh and retry.')
                if body.get('output_token') != output['output_token']:
                    raise runtime.OutputConflict('This control belongs to an older playback session.')
                command = body.get('command')
                if command not in ('play', 'pause', 'next', 'previous', 'seek', 'song', 'queue', 'next_items', 'append', 'remove', 'reorder', 'shuffle', 'repeat', 'tool', 'volume'):
                    return runtime.error_response('invalid device command', 400)
                payload = body.get('payload') or {}
                if not isinstance(payload, dict) or len(json.dumps(payload)) > 2_000_000:
                    return runtime.error_response('invalid device command payload', 400)
                if command == 'volume' and (isinstance(payload.get('value'), bool) or not isinstance(payload.get('value'), int) or not 0 <= payload['value'] <= 100):
                    return runtime.error_response('invalid device volume', 400)
                runtime._mobile_devices.command(target, output['output_token'], command, payload, body.get('command_id'))
                return jsonify(ok=True)
        except ValueError as error:
            return runtime.error_response(str(error), 400)
        return runtime.error_response('invalid device action', 400)

    @app.before_request
    def route_mobile_web_controls():
        """Reuse all web music actions while directing them to the selected phone, never Echo."""
        paths = {'/alexa/command': 'transport', '/alexa/seek': 'seek', '/alexa/play': 'song',
                 '/alexa/play_queue': 'queue', '/alexa/queue_add': 'append',
                 '/alexa/queue_remove': 'remove', '/alexa/queue_reorder': 'reorder',
                 '/alexa/shuffle_queue': 'shuffle', '/alexa/volume': 'volume'}
        action = paths.get(request.path.rstrip('/'))
        if not action:
            return
        body = request.get_json(silent=True) or {} if request.method == 'POST' else {}
        serial = runtime._effective_serial(str(body.get('serial') or request.args.get('serial') or ''))
        if not serial.startswith('mobile:'):
            return
        output = runtime._playback_output.snapshot()
        if runtime._jam_guest() and request.method == 'POST':
            # A guest holds no lease of its own; the room's current token is the
            # authorization to drive the host's selected speaker.
            body['output_token'] = output['output_token']
        target = serial[len('mobile:'):]
        if output['playback_output'] != 'phone' or output['output_owner'] != target or output['handoff_pending']:
            raise runtime.OutputConflict('Playback changed. Select the active device again.')
        try:
            runtime._mobile_devices.require_online(target)
        except ValueError as error:
            return runtime.error_response(str(error), 409)
        if request.method == 'GET':
            if action != 'volume':
                return runtime.error_response('invalid mobile control', 400)
            volume = next((d.get('volume') for d in runtime._mobile_devices.list() if d['id'] == target), None)
            return jsonify(volume=volume, available=volume is not None)
        if body.get('output_token') != output['output_token']:
            raise runtime.OutputConflict('This control belongs to an older playback session.')
        if action in ('remove', 'reorder') and body.get('expected_queue_version') is not None:
            with runtime._np_lock:
                if body['expected_queue_version'] != runtime._queue_version_locked():
                    raise runtime.OutputConflict('The queue changed before this edit. Retry.')
        payload = dict(body)
        if action == 'transport':
            action = body.get('action')
            if action not in ('play', 'pause', 'next', 'previous', 'volume'):
                return runtime.error_response('invalid mobile transport', 400)
        elif action == 'seek':
            try:
                value = body.get('position_ms')
                if value is None:
                    value = float(body.get('position_seconds') or 0) * 1000
                if isinstance(value, bool):
                    raise ValueError('boolean position')
                payload['position_ms'] = max(0, int(value))
            except (ValueError, TypeError, OverflowError):
                return runtime.error_response('invalid seek position', 400)
            # Bind at dispatch AND execution. Ownership alone does not identify a
            # song: the same browser keeps its lease across next/previous/repeat.
            with runtime._np_lock:
                current = runtime._now_playing
                expected_index = body.get('expected_queue_index')
                if expected_index is not None and (isinstance(expected_index, bool)
                        or not isinstance(expected_index, int) or expected_index != current.get('queue_index')):
                    return runtime.error_response('queue changed while seeking', 409)
                if body.get('video_id') and body['video_id'] != current.get('video_id'):
                    return runtime.error_response('playback changed while seeking', 409)
                if not runtime._valid_video_id(current.get('video_id')):
                    return runtime.error_response('nothing is playing to seek', 409)
                payload['video_id'] = current['video_id']
                payload['expected_queue_index'] = current.get('queue_index', -1)
                queue = current.get('queue') or []
                at = current.get('queue_index', -1)
                if isinstance(at, int) and 0 <= at < len(queue):
                    payload['expected_entry_id'] = queue[at].get('entry_id')
                payload['expected_playback_instance'] = current.get('playback_instance')
        elif action == 'append':
            action = 'next_items' if body.get('position') == 'next' else 'append'
        elif action == 'remove':
            queue = runtime._get_now_playing().get('queue') or []
            index = body.get('index')
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(queue):
                return runtime.error_response('invalid queue index', 400)
            item = queue[index]
            if body.get('video_id') and body['video_id'] != item.get('video_id'):
                raise runtime.OutputConflict('The queue changed before this removal.')
            payload['id'] = item.get('entry_id') or item.get('video_id')
        elif action == 'reorder':
            payload.update({'from': body.get('from_index'), 'to': body.get('to_index')})
        if action == 'volume' and (isinstance(payload.get('value'), bool) or not isinstance(payload.get('value'), int) or not 0 <= payload['value'] <= 100):
            return runtime.error_response('invalid device volume', 400)
        if len(json.dumps(payload)) > 2_000_000:
            return runtime.error_response('device command too large', 400)
        runtime._mobile_devices.command(target, output['output_token'], action, payload, body.get('command_id'))
        candidate = (body.get('queue_items') or [{}])[0] if action == 'queue' else body
        return jsonify(ok=True, remote_device=True, now_playing=candidate)


    # Uncaught errors (ytmusicapi hiccups, YouTube layout changes, etc.) become
    # JSON 500s instead of Flask's HTML error page, so the Alexa skill can tell
    # "the service broke" apart from "the URL is unreachable".

    return (
        _pause_echo_for_mobile,
        _finish_browser_close,
        _reconcile_mobile_output,
        _mobile_handoff_snapshot,
    )
