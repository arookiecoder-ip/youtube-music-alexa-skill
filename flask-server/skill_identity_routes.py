"""Skill account binding, armed payload delivery and readiness checks."""

from flask import jsonify
from flask import request
import asyncio
import copy
import os
import re
import time


def register_skill_identity_routes(app, runtime):
    def _peek_armed_payload(serial=None, include_resume_stream=False):
        peeked = runtime._peek_armed_play(serial)
        if not peeked:
            return {'video_id': None}
        video_id, offset_ms, armed_at, kind = peeked
        if kind == 'resume' and request.environ.get('musicbox.alexa_token_authorized'):
            with runtime._np_lock:
                if runtime._now_playing.get('video_id') == video_id:
                    runtime._now_playing['_alexa_verified_intent_at'] = runtime._now_playing.get('alexa_intent_at')
        payload = {'video_id': video_id, 'offset_ms': offset_ms,
                   'armed_at': armed_at, 'kind': kind}
        if include_resume_stream and kind == 'resume':
            # Supporting mints a new account/device-scoped capability using this
            # request's verified binding. Never hand out a previously stored URL.
            stream = asyncio.run(runtime.Supporting.get_stream(video_id))
            if stream:
                payload['resume_stream'] = stream
        return payload

    def _consume_armed_payload(serial=None, include_stream=False):
        armed = runtime._consume_armed_play(serial)
        if not armed:
            return {'video_id': None}
        video_id, offset_ms, armed_at, kind = armed
        if request.environ.get('musicbox.alexa_token_authorized'):
            with runtime._np_lock:
                if runtime._now_playing.get('video_id') == video_id:
                    runtime._now_playing['_alexa_verified_intent_at'] = runtime._now_playing.get('alexa_intent_at')
        # The outstanding trigger has now been served, so a later click may send a
        # fresh one. Until this point additional clicks only re-arm (see
        # _trigger_in_flight), which is what stops the Echo playing every song in a
        # rapid-click burst one after another.
        runtime._clear_trigger_inflight(serial)
        # New clients can start from this response instead of requesting the same
        # song again through /stream_video/. Old clients keep the original shape.
        payload = {'video_id': video_id, 'offset_ms': offset_ms,
                   'armed_at': armed_at, 'kind': kind}
        if include_stream and kind == 'play':
            with runtime._np_lock:
                current = runtime._now_playing.get('video_id')
                queue = runtime._now_playing.get('queue') or []
                index = runtime._now_playing.get('queue_index', -1)
                selected = isinstance(index, int) and 0 <= index < len(queue)
                start = max(0, index - runtime._SKILL_QUEUE_BEHIND) if selected and len(queue) > runtime._SKILL_QUEUE_WINDOW else 0
                queue = copy.deepcopy(queue[start:start + runtime._SKILL_QUEUE_WINDOW])
            if current == video_id and selected:
                queue = [{'title': row.get('title', ''), 'artist': row.get('artist', ''),
                          'video_id': row.get('video_id', ''),
                          'thumbnail': runtime._thumbnail_metadata(row.get('thumbnail')),
                          'duration_ms': row.get('duration_ms', 0)} for row in queue]
                metadata = queue[index - start]
                if metadata.get('video_id') == video_id and metadata.get('title'):
                    stream = asyncio.run(runtime.Supporting.get_stream(video_id))
                    if stream:
                        # A repeated song keeps its actual selected queue occurrence.
                        payload['startup'] = {'song_info': {'metadata': metadata, 'stream': stream},
                                              'playlist': queue, 'queue_index': index - start}
        return payload

    def _log_skill_runtime_timing():
        try:
            value = float(request.headers.get('X-Skill-SDK-Load-Ms', ''))
            if 0 <= value <= 60000:
                runtime.logger.info('[skill-runtime-timing] sdk_load_ms=%.0f', value)
        except (ValueError, TypeError):
            pass

    @app.get('/api/alexa/identity/')
    def alexa_account_identity():
        binding = request.environ.get('musicbox.alexa_binding')
        if binding is None:
            return runtime.error_response('This Echo is not authorized for this account.', 403)
        kind = request.headers.get('X-Alexa-Request-Type', '')
        parts = request.headers.get('X-Alexa-Playback-Token', '').split('|')
        if kind.startswith('AudioPlayer.') and len(parts) >= 3 and re.fullmatch(r'i[0-9a-f]{1,20}', parts[2]):
            with runtime._np_lock:
                intent = runtime._now_playing.get('alexa_intent_at')
                expected = 'i' + format(int((intent or 0) * 1000000), 'x')
                pending_play = (runtime._now_playing.get('playing') and runtime._now_playing.get('playback_processing'))
                stale = intent and parts[2] != expected and (kind != 'AudioPlayer.PlaybackStopped' or pending_play)
            if stale:
                # Reject before the SDK reads or writes DynamoDB: ignoring the
                # later webhook alone can still let an older snapshot overwrite
                # the replacement control's persisted player state.
                return runtime.error_response('A newer playback request superseded this request.', 403,
                                      code='stale_alexa_request')
        runtime._log_skill_runtime_timing()
        if request.headers.get('X-MusicBox-Control-Launch') == '2':
            remember = getattr(runtime.alexa_remote.remote, 'remember_control_skill', None)
            if callable(remember):
                remember(request.headers.get('X-MusicBox-Application-Id'))
        payload = {'binding': binding['version']}
        with runtime._np_lock:
            intent = runtime._now_playing.get('alexa_intent_at')
            if intent and runtime._now_playing.get('playback_processing'):
                payload['control_revision'] = 'i' + format(int(intent * 1000000), 'x')
                payload['control_video'] = runtime._now_playing.get('video_id')
        if (request.args.get('include_control') == '1'
                and request.headers.get('X-MusicBox-Control-Launch') == '2'
                and request.headers.get('X-Alexa-Request-Type') == 'LaunchRequest'):
            armed = runtime._peek_armed_play()
            cancelled = False
            settled = False
            with runtime._np_lock:
                current = runtime._now_playing.get('alexa_intent_at') or 0
                recent = armed and armed[0] == runtime._now_playing.get('video_id') and 0 <= time.time() - armed[2] <= 30
                served = runtime._now_playing.get('_alexa_control_launch_served')
                pending = (recent
                           and runtime._now_playing.get('playback_processing')
                           and runtime._playback_output.snapshot()['playback_output'] == 'alexa'
                           and armed[2] >= current and armed[3] in ('play', 'resume'))
                cancelled = ((current and served == current and 0 <= time.time() - current <= 30) or
                             (recent and armed[2] < current and not runtime._now_playing.get('playing')))
                if (not pending and current and 0 <= time.time() - current <= 30
                        and runtime._now_playing.get('playback_processing')
                        and runtime._playback_output.snapshot()['playback_output'] == 'alexa'):
                    # A launch for the previous click arrived before its replacement was armed.
                    cancelled = True
                if pending and not cancelled:
                    runtime._now_playing['_alexa_control_launch_served'] = current
                elif cancelled:
                    pending = False
                    origin = runtime._now_playing.get('_alexa_resume_from_paused') or {}
                    pause = runtime._now_playing.get('_alexa_pause_pending') or {}
                    output = runtime._playback_output.snapshot()
                    if (armed and armed[3] == 'resume' and origin.get('intent_at') != served
                            and origin.get('video_id') == armed[0]
                            and origin.get('intent_at', float('inf')) <= armed[2] < current
                            and origin.get('output_token') == output['output_token']
                            and pause.get('intent_at') == current
                            and not runtime._now_playing.get('playing')
                            and not runtime._now_playing.get('playback_confirmed')):
                        # The source was already confirmed paused and this
                        # resume was never served. No Stop event can be expected.
                        runtime._now_playing.update(playing=False, playback_confirmed=True,
                                            playback_processing=False, updated_at=time.time())
                        runtime._now_playing.pop('_alexa_pause_pending', None)
                        settled = True
            if cancelled:
                payload['control'] = {'kind': 'cancelled'}
            if settled:
                runtime._notify_sse()
            if pending and armed[3] == 'resume':
                payload['control'] = runtime._peek_armed_payload(include_resume_stream=True)
            elif pending and armed[3] == 'play':
                payload['control'] = runtime._consume_armed_payload(include_stream=True)
        if request.args.get('include_resume') == '1':
            payload['resume'] = runtime._peek_armed_payload(include_resume_stream=True)
        if (request.args.get('include_play') == '1'
                and request.headers.get('X-Alexa-Request-Type') == 'IntentRequest'
                and request.headers.get('X-Alexa-Intent-Name') == 'PlaySongIntent'):
            payload['play'] = runtime._consume_armed_payload(include_stream=True)
        if request.headers.get('X-Skill-Auth-Overlap') == '1':
            runtime.logger.info('[skill-entry-timing] auth_overlap=1 request=%s',
                        request.headers.get('X-Alexa-Request-Type', ''))
        return runtime._no_store(jsonify(payload))

    @app.post('/api/alexa/link/')
    def link_alexa_account():
        return runtime.error_response('Echo pairing codes are no longer available.', 410)

    @app.get('/health/live')
    def health_live():
        return jsonify(status='alive')

    @app.get('/health/ready')
    def health_ready():
        try:
            with runtime.get_db() as conn:
                conn.execute('SELECT 1').fetchone()
            if os.environ.get('MULTI_USER_ENABLED') == '1' and runtime._multiuser_layer is None:
                raise RuntimeError('authentication unavailable')
        except Exception:
            return jsonify(status='unavailable'), 503
        return jsonify(status='ready', protocol_version=2)

    return _peek_armed_payload, _consume_armed_payload, _log_skill_runtime_timing
