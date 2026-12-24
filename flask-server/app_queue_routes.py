"""Phone queue transitions and optimistic revision checks."""

from flask import jsonify
from flask import request
import secrets
import time


def register_app_queue_routes(app, runtime):
    @app.route("/api/app/queue/", methods=["POST"], strict_slashes=False)
    def app_queue():
        """Publish phone playback, or install an explicitly fenced Echo queue."""
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return runtime.error_response('JSON object required', 400)
        action = body.get('action')
        if action not in ('start', 'next', 'extend', 'current', 'clear'):
            return runtime.error_response('invalid queue action', 400)
        owner, output_token = body.get('output_owner'), body.get('output_token')
        output = runtime._playback_output.snapshot()
        alexa_serial = body.get('alexa_serial')
        start_playback = body.get('start_playback', False)
        if not isinstance(start_playback, bool) or start_playback and (alexa_serial is None or action != 'start'):
            return runtime.error_response('start_playback requires a fenced Alexa queue start', 400)
        dispatch_fence = None
        if alexa_serial is not None:
            if (not isinstance(alexa_serial, str) or not alexa_serial or owner is not None or
                    output['playback_output'] != 'alexa' or output['output_serial'] != alexa_serial or
                    not isinstance(output_token, str) or output_token != output['output_token']):
                raise runtime.OutputConflict('Playback moved to another output. Refresh before changing the Alexa queue.')
        if owner is not None or output['playback_output'] == 'phone':
            if not runtime._playback_output.owns_phone(owner, output_token):
                raise runtime.OutputConflict('Playback moved to another output. Refresh before changing the queue.')
        playback_instance = body.get('playback_instance')
        if playback_instance is not None and (not isinstance(playback_instance, str) or not 1 <= len(playback_instance) <= 128):
            return runtime.error_response('invalid playback_instance', 400)
        report_sequence = body.get('report_sequence')
        if report_sequence is not None and (owner is None or isinstance(report_sequence, bool)
                or not isinstance(report_sequence, int) or report_sequence < 1 or action not in ('start', 'current', 'clear')):
            return runtime.error_response('invalid report_sequence', 400)
        if action == 'clear':
            with runtime._np_lock:
                if not runtime._playback_output.owns_phone(owner, output_token):
                    raise runtime.OutputConflict('Playback moved to another output.')
                if report_sequence is not None:
                    previous_report = runtime._now_playing.get('_browser_report_sequence')
                    if previous_report and previous_report[0] == output_token and previous_report[1] >= report_sequence:
                        return jsonify(ok=True, stale_report=True)
                    runtime._now_playing['_browser_report_sequence'] = (output_token, report_sequence)
                runtime._now_playing.pop('_playback_error_event', None)
                runtime._now_playing.update(playing=False, playback_processing=False, playback_confirmed=True,
                    video_id='', title='', artist='', artists=[], thumbnail='', duration_ms=0,
                    queue=[], queue_index=-1, queue_web_dirty=True, playback_error=None, playback_instance=None)
                runtime._reset_progress(0)
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                runtime._now_playing['updated_at'] = time.time()
            runtime._bump_playback_generation()
            runtime._notify_sse()
            return jsonify(ok=True)
        command_id = body.get('command_id')
        if command_id is not None and (not isinstance(command_id, str) or not 1 <= len(command_id) <= 128):
            return runtime.error_response('invalid command_id', 400)
        after = body.get('after')
        browser_listen = None
        raw_tracks = body.get('tracks', [])
        if not runtime._valid_video_id(after) or not isinstance(raw_tracks, list):
            return runtime.error_response('valid after and tracks array required', 400)
        max_tracks = 5000 if action == 'start' else 200
        if (action == 'current' and raw_tracks) or (action != 'current' and not 1 <= len(raw_tracks) <= max_tracks):
            return runtime.error_response('current requires no tracks; start requires 1-5000 tracks; edits require 1-200 tracks', 400)
        playing = body.get('playing')
        buffering = body.get('buffering', False)
        if not isinstance(buffering, bool):
            return runtime.error_response('buffering must be boolean', 400)
        position = body.get('position_ms')
        if playing is not None and not isinstance(playing, bool):
            return runtime.error_response('playing must be boolean', 400)
        if position is not None and (isinstance(position, bool) or not isinstance(position, int) or position < 0):
            return runtime.error_response('position_ms must be a nonnegative integer', 400)
        requested_index = body.get('queue_index')
        if requested_index is not None and (isinstance(requested_index, bool)
                                            or not isinstance(requested_index, int) or requested_index < 0):
            return runtime.error_response('queue_index must be a nonnegative integer', 400)
        tracks = []
        for raw in raw_tracks:
            if not isinstance(raw, dict) or not runtime._valid_video_id(raw.get('video_id')):
                return runtime.error_response('invalid queue track', 400)
            try:
                duration = max(0, int(raw.get('duration_ms') or 0))
            except (TypeError, ValueError, OverflowError):
                return runtime.error_response('invalid duration_ms', 400)
            tracks.append({'video_id': raw['video_id'], 'title': str(raw.get('title') or ''),
                           'artist': str(raw.get('artist') or ''),
                           'thumbnail': runtime._thumbnail_url(raw.get('thumbnail')), 'duration_ms': duration,
                           'entry_id': raw.get('entry_id')})
        with runtime._np_lock:
            if alexa_serial is not None:
                current_output = runtime._playback_output.snapshot()
                if (current_output['playback_output'] != 'alexa' or current_output['output_serial'] != alexa_serial or
                        current_output['output_token'] != output_token):
                    raise runtime.OutputConflict('Playback moved to another output.')
            if owner is not None and not runtime._playback_output.owns_phone(owner, output_token):
                raise runtime.OutputConflict('Playback moved to another output.')
            if report_sequence is not None:
                previous_report = runtime._now_playing.get('_browser_report_sequence')
                if previous_report and previous_report[0] == output_token and previous_report[1] >= report_sequence:
                    return jsonify(ok=True, stale_report=True)
            if command_id:
                try:
                    replay, digest = runtime._queue_commands.replay(command_id, body)
                except ValueError as error:
                    return runtime.error_response(str(error), 409)
                if replay is not None:
                    return jsonify(replay)
            expected_version = body.get('expected_queue_version')
            if expected_version is not None and action != 'start':
                if isinstance(expected_version, bool) or not isinstance(expected_version, int):
                    return runtime.error_response('invalid expected_queue_version', 400)
                if expected_version != runtime._queue_version_locked():
                    return runtime.error_response('shared queue revision changed', 409)
            queue = tracks if action == 'start' else list(runtime._now_playing.get('queue') or [])
            current_index = runtime._now_playing.get('queue_index', -1)
            if requested_index is not None:
                # Phone playback supplies the exact occurrence, including duplicate songs.
                # Reject a stale cursor without moving now-playing or truncating the shared queue.
                if (requested_index >= len(queue) or queue[requested_index].get('video_id') != after):
                    return runtime.error_response('phone queue cursor is stale', 409)
                idx = requested_index
            else:
                # Retain compatibility with existing clients that send only a video id.
                idx = current_index if (isinstance(current_index, int) and 0 <= current_index < len(queue)
                                       and queue[current_index].get('video_id') == after and action != 'start') else next(
                    (i for i, item in enumerate(queue) if item.get('video_id') == after), -1)
            current_entry_id = body.get('current_entry_id')
            if current_entry_id and idx >= 0 and queue[idx].get('entry_id') and queue[idx]['entry_id'] != current_entry_id:
                return runtime.error_response('phone queue occurrence is stale', 409)
            if idx < 0:
                return runtime.error_response('starting track must be in tracks' if action == 'start' else
                                      'current track is no longer in the shared queue', 400 if action == 'start' else 409)
            if action in ('next', 'extend') and runtime._now_playing.get('video_id') != after:
                return runtime.error_response('phone queue edit is stale', 409)
            live_position = runtime._computed_position_ms()
            audio_changed = runtime._now_playing.get('video_id') != after
            changed = action == 'start' or (action == 'current' and
                (runtime._now_playing.get('video_id') != after or current_index != idx))
            if action in ('start', 'current'):
                runtime._now_playing['playback_instance'] = playback_instance
                if report_sequence is not None:
                    runtime._now_playing['_browser_report_sequence'] = (output_token, report_sequence)
                if not buffering:
                    runtime._now_playing.pop('playback_error', None)
                    runtime._now_playing.pop('_playback_error_event', None)
                item = queue[idx]
                if (playing is True and not buffering and report_sequence is not None
                        and owner.startswith('browser-') and playback_instance):
                    occurrence = (owner, after, playback_instance)
                    if runtime._now_playing.get('_browser_history_occurrence') != occurrence:
                        runtime._now_playing['_browser_history_occurrence'] = occurrence
                        browser_listen = (after, item.get('title', ''), item.get('artist', ''),
                                          item.get('thumbnail', ''))
                runtime._now_playing.update({'video_id': after, 'queue_index': idx,
                                     'title': item.get('title', ''), 'artist': item.get('artist', ''),
                                     'artists': item.get('artists', []), 'thumbnail': item.get('thumbnail', ''),
                                     'duration_ms': item.get('duration_ms', 0), 'playback_processing': False})
                if playing is not None:
                    runtime._now_playing.pop('_offline_phone_playing', None)
                    if playing or runtime._now_playing.get('playing'):
                        runtime._now_playing['_last_playback_activity_at'] = time.time()
                    runtime._now_playing['playing'] = playing
                    runtime._now_playing['playback_confirmed'] = not buffering
                    runtime._now_playing['playback_processing'] = buffering
                elif action == 'start':
                    runtime._now_playing.update(playing=False, playback_confirmed=False)
                runtime._reset_progress(position if position is not None else (0 if changed else live_position))
                if owner is not None:
                    runtime._now_playing['_phone_report_cursor'] = (output_token, owner, runtime._now_playing.get('position_ms', 0))
                if changed or playing is not None:
                    runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
            if action == 'next':
                queue[idx + 1:idx + 1] = tracks
            elif action == 'extend':
                existing = {item.get('entry_id') or item.get('video_id') for item in queue}
                for track in tracks:
                    identity = track.get('entry_id') or track['video_id']
                    if identity not in existing:
                        queue.append(track); existing.add(identity)
            if action == 'start':
                runtime._now_playing['queue_session_id'] = secrets.token_hex(16)
            if action != 'current':
                runtime._now_playing.update(queue=queue, queue_web_dirty=True)
            runtime._now_playing['updated_at'] = time.time()
            if start_playback:
                runtime._now_playing.update(playing=True, playback_confirmed=False, playback_processing=True,
                                    alexa_intent_at=time.time(), _alexa_auth_blocked=False)
                dispatch_fence = (runtime._now_playing['alexa_intent_at'], output_token)
            if command_id:
                response = {'ok': True, 'queue_version': runtime._queue_version_locked(), 'alexa_scheduled': start_playback}
                runtime._queue_commands.record(command_id, digest, response)
            else:
                response = {'ok': True, 'alexa_scheduled': start_playback}
        runtime._notify_sse()
        if browser_listen:
            runtime._record_listen(*browser_listen)
        if owner is not None:
            runtime._playback_output.heartbeat(owner, output_token)
        if audio_changed:
            runtime._bump_playback_generation()
        if action == 'start' or audio_changed:
            # Phone publications only warm audio; dispatch requires an Echo fence.
            runtime._ensure_audio_ready_for_play(after, wait=False)
        if start_playback:
            runtime._schedule_play_dispatch(alexa_serial, after, offset_ms=position or 0,
                                    expected_intent=dispatch_fence[0], expected_output=dispatch_fence[1])
        return jsonify(response)
