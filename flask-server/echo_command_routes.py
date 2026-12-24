"""Echo transport commands and seeks."""

from flask import jsonify
from flask import request
import copy
import time


def register_echo_command_routes(app, runtime):
    @app.route("/alexa/command/", methods=["POST"])
    def alexa_command():
        body = request.get_json(silent=True) or {}
        serial, action = runtime._effective_serial(body.get("serial")), body.get("action")
        if not serial or not action:
            return runtime.error_response('missing "serial" or "action"', 400)
        if action in ('play','pause','next','previous'):
            with runtime._np_lock:runtime._now_playing.pop('_jam_driver_room',None)
        if action == 'volume':
            return runtime._command_alexa_volume(serial, body.get('value'))
        if action in ('play', 'next', 'previous'):
            runtime._playback_failover_budget.reset()
            runtime._claim_alexa_output(serial, expected_owner=body.get('output_owner'),
                                expected_token=body.get('output_token'),
                                source_paused=body.get('phone_paused') is True)
            with runtime._np_lock:
                runtime._now_playing['_alexa_auth_blocked'] = False
        if action == 'pause' and runtime._playback_output.snapshot()['playback_output'] == 'phone':
            # Stop a stale Echo transport without rewriting the active phone's mirrored state.
            error = runtime.alexa_remote.remote.command(serial, action, body.get('value'))
            if error:
                return runtime.error_response(error, 502)
            return jsonify({'ok': True, 'ignored': 'phone owns playback'})
        # Diagnosing duplicate-dispatch races (e.g. play_queue + command for the
        # same track 3s apart interrupting the first stream, surfacing as an
        # early PlaybackStopped + MEDIA_ERROR_UNKNOWN): log the intent.
        runtime.logger.info("alexa_command: serial=%s action=%s value=%r video=%r",
                    serial, action, body.get("value"),
                    body.get("video_id") or body.get("videoId") or '')
        if action in ('next', 'previous'):
            target, target_error = runtime._queue_neighbor(action)
            if target_error:
                return runtime.error_response(target_error, 409)
            target_idx, item = target
            video_id = item.get('video_id', '')
            if not runtime._valid_video_id(video_id):
                return runtime.error_response('That recommendation is missing a video id.', 409)
            thumb = item.get('thumbnail', '')
            if isinstance(thumb, dict):
                thumb = thumb.get('url', '')
            # Stage the optimistic now-playing first: the response the website
            # sees is built from this snapshot, and bumping the playback
            # generation here makes any in-flight prewarm / /proxy/ stream from
            # the still-playing track drop instead of racing this song's audio
            # fetch for yt-dlp slots at song-end -- the race the song-end
            # MEDIA_ERROR_UNKNOWN crash rides on.
            runtime._update_now_playing(playing=False,
                                title=item.get('title', ''),
                                artist=item.get('artist', ''),
                                thumbnail=thumb,
                                video_id=video_id,
                                duration_ms=item.get('duration_ms', 0),
                                position_ms=0,
                                playback_confirmed=False,
                                queue_index=target_idx)
            # Bind the prewarm to the post-update generation (mirrors
            # alexa_play_queue): the generation check inside URL preparation
            # then observes a *follow-up* click's bump and drops this prewarm
            # instead of holding yt-dlp slots for a track the user already
            # moved past.
            generation = runtime._current_playback_generation()
            runtime._ensure_audio_ready_for_play(video_id, wait=False, generation=generation)
            # Route the trigger through the same scheduler the queue-row click
            # path uses. Going direct (`_dispatch_play_with_retry`) bypasses the
            # in-flight check, the debounce, and the single-confirmation
            # watchdog -- a duplicate request during the song-end transition
            # would otherwise stack a second REPLACE_ALL on top of the first,
            # the second one landing while the device is still swapping between
            # the auto-enqueued next track and the dispatched one -- and that
            # overlap is what surfaces as AudioPlayer.PlaybackFailed /
            # 'Device playback error' / MEDIA_ERROR_UNKNOWN.
            runtime._schedule_play_dispatch(serial, video_id)
            # Record right away so "Recently Played" updates immediately, instead
            # of waiting for the Lambda webhook (which may lag or not fire for
            # some playback flows) -- mirrors alexa_play_queue below.
            if not runtime._jam_guest():
                runtime._record_listen(video_id, item.get('title', ''), item.get('artist', ''), thumb)
            # Queued items added without a duration (e.g. synced playlist tracks
            # that never had one) would otherwise show --:-- forever once they
            # become current -- mirrors the same fallback in alexa_play_track.
            if not int(item.get('duration_ms') or 0):
                runtime._bg_thread(runtime._lookup_and_update_np, args=(video_id,))
            return jsonify({'ok': True, 'now_playing': item, 'queue_index': target_idx})
        with runtime._np_lock:
            command_fence = (runtime._now_playing.get('video_id'), runtime._now_playing.get('alexa_intent_at'),
                             runtime._playback_output.snapshot()['output_token'])
        resume_position_ms = None
        previous_now_playing = None
        if action in ('play', 'pause'):
            with runtime._np_lock:
                previous_now_playing = copy.deepcopy(dict(runtime._now_playing))
        if action == 'play':
            # Stage the pending state before sending the command. Alexa can deliver
            # PlaybackStarted while remote.command() is still waiting for Amazon's
            # response; staging afterward used to overwrite that real confirmation
            # with a pending state and made the website wait forever.
            # The staging is deliberately distinguishable from a pause staging:
            # play stages playing=True/confirmed=False/processing=True while pause
            # stages playing=False (see below), so the web client's waiter for one
            # direction can never resolve on the other's staging snapshot.
            with runtime._np_lock:
                resume_position_ms = runtime._computed_position_ms()
                runtime._reset_progress(resume_position_ms)
                runtime._now_playing['playing'] = True
                runtime._now_playing['playback_confirmed'] = False
                runtime._now_playing['playback_processing'] = True
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                runtime._now_playing['updated_at'] = time.time()
                runtime._now_playing['alexa_intent_at'] = time.time()
                staged_video_id = runtime._now_playing.get('video_id', '')
                staged_revision = int(runtime._now_playing.get('playback_revision', 0))
                command_fence = (staged_video_id, runtime._now_playing.get('alexa_intent_at'),
                                 runtime._playback_output.snapshot()['output_token'])
                if (not previous_now_playing.get('playing')
                        and previous_now_playing.get('playback_confirmed')
                        and not previous_now_playing.get('playback_processing')):
                    runtime._now_playing['_alexa_resume_from_paused'] = {
                        'intent_at': command_fence[1], 'video_id': staged_video_id,
                        'output_token': command_fence[2]}
                else:
                    runtime._now_playing.pop('_alexa_resume_from_paused', None)
            runtime._notify_sse()
            # Prepare the URL while Alexa handles resume; paused current bytes remain.
            if runtime._valid_video_id(staged_video_id):
                runtime._ensure_audio_ready_for_play(staged_video_id, wait=False)
            # Arm the exact track+offset alongside the generic transport resume.
            # The skill's persisted AudioPlayer session can disagree with the live
            # server state (a voice play that landed after the web client's last
            # sync, a lost persistence save, or a second Amazon account driving
            # voice vs web): a bare "resume" would then restart the *stale*
            # persisted track -- e.g. the song playing before the voice request
            # instead of the requested one. The updated skill prefers this arm when
            # it differs from its persisted track and otherwise resumes normally,
            # so older skills (which ignore arms on resume) are unaffected. The
            # arm is single-slot latest-wins with a short TTL, mirroring seeks.
            if runtime._valid_video_id(staged_video_id):
                runtime._arm_play(serial, staged_video_id, resume_position_ms or 0,
                          kind='resume')
            # Use the same Alexa transport path as a voice "resume". The previous
            # web-only implementation replayed the exact video through the
            # app-selection intent, which is a fresh fetch/play directive and races
            # the pause directive when Resume is clicked quickly. ResumeIntent lets
            # the skill restore its persisted AudioPlayer session instead.
            error = runtime.alexa_remote.remote.command(serial, action, body.get("value"))
            if not error and runtime._valid_video_id(staged_video_id):
                # The injected voice command is occasionally accepted by Amazon
                # but never acted on (the skill is never invoked, so /proxy/ is
                # never hit and playback silently never starts). Watch for the
                # confirmation in the background and retry once, surfacing a
                # timeout error instead of leaving every browser stuck -- or
                # falsely claiming playback the user must fix with another
                # pause/play. Bound to the staged revision so a newer user intent
                # (pause/seek/track change) is never disturbed.
                runtime._bg_thread(runtime._watch_resume_confirmation, args=(serial, staged_video_id, staged_revision, command_fence[1:]))
        elif action == 'pause':
            # Freeze the progress anchor before dispatch for the same reason: the
            # skill's PlaybackStopped event may arrive before the HTTP call returns.
            with runtime._np_lock:
                runtime._now_playing['alexa_intent_at'] = time.time()
                runtime._now_playing.pop('_alexa_finished_token', None)
                runtime._reset_progress(runtime._computed_position_ms())
                runtime._now_playing['playing'] = False
                runtime._now_playing['playback_processing'] = True
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                runtime._now_playing['updated_at'] = time.time()
                paused_video_id = runtime._now_playing.get('video_id', '')
                command_fence = (paused_video_id, runtime._now_playing.get('alexa_intent_at'),
                                 runtime._playback_output.snapshot()['output_token'])
                runtime._now_playing['_alexa_pause_pending'] = {
                    'video_id': command_fence[0], 'intent_at': command_fence[1],
                    'output_token': command_fence[2]}

            runtime._notify_sse()
            # Refresh the cache mtime at pause time so TTL counts from the pause,
            # not the original download; the file is also pinned while selected.
            if body.get('native_handoff') is True:
                # Compatibility with 2.5.5: its handoff hint now requests a
                # confirmed skill pause, never the unreliable native transport.
                error = runtime._pause_echo_for_handoff(serial)
            else:
                error = runtime.alexa_remote.remote.command(serial, action, body.get("value"))
        else:
            error = runtime.alexa_remote.remote.command(serial, action, body.get("value"))
        if error:
            failure = runtime._alexa_auth_error(error)
            if failure:
                runtime._stop_alexa_auth_failure(error, expected_video=command_fence[0],
                    expected_intent=command_fence[1], expected_output=command_fence[2])
                return runtime.error_response(failure['message'], 403, code=failure['code'])
            if previous_now_playing is not None:
                # A rejected command must not leave every browser stuck in an
                # unconfirmed pending state. Restore the pre-command snapshot only
                # when no webhook has advanced the staged state in the meantime.
                with runtime._np_lock:
                    staged_revision = int(previous_now_playing.get('playback_revision', 0)) + 1
                    if (runtime._now_playing.get('playback_revision') == staged_revision
                            and (action != 'pause' or runtime._now_playing.get('_alexa_pause_pending'))):
                        runtime.restore_snapshot(runtime._now_playing, previous_now_playing)
                        should_notify_restore = True
                    else:
                        should_notify_restore = False
                if should_notify_restore:
                    runtime._notify_sse()
                if action == 'play':
                    # The resume arm rides with the dispatched command. A command
                    # that never went out must not leave it behind for a later
                    # resume (or an in-flight app-selection trigger) to honor.
                    # Only drop our own arm: a newer intent may have re-armed since.
                    with runtime._ARMED_PLAYS_LOCK:
                        arm = runtime._ARMED_PLAYS.get(serial)
                        if (arm and arm.get('kind') == 'resume'
                                and arm.get('video_id') == staged_video_id):
                            del runtime._ARMED_PLAYS[serial]
                return runtime.error_response(error or 'Device is offline or unreachable.', 502)
            return runtime._device_dispatch_failed(error)
        if action == 'volume':
            runtime._set_volume_state(serial, body.get("value"))
            runtime._notify_sse()
        # Play/pause state was staged before dispatch. The PlaybackStarted or
        # PlaybackStopped webhook is authoritative if it arrived during the
        # command; do not overwrite it after remote.command returns.
        return jsonify({'ok': True})

    @app.route("/alexa/seek/", methods=["POST"])
    def alexa_seek():
        """Seek the current track to an absolute position (seconds). Alexa custom
        skills have no seek directive, so we ask the skill (as a spoken command) to
        re-issue playback at the new offset — the same routing the transport buttons
        use. The skill's PlaybackStarted webhook then re-anchors the progress bar to
        the new offset; we also anchor optimistically here so the app updates now."""
        body = request.get_json(silent=True) or {}
        serial = runtime._effective_serial(body.get("serial"))
        if not serial:
            return runtime.error_response('missing "serial"', 400)
        runtime._claim_alexa_output(serial, expected_owner=body.get('output_owner'),
                            expected_token=body.get('output_token'),
                                source_paused=body.get('phone_paused') is True)
        # Coerce inside the try: a JSON *string* like "12" for position_seconds
        # would otherwise be string-repeated by * 1000 (Python), and int() would
        # then parse the 2000-char result as an absurd position instead of 12000.
        try:
            position = body.get("position_ms")
            if position is None:
                position = float(body.get("position_seconds") or 0) * 1000
            position_ms = max(0, int(position))
        except (TypeError, ValueError):
            return runtime.error_response('"position_ms" must be a number', 400)
        cur = runtime._get_now_playing()
        video_id = cur.get('video_id', '')
        if body.get('expected_queue_index') is not None and body['expected_queue_index'] != cur.get('queue_index'):
            return runtime.error_response('queue changed while seeking', 409)
        if body.get('video_id') and body['video_id'] != video_id:
            return runtime.error_response('playback changed while seeking', 409)
        if not runtime._valid_video_id(video_id):
            return runtime.error_response('nothing is playing to seek', 409)
        duration_ms = int(cur.get('duration_ms') or 0)
        if duration_ms > 0:
            position_ms = min(position_ms, max(0, duration_ms - 1000))
        # Paused seek: since seeking works by re-issuing playback at an offset,
        # dispatching here would un-pause the device. Instead just move the frozen
        # anchor — resume ('play' in alexa_command) replays from
        # _computed_position_ms(), which while paused is exactly this anchor, so
        # playback picks up at the dragged position. playback_confirmed
        # distinguishes truly-paused (playing=False, confirmed=True) from a
        # seek/resume still in flight (playing=True, confirmed=False), which must
        # still dispatch.
        if not cur.get('playing') and cur.get('playback_confirmed'):
            with runtime._np_lock:
                # `cur` was read before entering this lock. Re-check the identity
                # and pause state so a delayed seek cannot overwrite a newer track
                # or clear its play transition's processing marker.
                if (runtime._now_playing.get('video_id') != video_id
                        or runtime._now_playing.get('playing')
                        or not runtime._now_playing.get('playback_confirmed')):
                    return runtime.error_response('playback changed while seeking', 409)
                runtime._reset_progress(position_ms)
                # A paused seek is already the authoritative completion of the
                # reposition request: it does not dispatch playback or wait for a
                # PlaybackStarted webhook. Clear the shared marker so every open
                # client settles immediately instead of showing a stale spinner.
                runtime._now_playing['playback_processing'] = False
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                runtime._now_playing['updated_at'] = time.time()
            runtime._notify_sse()
            return jsonify({'ok': True, 'paused': True})
        # Arm the play with the seek offset before triggering. play_video_id sends a
        # short NLU-safe phrase and the skill reads the video id + offset back from
        # /armed_play/ — the offset is carried by the arm, not the phrase, so without
        # arming here the seek would replay from the start (or do nothing).
        runtime._playback_revision_state.last_reposition_at = time.time()
        # Stage before dispatch: PlaybackStarted can arrive before Amazon's HTTP reply.
        with runtime._np_lock:
            if runtime._now_playing.get('video_id') != video_id:
                return runtime.error_response('playback changed while seeking', 409)
            previous = copy.deepcopy(dict(runtime._now_playing))
            runtime._reset_progress(position_ms)
            runtime._now_playing['alexa_intent_at'] = time.time()
            runtime._now_playing.pop('_alexa_finished_token',None)
            runtime._now_playing['playing'] = True
            runtime._now_playing['playback_confirmed'] = False
            runtime._now_playing['playback_processing'] = True
            revision = int(runtime._now_playing.get('playback_revision', 0)) + 1
            runtime._now_playing['playback_revision'] = revision
            runtime._now_playing['updated_at'] = time.time()
            seek_intent = runtime._now_playing['alexa_intent_at']
            seek_output = runtime._playback_output.snapshot()['output_token']
        runtime._notify_sse()
        if body.get('async') is True:
            # Acknowledge the staged cursor immediately. The shared dispatcher drops
            # superseded seeks and re-arms an outstanding trigger with the latest
            # offset instead of queueing several slow Amazon commands. Device/track
            # fences and the confirmation watchdog remain authoritative.
            runtime._schedule_play_dispatch(serial, video_id, offset_ms=position_ms, delay=0.075,
                                    expected_intent=seek_intent, expected_output=seek_output)
            return jsonify({'ok': True, 'pending': True}), 202
        error = runtime._dispatch_play_with_retry(serial, video_id, position_ms)
        if error:
            with runtime._np_lock:
                restore = (runtime._now_playing.get('video_id') == video_id and
                           runtime._now_playing.get('playback_revision') == revision and
                           not runtime._now_playing.get('playback_confirmed'))
                if restore:
                    runtime.restore_snapshot(runtime._now_playing, previous)
            if restore:
                runtime._notify_sse()
            return runtime.error_response(error or 'Device is offline or unreachable.', 502)
        return jsonify({'ok': True})


    # Webhook from Lambda: the skill POSTs state events (started/stopped/finished)
    # directly to the server so we don't need to poll Amazon's API.

    return alexa_command
