"""Reconcile Echo playback callbacks with current queue and intent."""

from datetime import datetime
from flask import jsonify
from flask import request
import re
import sys
import time


def register_echo_event_routes(app, runtime):
    def _reconcile_buffered_alexa_start(token, offset_ms=0, event_at=None, second_precision=False):
        """One correction at most when Echo starts a successor superseded at the boundary.

        REPLACE_ENQUEUED has no expectedPreviousToken field. Even with validation,
        a track can finish between the skill response and device receipt.
        """
        parts = token.split('|')[:3]
        if len(parts) != 3 or not parts[2].startswith('q'):
            return None  # Voice/new plays and old skill tokens retain their behavior.
        with runtime._np_lock:
            record = runtime._alexa_queue_decisions.get(parts[2][1:])
            if not record:
                # Decisions are process-local, but the edited queue survives a
                # restart. Never let a recovered q-token reinstall Dynamo's old
                # queue. Reconstruct only from a matching live predecessor or a
                # restored Alexa selection with no newer transport intent.
                output = runtime._playback_output.snapshot()
                queue = runtime._now_playing.get('queue') or []
                index = runtime._now_playing.get('queue_index', -1)
                current = runtime._now_playing.get('video_id')
                tracked = runtime._now_playing.get('alexa_token')
                intent = runtime._now_playing.get('alexa_intent_at')
                pending = runtime._now_playing.get('_alexa_pending') or {}
                predecessor = (pending.get('current_video') == current and pending.get('token') == tracked
                    and pending.get('intent_at') == intent and pending.get('output_token') == output['output_token'])
                restored = (not tracked and not intent and not runtime._now_playing.get('playback_processing')
                    and runtime._now_playing.get('preferred_output') != 'phone')
                if (output['playback_output'] != 'alexa' or not queue or not (predecessor or restored)
                        or not isinstance(index, int) or not 0 <= index < len(queue)
                        or queue[index].get('video_id') != current):
                    return {'ok': True, 'ignored': 'untracked queued start', 'stop': True}
                record = dict(current_video=current, current_index=index, current_entry=queue[index].get('entry_id'),
                    token=tracked, intent_at=intent, output_token=output['output_token'],
                    loop=bool(pending.get('loop')) if predecessor else False,
                    restore_current=restored and current == parts[1])
                runtime._alexa_queue_decisions[parts[2][1:]] = record
                while len(runtime._alexa_queue_decisions) > 32:
                    runtime._alexa_queue_decisions.popitem(last=False)
            if record.get('corrected'):
                return {'ok': True, 'ignored': 'superseded queued start', 'stop': False}
            if (record.get('started') and runtime._now_playing.get('alexa_token') == token
                    and runtime._now_playing.get('video_id') == parts[1]):
                return {'ok': True, 'ignored': 'duplicate queued start', 'stop': False}
            watermark = max(float(runtime._now_playing.get('alexa_intent_at') or 0),
                            float(runtime._now_playing.get('alexa_event_at') or 0))
            if event_at is not None and event_at < (int(watermark) if second_precision else watermark):
                return {'ok': True, 'ignored': 'stale Alexa event', 'stop': False}
            output = runtime._playback_output.snapshot()
            if (output['playback_output'] != 'alexa' or output['output_token'] != record['output_token'] or
                    runtime._now_playing.get('alexa_intent_at') != record['intent_at'] or
                    (runtime._now_playing.get('alexa_token') and runtime._now_playing['alexa_token'] not in (record['token'], token)) or
                    (not runtime._now_playing.get('playing') and runtime._now_playing.get('_alexa_finished_token') != record['token'])):
                record['corrected'] = True
                return {'ok': True, 'ignored': 'superseded queued start', 'stop': True}
            runtime._queue_version_locked()
            queue = runtime._now_playing.get('queue') or []
            index = next((i for i, item in enumerate(queue) if record.get('current_entry') and item.get('entry_id') == record['current_entry']), record['current_index'])
            desired = queue[index] if record.get('restore_current') and 0 <= index < len(queue) else runtime._resolve_next_track(queue, record['current_video'], index)
            if desired is None and record.get('loop') and queue and index == len(queue) - 1 and queue[index].get('video_id') == record['current_video']:
                desired = queue[0]
            if desired and desired.get('video_id') == parts[1]:
                target = next(i for i, item in enumerate(queue) if item is desired)
                changed = runtime._now_playing.get('video_id') != parts[1] or runtime._now_playing.get('queue_index') != target
                now = time.time()
                # Validate and commit the occurrence atomically. A queue removal
                # cannot slip between validation and a later stale skill snapshot.
                runtime._now_playing.update(video_id=parts[1], queue_index=target,
                    title=desired.get('title', ''), artist=desired.get('artist', ''),
                    artists=desired.get('artists') or [], thumbnail=desired.get('thumbnail', ''),
                    duration_ms=desired.get('duration_ms', 0),
                    position_ms=runtime._alexa_sample_position(offset_ms, event_at, now) or max(0, offset_ms),
                    started_at=now, playing=True, playback_confirmed=True, playback_processing=False,
                    alexa_token=token, updated_at=now, _last_playback_activity_at=now)
                runtime._correct_alexa_clock_locked(output, token, '', offset_ms, event_at, force=True)
                runtime._now_playing.pop('_alexa_finished_token', None)
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                if event_at is not None:
                    runtime._now_playing['alexa_event_at'] = event_at
                record['started'] = True
                if changed:
                    runtime._bump_playback_generation()
                return {'accepted': True, 'queue': list(queue), 'queue_index': target, 'track_changed': changed}
            record['corrected'] = True
            if not desired:
                runtime._now_playing.update(playing=False, playback_processing=False, playback_confirmed=True)
                return {'ok': True, 'ignored': 'queue ended', 'stop': True}
            serial = output.get('output_serial')
            if not serial:
                return {'ok': True, 'ignored': 'superseded queued start', 'stop': True}
            target = next(i for i, item in enumerate(queue) if item is desired)
            runtime._now_playing.update(video_id=desired['video_id'], title=desired.get('title', ''),
                artist=desired.get('artist', ''), thumbnail=desired.get('thumbnail', ''),
                duration_ms=desired.get('duration_ms', 0), queue_index=target,
                position_ms=0, started_at=time.time(), playing=True,
                playback_processing=True, playback_confirmed=False, alexa_intent_at=time.time())
            runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
            runtime._bump_playback_generation()
            video_id, intent, output_token = desired['video_id'], runtime._now_playing['alexa_intent_at'], output['output_token']
        # The scheduler takes _np_lock to snapshot/fence dispatch. Never call it
        # while committing a buffered-track correction under that same Lock.
        runtime._schedule_play_dispatch(serial, video_id, expected_intent=intent, expected_output=output_token)
        return {'ok': True, 'ignored': 'superseded queued start', 'stop': True, 'correcting': True}

    @app.route("/alexa/state_event/", methods=["POST"])
    def alexa_state_event():
        if getattr(request, 'headers', {}).get('X-Skill-SDK-Load-Ms'):
            runtime._log_skill_runtime_timing()
        body = request.get_json(silent=True) or {}
        # Auth already handled by require_api_key middleware (key in ?key= param).
        event = body.get('event', '')
        # Alexa request creation time, not webhook delivery time: an old stop may
        # arrive after a same-song resume and must not pause the new playback.
        try:
            event_at = datetime.fromisoformat(str(body.get('event_timestamp', '')).replace('Z', '+00:00')).timestamp()
        except (ValueError, TypeError, OverflowError):
            event_at = None
        if event_at is not None and event in ('started', 'stopped'):
            runtime.logger.info('[echo-event-timing] event=%s callback_delivery_ms=%.0f',
                        event, max(0, time.time() - event_at) * 1000)
        event_token = str(body.get('token') or '')
        if event == 'shuffle':
            # Authorize the current stream and compare the complete previous order
            # while holding the playback lock. Never replace rows with client metadata.
            order = body.get('permutation')
            before = body.get('before')
            index = body.get('queue_index')
            if (not isinstance(order, list) or not isinstance(before, list) or
                    not 0 < len(order) == len(before) <= 5000 or type(index) is not int or
                    not 0 <= index < len(order) or any(type(i) is not int for i in order) or
                    sorted(order) != list(range(len(order)))):
                return runtime.error_response('Invalid shuffle order.', 400)
            with runtime._np_lock:
                queue = runtime._now_playing.get('queue') or []
                if (not event_token or event_token != runtime._now_playing.get('alexa_token') or
                        runtime._playback_output.snapshot()['playback_output'] != 'alexa' or
                        runtime._now_playing.get('_jam_driver_room') or
                        runtime._now_playing.get('queue_index') != index or
                        runtime._now_playing.get('video_id') != before[index] or
                        [row.get('video_id') for row in queue] != before):
                    return runtime.error_response('The active Echo queue changed.', 409)
                runtime._now_playing.update(queue=[queue[i] for i in order], queue_index=order.index(index),
                                    queue_web_dirty=True, updated_at=time.time())
            runtime._notify_sse()
            return jsonify(ok=True, shuffle_applied=True)
        if event in ('started', 'stopped', 'finished', 'failed'):
            parts = event_token.split('|')
            if len(parts) >= 3 and re.fullmatch(r'i[0-9a-f]{1,20}', parts[2]):
                with runtime._np_lock:
                    intent = runtime._now_playing.get('alexa_intent_at')
                    expected = 'i' + format(int((intent or 0) * 1000000), 'x')
                    pending_play = (runtime._now_playing.get('playing')
                                    and runtime._now_playing.get('playback_processing'))
                    if intent and parts[2] != expected and (event != 'stopped' or pending_play):
                        return jsonify({'ok': True, 'ignored': 'superseded playback intent'})
        if event == 'started':
            try:
                queued_offset = max(0, int(body.get('offset_in_ms', body.get('position_ms', 0)) or 0))
            except (TypeError, ValueError, OverflowError):
                queued_offset = 0
            reconciliation = runtime._reconcile_buffered_alexa_start(event_token, queued_offset, event_at,
                '.' not in str(body.get('event_timestamp', '')))
            if reconciliation and reconciliation.get('accepted'):
                # The live occurrence is already committed. Never feed the skill's
                # old queue through the generic started handler after releasing it.
                runtime._playback_failover_budget.reset()
                if 'volume' in body:
                    runtime._record_volume_state(body.get('serial'), body.get('volume'), notify=True)
                runtime._notify_sse()
                queue, index = reconciliation['queue'], reconciliation['queue_index']
                if index + 1 < len(queue):
                    runtime._bg_thread(runtime._prewarm_queue_audio, args=(queue, index))
                item = queue[index]
                if queued_offset < 5000 and not runtime._jam_guest():
                    runtime._record_listen(item['video_id'], item.get('title', ''), item.get('artist', ''), runtime._thumbnail_url(item.get('thumbnail')))
                if not int(item.get('duration_ms') or 0):
                    runtime._bg_thread(runtime._lookup_and_update_np, args=(item['video_id'],))
                return jsonify({'ok': True})
            elif reconciliation is not None:
                if reconciliation.get('correcting') or reconciliation.get('ignored') == 'queue ended':
                    runtime._notify_sse()
                return jsonify(reconciliation)
        pause_fence = None
        with runtime._np_lock:
            tracked_token = runtime._now_playing.get('alexa_token') or ''
            parts = event_token.split('|')
            occurrence_token = (len(parts) >= 3 and
                                re.fullmatch(r'(?:[0-9a-f]{24}|q[0-9a-f]{24}|i[0-9a-f]{1,20})', parts[2]))
            pending = runtime._now_playing.get('_alexa_pending') or {}
            output = runtime._playback_output.snapshot()
            failed_queued_intent = (event == 'failed' and occurrence_token
                and parts[2] == 'q' + str(pending.get('decision_id') or '')
                and parts[1] == body.get('video_id') == pending.get('next_video')
                and pending.get('intent_at') == runtime._now_playing.get('alexa_intent_at')
                and pending.get('output_token') == output.get('output_token')
                and output['playback_output'] == 'alexa')
            if failed_queued_intent and runtime._playback_revision_state.prefetched_next and runtime._playback_revision_state.prefetched_next.get('video_id') == parts[1]:
                # Failed buffered audio cannot later serve as evidence of playback.
                runtime._playback_revision_state.prefetched_next = None
            stopped_ack = runtime._now_playing.get('_alexa_stop_ack') or {}
            if (event == 'started' and event_token and event_token == tracked_token
                    and runtime._playback_output.snapshot()['playback_output'] == 'phone'):
                # An in-flight Started for the released current stream is not a
                # new voice intent. It must not steal ownership back after handoff.
                return jsonify({'ok': True, 'ignored': 'released Alexa stream', 'stop': True})
            if (event == 'started' and occurrence_token
                    and event_token == stopped_ack.get('token')):
                # A play occurrence cannot start again after it stopped. Timestamps
                # can be equal at Alexa's whole-second precision, so time alone
                # cannot reject this out-of-order Started callback.
                return jsonify({'ok': True, 'ignored': 'stopped playback occurrence'})
            if event in ('stopped', 'finished', 'failed') and event_token and tracked_token and event_token != tracked_token:
                pending_pause = runtime._now_playing.get('_alexa_pause_pending') or {}
                output = runtime._playback_output.snapshot()
                intent = float(runtime._now_playing.get('alexa_intent_at') or 0)
                earliest = intent if '.' in str(body.get('event_timestamp', '')) else int(intent)
                failed_current_intent = (event == 'failed' and occurrence_token
                    and len(parts) >= 3 and parts[2] == 'i' + format(int(intent * 1000000), 'x')
                    and parts[1] == body.get('video_id') == runtime._now_playing.get('video_id')
                    and output['playback_output'] == 'alexa')
                if failed_current_intent or (failed_queued_intent and parts[1] == runtime._now_playing.get('video_id')):
                    runtime._now_playing['alexa_token'] = event_token
                elif (event == 'stopped' and occurrence_token and event_at is not None
                        and event_at >= earliest and parts[1] == body.get('video_id')
                        and body.get('video_id') == runtime._now_playing.get('video_id')
                        and not runtime._now_playing.get('playing') and runtime._now_playing.get('playback_processing')
                        and output['playback_output'] == 'alexa'
                        and pending_pause.get('intent_at') == intent
                        and pending_pause.get('video_id') == runtime._now_playing.get('video_id')
                        and pending_pause.get('output_token') == output['output_token']):
                    # First-byte delivery can confirm a resume before Started
                    # installs its token. A fresh, matching Stop still completes
                    # the exact pause; old tokens and newer intents stay fenced.
                    pause_fence = dict(pending_pause)
                else:
                    return jsonify({'ok': True, 'ignored': 'stale playback token'})
            if event == 'finished' and not runtime._now_playing.get('playing'):
                return jsonify({'ok': True, 'ignored': 'paused or already finished'})
            if event == 'finished':
                prev_video_id = runtime._now_playing.get('video_id')
                finish_intent = runtime._now_playing.get('alexa_intent_at')
                finish_output = output['output_token']
            if event in ('stopped', 'finished'):
                incoming_video = body.get('video_id') or ''
                if (incoming_video and runtime._valid_video_id(incoming_video) and incoming_video != runtime._now_playing.get('video_id') or
                        (runtime._now_playing.get('playing') and runtime._now_playing.get('playback_processing')
                         and not runtime._now_playing.get('playback_confirmed')
                         and (event == 'finished' or bool(event_token and tracked_token)))):
                    # The old stream can stop/finish after Next or same-song seek was staged.
                    # Ignore before advancing the webhook watermark or clearing processing.
                    return jsonify({'ok': True, 'ignored': 'superseded playback transition'})
        if event_at is not None:
            with runtime._np_lock:
                intent_at = float(runtime._now_playing.get('alexa_intent_at') or 0)
                # Some Alexa request timestamps have only whole-second precision.
                # Accept events created in the intent's second instead of rejecting
                # a genuine immediate start/pause due to lost fractional precision.
                if '.' not in str(body.get('event_timestamp', '')):
                    intent_at = int(intent_at)
                watermark = max(intent_at, float(runtime._now_playing.get('alexa_event_at') or 0))
                if '.' not in str(body.get('event_timestamp', '')):
                    watermark = int(watermark)
                if event_at < watermark:
                    return jsonify({'ok': True, 'ignored': 'stale Alexa event'})
                runtime._now_playing['alexa_event_at'] = event_at
        if event == 'started':
            # An actual Alexa/voice start changes output, even if the app is closed.
            runtime._claim_alexa_output(body.get('serial'), wait=False)
        elif runtime._playback_output.snapshot()['playback_output'] == 'phone':
            # A delayed Echo stop/queue snapshot must not overwrite phone playback.
            return jsonify({'ok': True, 'ignored': 'phone owns playback'})
        if 'volume' in body:
            runtime._record_volume_state(body.get('serial'), body.get('volume'), notify=True)
        sys.stderr.write(f"[np] webhook: event={event!r} video_id={body.get('video_id', '')!r}\n")
        sys.stderr.flush()
        if event == 'failed':
            failed_id = body.get('video_id', '')
            failure = runtime._alexa_auth_error(body.get('error_message'), body.get('error_type'))
            if failure and runtime._valid_video_id(failed_id):
                stopped = runtime._stop_alexa_auth_failure('', failure['code'], expected_video=failed_id)
                return jsonify({'ok': True, 'authentication_failed': stopped})
            with runtime._np_lock:
                if not runtime._valid_video_id(failed_id) or failed_id != runtime._now_playing.get('video_id'):
                    return jsonify({'ok': True, 'ignored': 'stale or unidentified playback failure'})
                stream_failure = runtime._now_playing.get('_alexa_stream_failure') or {}
                output = runtime._playback_output.snapshot()
                unavailable = (stream_failure.get('code') == 'track_unavailable'
                    and stream_failure.get('video_id') == failed_id
                    and stream_failure.get('intent_at') == runtime._now_playing.get('alexa_intent_at')
                    and stream_failure.get('output_token') == output['output_token'])
                runtime._reset_progress(runtime._computed_position_ms())
                runtime._now_playing.update(playing=False, playback_processing=False,
                    playback_confirmed=False,
                    playback_error={'type': 'unavailable' if unavailable else str(body.get('error_type') or 'device_playback_error')[:100],
                        'message': 'This song is unavailable.' if unavailable else str(body.get('error_message') or 'Echo could not play the audio stream.')[:300]},
                    updated_at=time.time())
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                runtime._now_playing['failed_playback_revision'] = runtime._now_playing['playback_revision']
                failed_revision = runtime._now_playing['playback_revision']
            runtime.logger.warning('Echo playback failed: video=%s type=%s', failed_id, body.get('error_type'))
            runtime._notify_sse()
            serial = body.get('serial') or runtime._playback_output.snapshot().get('output_serial')
            if serial:
                def recover_failure():
                    if (runtime._still_relevant_video(failed_id)
                            and runtime._now_playing.get('playback_revision') == failed_revision
                            and runtime._playback_output.snapshot()['playback_output'] == 'alexa'
                            and (unavailable or runtime._is_dead_or_flaky_video(failed_id))):
                        # Service, auth and device failures must not consume the queue.
                        runtime._auto_advance_after_failure(serial, failed_id, 'unavailable' if unavailable else str(body.get('error_type') or 'server_issue'))
                timer = runtime._delayed(1.0, recover_failure)
            return jsonify({'ok': True})
        if event == 'stopped':
            # Newer skills report which track stopped. When a voice play
            # interrupts the current track, Alexa emits PlaybackStopped for the
            # *interrupted* track -- possibly after PlaybackStarted for the new
            # one has already moved now-playing on. Freezing the anchor then would
            # corrupt the new track's position (and flip it to paused), so a stop
            # for any other video_id is ignored. Stops without an id (older
            # skills, failure paths) keep the legacy behavior and always freeze.
            stopped_for_video_id = body.get('video_id', '') or ''
            if stopped_for_video_id and not runtime._valid_video_id(stopped_for_video_id):
                stopped_for_video_id = ''
            with runtime._np_lock:
                current_video_id = runtime._now_playing.get('video_id', '')
            if (stopped_for_video_id and runtime._valid_video_id(current_video_id)
                    and stopped_for_video_id != current_video_id):
                sys.stderr.write(
                    f"[np] webhook: ignoring stale stopped for {stopped_for_video_id!r} "
                    f"(current={current_video_id!r})\n")
                sys.stderr.flush()
                return jsonify({'ok': True})
            # position_ms is a stored anchor, not a live value -- while playing,
            # the real position is only ever computed on the fly (_computed_position_ms)
            # from that anchor + elapsed wall-clock time; it's never written back.
            # Freezing playing=False without capturing that computed position first
            # leaves the stored anchor stuck at wherever it was last *explicitly*
            # set (track start or last seek), so a voice "stop" a minute into a
            # song snapped the bar back to 0:00/track-start instead of freezing at
            # the actual paused position. Mirrors the app-button pause path below.
            with runtime._np_lock:
                if pause_fence is not None:
                    output = runtime._playback_output.snapshot()
                    if (runtime._now_playing.get('_alexa_pause_pending') != pause_fence
                            or runtime._now_playing.get('alexa_intent_at') != pause_fence['intent_at']
                            or runtime._now_playing.get('video_id') != pause_fence['video_id']
                            or output['playback_output'] != 'alexa'
                            or output['output_token'] != pause_fence['output_token']):
                        return jsonify({'ok': True, 'ignored': 'superseded pause'})
                    runtime._now_playing['alexa_token'] = event_token
                runtime._now_playing.pop('_alexa_finished_token', None)
                runtime._now_playing.pop('_alexa_pause_pending', None)
                elapsed_ms = runtime._computed_position_ms()
                measured = runtime._alexa_sample_position(body.get('offset_in_ms'), event_at, time.time(), advancing=False)
                if measured is not None and event_token and event_token == runtime._now_playing.get('alexa_token'):
                    elapsed_ms = measured
                stopped_video_id = runtime._now_playing.get('video_id', '')
                stopped_duration_ms = int(runtime._now_playing.get('duration_ms') or 0)
                was_confirmed = bool(runtime._now_playing.get('playback_confirmed'))
                runtime._reset_progress(elapsed_ms)
                runtime._now_playing['playing'] = False
                runtime._now_playing['_alexa_stop_ack'] = {
                    'received_at': time.monotonic(), 'serial': str(body.get('serial') or runtime._playback_output.snapshot()['output_serial'] or ''),
                    'video_id': stopped_video_id, 'token': event_token}
                # PlaybackStopped is the authoritative completion of a pause/stop
                # transition. Clear the shared processing marker so every browser
                # settles, including clients that did not send the command.
                runtime._now_playing['playback_processing'] = False
                runtime._now_playing['updated_at'] = time.time()
            runtime._notify_sse()
            # A failed current track stays selected and stopped. Never replace it
            # with another upload or silently advance to another queue item.
            cur = runtime._get_now_playing()
            cur_vid = cur.get('video_id', '')
            if cur_vid and not cur.get('playback_confirmed') and runtime._is_dead_video(cur_vid):
                runtime._update_now_playing(
                    playing=False,
                    playback_error={'type': 'unavailable',
                                    'message': "This song isn't available. Playback stopped."})
        elif event == 'started':
            runtime._playback_failover_budget.reset()
            video_id = body.get('video_id', '')
            if video_id and not runtime._valid_video_id(video_id):
                # Malformed id from a bad/forged webhook call: ignore the id but
                # still process the event so a stray play state isn't left stuck.
                video_id = ''
            if event_token:
                with runtime._np_lock:
                    runtime._now_playing['alexa_token'] = event_token
                    runtime._now_playing.pop('_alexa_finished_token', None)
            # Offset the track started at (non-zero after a seek, or when the skill
            # resumes partway through). Anchors the web remote's progress bar.
            try:
                offset_in_ms = int(body.get('offset_in_ms') or 0)
            except (TypeError, ValueError):
                offset_in_ms = 0
            projected_start = runtime._alexa_sample_position(body.get('offset_in_ms'), event_at, time.time())
            start_position = offset_in_ms if projected_start is None else projected_start
            parts = event_token.split('|')
            if len(parts) >= 3 and re.fullmatch(r'i[0-9a-f]{1,20}', parts[2]):
                runtime.logger.info('[echo-control-started] revision=%s offset_ms=%d', parts[2], offset_in_ms)
            # Keep the playing file's mtime fresh so a pause later in a long
            # session still resumes from a warm cache (see _pinned_cache_video_ids).
            # Voice next/previous advances the queue persisted by the Alexa skill.
            # Do not generate a second radio queue in Flask: separate radio calls
            # can yield different results, which used to replace the visible queue
            # after every voice skip.  Accept a bounded, validated queue snapshot
            # from the signed skill webhook before resolving the current item.
            skill_queue = body.get('queue')
            skill_queue_index = body.get('queue_index')
            skill_queue_received = False
            if video_id and isinstance(skill_queue, list):
                normalized_queue = []
                for item in skill_queue[:250]:
                    if not isinstance(item, dict):
                        continue
                    item_video_id = item.get('video_id')
                    if not runtime._valid_video_id(item_video_id):
                        continue
                    try:
                        duration_ms = max(0, int(item.get('duration_ms') or 0))
                    except (TypeError, ValueError):
                        duration_ms = 0
                    skill_item = dict(item)
                    skill_item['artist'] = str(item.get('artist') or '')
                    normalized_artist, normalized_artists = runtime._track_artist_fields(skill_item)
                    normalized_queue.append({
                        'title': str(item.get('title') or ''),
                        'artist': normalized_artist,
                        'artists': normalized_artists,
                        'thumbnail': runtime._thumbnail_url(item.get('thumbnail')),
                        'video_id': item_video_id,
                        'duration_ms': duration_ms,
                    })
                try:
                    candidate = int(skill_queue_index)
                except (TypeError, ValueError):
                    candidate = -1
                # Prefer the reported logical index when it points at the token;
                # searching by id alone selects the wrong row for repeated songs.
                if (0 <= candidate < len(normalized_queue)
                        and normalized_queue[candidate].get('video_id') == video_id):
                    incoming_index = candidate
                else:
                    incoming_index = next((i for i, item in enumerate(normalized_queue)
                                           if item.get('video_id') == video_id), -1)
                if incoming_index >= 0:
                    skill_queue_received = True
                    cur_np = runtime._get_now_playing()
                    cur_queue = cur_np.get('queue') or []
                    incoming_ids = [item.get('video_id') for item in normalized_queue]
                    current_ids = [item.get('video_id') for item in cur_queue]

                    # A long playlist is kept as a sliding window in DynamoDB. If
                    # Alexa reports a contiguous slice of the server's full queue,
                    # retain the full queue and translate the window-relative
                    # index. A different order (voice shuffle/new radio) remains
                    # authoritative and replaces the obsolete visible queue.
                    slice_offset = -1
                    if len(incoming_ids) <= len(current_ids):
                        last_start = len(current_ids) - len(incoming_ids)
                        for start in range(last_start + 1):
                            if current_ids[start:start + len(incoming_ids)] == incoming_ids:
                                slice_offset = start
                                break

                    # Web-remote queue changes (drag reorder, add next, remove,
                    # shuffle, play) can leave the skill's persisted window stale:
                    # the skill only learns of them when it next resolves its next
                    # stream through /next_track/, and it reports its (possibly
                    # old) window on every 'started' webhook. Without a guard that
                    # stale window overwrote the user's reordered queue here, so
                    # playback (and the on-screen queue) fell back to the older
                    # order -- the reported "dragged a song below the playing one,
                    # but the next track played from the old queue" symptom.
                    #   * When the live queue already holds the current track and
                    #     a web mutation happened since the last time the skill's
                    #     window agreed with it, the server's order wins: keep the
                    #     live queue and translate the skill's index by video id.
                    #     The marker stays set until the skill's window actually
                    #     matches the live order again.
                    #   * Otherwise the skill's snapshot is authoritative (voice
                    #     shuffle / new radio), or it is a contiguous window slice
                    #     of the live queue and nothing needs replacing.
                    queue_web_dirty = bool(cur_np.get('queue_web_dirty'))
                    live_holds_current = (bool(cur_queue) and any(
                        q.get('video_id') == video_id for q in cur_queue))
                    if queue_web_dirty and live_holds_current and slice_offset < 0:
                        translated = next(
                            (i for i in range(len(cur_queue) - 1, -1, -1)
                             if cur_queue[i].get('video_id') == video_id), -1)
                        if translated >= 0:
                            synced_queue = cur_queue
                            queue_index = translated
                        else:
                            synced_queue = normalized_queue
                            queue_index = incoming_index
                    elif slice_offset >= 0:
                        synced_queue = cur_queue
                        queue_index = slice_offset + incoming_index
                    else:
                        synced_queue = normalized_queue
                        queue_index = incoming_index

                    sync_fields = {'queue_index': queue_index}
                    # Queue versions are identity-based. Reinstalling an equal
                    # list made every voice skip look like a queue replacement to
                    # SSE clients even though only the active index had changed.
                    if synced_queue != cur_queue:
                        sync_fields['queue'] = synced_queue
                    # The skill's window now genuinely agrees with the live order
                    # (exact match or a contiguous slice): the web reorder has been
                    # absorbed, so future snapshots are trusted again. When we had
                    # to keep the reordered live queue (skill still stale), leave
                    # the marker set so the next stale report cannot sneak the old
                    # order back in either.
                    if (synced_queue == cur_queue
                            and (incoming_ids == current_ids or slice_offset >= 0)):
                        sync_fields['queue_web_dirty'] = False
                    runtime._update_now_playing(**sync_fields)
            same_track = video_id and video_id == runtime._get_now_playing().get('video_id')
            if video_id and not same_track:
                # New track: pull instant metadata from the queue if we have it.
                # prev_video_id is the just-finished track; after a web reorder the
                # expected next is the slot right after it in the live queue.
                current_state = runtime._get_now_playing()
                prev_video_id = current_state.get('video_id') or ''
                queue = current_state.get('queue', [])
                preferred_index = current_state.get('queue_index', -1)
                if (0 <= preferred_index < len(queue)
                        and queue[preferred_index].get('video_id') == video_id):
                    i = preferred_index
                else:
                    i = next((index for index, item in enumerate(queue)
                              if item.get('video_id') == video_id), -1)
                matched = queue[i] if i >= 0 else None
                if matched:
                    matched_artist, matched_artists = runtime._track_artist_fields(matched)
                    runtime._update_now_playing(playing=True, video_id=video_id, title=matched['title'],
                                        artist=matched_artist, artists=matched_artists,
                                        thumbnail=matched['thumbnail'],
                                        duration_ms=matched.get('duration_ms', 0),
                                        playback_confirmed=True,
                                        queue_index=i, position_ms=start_position)
                    if offset_in_ms < 5000:
                        runtime._record_listen(video_id, matched.get('title', ''),
                                       matched.get('artist', ''),
                                       runtime._thumbnail_url(matched.get('thumbnail')))
                    # Queue items added without a duration (e.g. synced playlist
                    # tracks that never had one, or "play next"/"add to queue" from
                    # a source that only carried title/artist) would otherwise show
                    # --:-- forever once they become current -- look the real
                    # duration up in the background, same fallback as the
                    # not-in-queue branch below.
                    if not int(matched.get('duration_ms') or 0):
                        runtime._bg_thread(runtime._lookup_and_update_np, args=(video_id,))
                else:
                    # queue_index=-1: this track isn't in the visible queue, so the
                    # old highlight is wrong until _refresh_radio_queue rebuilds it.
                    # The previous track's title/artist/thumbnail are stale for this
                    # video_id — look the real metadata up, otherwise the now-playing
                    # card stays wedged on the old song for every later auto-advance
                    # whose track is missing from the visible queue.
                    runtime._update_now_playing(playing=True, video_id=video_id,
                                        title='', artist='', artists=[], thumbnail='', duration_ms=0,
                                        position_ms=start_position,
                                        playback_confirmed=True, queue_index=-1)
                    # Record with blank metadata now; _lookup_and_update_np
                    # backfills the real title/artist/thumbnail once it lands.
                    if offset_in_ms < 5000:
                        runtime._record_listen(video_id, '', '', '')
                    runtime._bg_thread(runtime._lookup_and_update_np, args=(video_id,))
                if projected_start is not None:
                    with runtime._np_lock:
                        if runtime._now_playing.get('video_id') == video_id:
                            runtime._correct_alexa_clock_locked(runtime._playback_output.snapshot(), event_token, body.get('serial'),
                                body.get('offset_in_ms'), event_at, force=True)
                # ---- Auto-skip a stale next track ----
                # The skill's ENQUEUE directive is already sitting in the Echo's
                # AudioPlayer queue when a web reorder lands in the final ~30-40s
                # of the previous track; it can't be recalled. video_id (the stale
                # track) just started -- but the user dragged a different song to
                # be next. Skip it immediately by dispatching the true next in the
                # live queue, mirroring the transport Next button path (same
                # debounce, in-flight guard, and confirmation watchdog), so the
                # dragged song plays right after the finished one instead of this
                # uninvited track.
                if prev_video_id:
                    live_queue = runtime._get_now_playing().get('queue') or []
                    web_dirty = bool(runtime._get_now_playing().get('queue_web_dirty'))
                    if web_dirty and live_queue:
                        # Resolve the just-finished track by identity: the sync
                        # above may have translated queue_index to the new track,
                        # so the previous track's position must come from its id.
                        prev_idx = next(
                            (j for j in range(len(live_queue) - 1, -1, -1)
                             if live_queue[j].get('video_id') == prev_video_id), -1)
                        if prev_idx >= 0 and prev_idx + 1 < len(live_queue):
                            expected_next = live_queue[prev_idx + 1]
                            if expected_next and expected_next.get('video_id') != video_id:
                                skip_serial = runtime._effective_serial(body.get('serial'))
                                skip_vid = expected_next.get('video_id')
                                if skip_serial and runtime._valid_video_id(skip_vid):
                                    runtime.logger.info(
                                        "[np] skipping stale enqueued %s -> %s "
                                        "(web queue changed near song end)",
                                        video_id, skip_vid)
                                    runtime._update_now_playing(
                                        playing=False,
                                        title=expected_next.get('title', ''),
                                        artist=expected_next.get('artist', ''),
                                        artists=expected_next.get('artists', []),
                                        thumbnail=expected_next.get('thumbnail', ''),
                                        video_id=skip_vid,
                                        duration_ms=expected_next.get('duration_ms', 0),
                                        position_ms=0,
                                        playback_confirmed=False,
                                        queue=live_queue,
                                        queue_index=prev_idx + 1)
                                    runtime._ensure_audio_ready_for_play(skip_vid, wait=False)
                                    runtime._schedule_play_dispatch(skip_serial, skip_vid)
                                    if not runtime._jam_guest():
                                        runtime._record_listen(skip_vid,
                                                       expected_next.get('title', ''),
                                                       expected_next.get('artist', ''),
                                                       runtime._thumbnail_url(expected_next.get('thumbnail')))
                                    if not int(expected_next.get('duration_ms') or 0):
                                        runtime._bg_thread(runtime._lookup_and_update_np, args=(skip_vid,))
                live_queue = runtime._get_now_playing().get('queue') or []
                has_playable_queue = (len(live_queue) > 1
                                      and any(item.get('video_id') == video_id
                                              for item in live_queue))
                # A valid Lambda snapshot, even a one-song seed, means the skill is
                # about to call /get_radio. That endpoint installs the exact queue
                # it returns to Alexa. Starting _refresh_radio_queue concurrently
                # here creates two independent radio requests; whichever finishes
                # first wins, so Alexa and the website can immediately diverge.
                if not has_playable_queue and not skill_queue_received:
                    runtime._bg_thread(runtime._refresh_radio_queue, args=(video_id,))
            else:
                # Same track re-starting (a seek) -- OR a redundant confirmation
                # for a track _confirm_stream_delivery already confirmed (that
                # fallback fires as soon as the audio file is handed to the Echo,
                # before it's actually decoding; this webhook then arrives a beat
                # later reporting the same track at essentially the same offset).
                # Re-anchoring unconditionally on the redundant case snapped the
                # stored position back to ~0 after the client had already ticked
                # forward a second or two against the first anchor, producing a
                # visible progress-bar dip right after a fresh play. Only re-anchor
                # when this genuinely moves the position (a real seek/replay) —
                # skip it when already confirmed+playing at essentially this offset.
                metadata_changed = False
                with runtime._np_lock:
                    # /proxy/ may learn the new video_id before this webhook while
                    # the visible queue is still stale.  Once the signed skill
                    # snapshot above installs the authoritative queue, reconcile
                    # its metadata even though this is now technically the same
                    # video_id.  This keeps the hero and compact player aligned
                    # with the active queue row for voice next/previous.
                    live_queue = runtime._now_playing.get('queue') or []
                    live_index = runtime._now_playing.get('queue_index', -1)
                    matched = (live_queue[live_index]
                               if 0 <= live_index < len(live_queue)
                               and live_queue[live_index].get('video_id') == video_id
                               else next((item for item in live_queue
                                          if item.get('video_id') == video_id), None))
                    if matched:
                        metadata_fields = {
                            'title': matched.get('title', ''),
                            'artist': matched.get('artist', ''),
                            'thumbnail': matched.get('thumbnail', ''),
                        }
                        # A zero duration means "not known yet", not that a value
                        # resolved earlier by _lookup_and_update_np should be lost.
                        try:
                            matched_duration = int(matched.get('duration_ms') or 0)
                        except (TypeError, ValueError):
                            matched_duration = 0
                        if matched_duration > 0:
                            metadata_fields['duration_ms'] = matched_duration
                        metadata_changed = any(
                            runtime._now_playing.get(key) != value
                            for key, value in metadata_fields.items())
                        if metadata_changed:
                            runtime._now_playing.update(metadata_fields)
                            runtime._now_playing['updated_at'] = time.time()
                    already_tracking = (runtime._now_playing.get('playing')
                                         and runtime._now_playing.get('playback_confirmed')
                                         and (runtime._now_playing.get('video_id') == video_id or not video_id))
                    position_matches = abs(runtime._computed_position_ms() - offset_in_ms) < 3000
                    if already_tracking and projected_start is not None and event_token:
                        redundant_confirmation = not runtime._correct_alexa_clock_locked(
                            runtime._playback_output.snapshot(), event_token, body.get('serial'),
                            body.get('offset_in_ms'), event_at, force=True)
                    elif already_tracking and position_matches:
                        redundant_confirmation = True
                    else:
                        redundant_confirmation = False
                        runtime._reset_progress(start_position)
                        runtime._now_playing['playing'] = True
                        runtime._now_playing['playback_confirmed'] = True
                        runtime._now_playing['playback_processing'] = False
                        runtime._now_playing['updated_at'] = time.time()
                        if projected_start is not None:
                            runtime._correct_alexa_clock_locked(runtime._playback_output.snapshot(), event_token, body.get('serial'),
                                body.get('offset_in_ms'), event_at, force=True)
                if metadata_changed or not redundant_confirmation:
                    runtime._notify_sse()
                if video_id:
                    # A same-track restart from the top is a replay: bump it in
                    # history. A low offset alone doesn't prove that though — a
                    # seek (or a resume-from-pause) to near the start of the same
                    # track reports the same shape (same video_id, low offset)
                    # and must not count as a fresh listen, so also require that
                    # neither repositioned this very playback.
                    repositioned_recently = (time.time() - runtime._playback_revision_state.last_reposition_at) < runtime._REPOSITION_SUPPRESS_WINDOW
                    if offset_in_ms < 5000 and not repositioned_recently:
                        np = runtime._get_now_playing()
                        runtime._record_listen(video_id, np.get('title', ''), np.get('artist', ''),
                                       runtime._thumbnail_url(np.get('thumbnail')))
                    live_queue = runtime._get_now_playing().get('queue') or []
                    has_playable_queue = (len(live_queue) > 1
                                          and any(item.get('video_id') == video_id
                                                  for item in live_queue))
                    if not has_playable_queue and not skill_queue_received:
                        runtime._bg_thread(runtime._refresh_radio_queue, args=(video_id,))
            # Pre-download the next few songs in the queue now that playback has
            # started. This gives the full song duration (~3-5 min) to download,
            # instead of racing against PlaybackNearlyFinished's ~30s window.
            queue = runtime._now_playing.get('queue', [])
            idx = runtime._now_playing.get('queue_index', 0)
            if len(queue) > 1:
                runtime._bg_thread(runtime._prewarm_queue_audio, args=(queue, idx))
        elif event == 'finished':
            with runtime._np_lock:
                # Started, pause or a manual selection may have committed while
                # we handled volume and timestamp metadata outside the lock.
                if (not runtime._now_playing.get('playing') or runtime._now_playing.get('video_id') != prev_video_id
                        or (runtime._now_playing.get('alexa_token') or '') != tracked_token
                        or runtime._now_playing.get('alexa_intent_at') != finish_intent
                        or runtime._playback_output.snapshot()['output_token'] != finish_output):
                    return jsonify({'ok': True, 'ignored': 'superseded finish'})
                runtime._now_playing['_alexa_finished_token'] = event_token
                runtime._now_playing['_alexa_finished_at'] = time.time()
                runtime._now_playing.update(playing=False, updated_at=time.time(), _last_playback_activity_at=time.time())
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision',0))+1
            runtime._notify_sse()
            # The Echo starts the pre-buffered next track right away; if the
            # matching 'started' webhook gets lost, promote it ourselves after a
            # grace period so the card doesn't stay wedged on the finished song.
            runtime._bg_thread(runtime._promote_after_finish, args=(prev_video_id,event_token,finish_intent,finish_output))
        return jsonify({'ok': True})



    # ---- Personalized discovery ----

    return _reconcile_buffered_alexa_start
