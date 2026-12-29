"""Stream confirmation, buffering feedback and resume watchdogs."""

import time


def build_playback_confirmation(runtime):
    def _confirm_stream_delivery(video_id):
        """Fallback playback confirmation when Lambda's PlaybackStarted is late.

        This runs only after the audio file is ready to be sent to the Echo. It is
        later than command dispatch and ignores prefetches for another current song,
        so the progress bar does not start just because a command was clicked.
        """
        if not runtime._valid_video_id(video_id):
            return
        with runtime._np_lock:
            if runtime._now_playing.get('video_id') != video_id:
                return
            if runtime._now_playing.get('playback_confirmed'):
                # Already confirmed — just ensure duration is populated if it was
                # missing when the first confirmation fired.
                if not runtime._now_playing.get('duration_ms'):
                    queue = runtime._now_playing.get('queue', [])
                    matched = next((item for item in queue if item.get('video_id') == video_id), None)
                    if matched and matched.get('duration_ms'):
                        runtime._now_playing['duration_ms'] = int(matched['duration_ms'])
                        runtime._now_playing['updated_at'] = time.time()
            else:
                if not runtime._now_playing.get('duration_ms'):
                    queue = runtime._now_playing.get('queue', [])
                    matched = next((item for item in queue if item.get('video_id') == video_id), None)
                    if matched and matched.get('duration_ms'):
                        runtime._now_playing['duration_ms'] = int(matched['duration_ms'])
                # Re-anchor the clock to now, but keep whatever position was already
                # recorded -- NOT a hardcoded 0. A fresh play already anchors position
                # to 0 before /proxy/ is ever hit (see the next/previous, queue-click,
                # and proxy "not in queue" branches), so this is a no-op for that case.
                # But a *resume* after pause anchors position to the frozen offset in
                # alexa_command's 'play' handler before dispatching -- and because a
                # warm-cache /proxy/ hit lands here well before Lambda's slower
                # PlaybackStarted webhook, forcing position back to 0 here clobbered
                # that resume offset. If the webhook is then late or lost (more likely
                # after a long pause, where the device/session round-trip is slower),
                # the bar was left confirmed and ticking from the wrong anchor while
                # the device may not be playing from where the user actually paused.
                runtime._reset_progress(runtime._now_playing.get('position_ms', 0))
                runtime._now_playing['playing'] = True
                runtime._now_playing['playback_confirmed'] = True
                runtime._now_playing['playback_processing'] = False
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
                runtime._now_playing['updated_at'] = time.time()
        runtime._notify_sse()


    # Amazon's unofficial remote-control API occasionally accepts an injected voice
    # command (returns no error) but the Echo never actually acts on it — the skill
    # is never invoked, so /proxy/ is never hit and playback silently never starts.
    # This watchdog waits for confirmation (either PlaybackStarted's webhook or
    # /proxy/ being hit — see _confirm_stream_delivery) and, if it doesn't arrive in
    # time, resends the command once before giving up and surfacing an error.
    PLAYBACK_CONFIRM_TIMEOUT = 12.0
    # Cached audio does not imply a warm Alexa Lambda. A real cold resume took
    # 6.5 seconds to request audio; the old five-second watchdog resent it while
    # the first request was still starting, producing a second stream/restart.
    # Keep the same confirmation allowance for cached and uncached selections.
    PLAYBACK_CONFIRM_TIMEOUT_CACHED = PLAYBACK_CONFIRM_TIMEOUT
    PLAYBACK_CONFIRM_POLL_INTERVAL = 0.5
    # After this long with no confirmation (and no fatal cause identified yet),
    # tell the UI something is happening instead of leaving it silent until the
    # full timeout elapses. This is informational only: it does not stop
    # playback or count as a failure, so it must not use one of the terminal
    # playback_error types the frontend treats as "playback stopped".
    PLAYBACK_BUFFERING_FEEDBACK_DELAY = 4.0

    def _download_in_progress(video_id):
        with runtime._np_lock:
            if runtime._echo_opening_locked(video_id):
                return True
        return runtime._audio_jobs.contains(runtime._audio_job_key(video_id))

    def _watch_playback_confirmation(serial, video_id, resend, expected=None):
        """Background watchdog: retries `resend()` once if `video_id` isn't
        confirmed playing within PLAYBACK_CONFIRM_TIMEOUT. `resend` is a zero-arg
        callable that re-arms and resends the play command; it should return an
        error string or None. Never raises."""
        if not runtime._valid_video_id(video_id):
            return

        with runtime._np_lock:
            intent_revision = int(runtime._now_playing.get('playback_revision', 0))
            if expected is None:
                expected = (runtime._now_playing.get('alexa_intent_at'),
                            runtime._playback_output.snapshot()['output_token'])

        def _relevant_locked():
            # A pause, same-song replay or output handoff also supersedes this attempt.
            return (not runtime._now_playing.get('_alexa_auth_blocked')
                    and runtime._now_playing.get('video_id') == video_id
                    and runtime._now_playing.get('alexa_intent_at') == expected[0]
                    and runtime._playback_output.snapshot()['output_token'] == expected[1]
                    and int(runtime._now_playing.get('failed_playback_revision', 0)) <= intent_revision)

        def _confirmed():
            with runtime._np_lock:
                return _relevant_locked() and bool(runtime._now_playing.get('playback_confirmed'))

        def _still_relevant():
            with runtime._np_lock:
                return _relevant_locked()

        def _wait_once():
            # Audio cache availability says nothing about Lambda initialization.
            # Both paths allow a cold skill to finish before retrying.
            base_timeout = (runtime.PLAYBACK_CONFIRM_TIMEOUT_CACHED
                            if runtime._youtube_stream_for().current.has(video_id)
                            else runtime.PLAYBACK_CONFIRM_TIMEOUT)
            deadline = time.time() + base_timeout
            buffering_deadline = time.time() + runtime.PLAYBACK_BUFFERING_FEEDBACK_DELAY
            buffering_sent = False
            while time.time() < deadline:
                if _confirmed() or not _still_relevant():
                    return True
                # Play commands are dispatched while yt-dlp may still be fetching
                # the audio, so a missing confirmation can just mean the Echo is
                # blocked on /proxy/'s first byte. Don't count download time
                # toward the timeout — a resend mid-download wouldn't start
                # playback any sooner.
                if runtime._download_in_progress(video_id):
                    if (runtime._multiuser_layer is None
                            or runtime._now_playing.get('_alexa_verified_intent_at') == expected[0]):
                        deadline = time.time() + runtime.PLAYBACK_CONFIRM_TIMEOUT
                elif not buffering_sent and time.time() >= buffering_deadline:
                    # Non-fatal, informational only: lets the UI show "still
                    # working on it" instead of sitting silent until a real
                    # failure (or success) is known.
                    buffering_sent = True
                    runtime._update_now_playing(playback_error={
                        'type': 'buffering',
                        'message': "Still trying to start playback...",
                        'terminal': False})
                time.sleep(runtime.PLAYBACK_CONFIRM_POLL_INTERVAL)
            return _confirmed()

        try:
            if _wait_once():
                return
            if not _still_relevant():
                return
            authentication = runtime._known_alexa_auth_failure()
            if authentication:
                runtime._stop_alexa_auth_failure('', authentication['code'], video_id, expected[0], expected[1])
                return
            if (runtime._multiuser_layer is not None
                    and runtime._now_playing.get('_alexa_verified_intent_at') != expected[0]):
                # An unknown/revoked credential cannot write another user's player.
                # Without an authenticated arm acknowledgement, stop this pending
                # attempt instead of treating it as a bad song or sending again.
                runtime._stop_alexa_auth_failure('', 'alexa_request_unverified', video_id, expected[0], expected[1])
                return
            # A permanently unavailable track must stop here, but the queue can
            # still move on: substituting a *different* upload would be wrong,
            # while sitting on a dead track forever just because the watchdog
            # gave up is a worse outcome for a hands-free device. Advance to the
            # next queue item automatically; if there is none, fall back to the
            # old stop-and-toast behavior.
            if runtime._is_dead_or_flaky_video(video_id):
                runtime.logger.warning("[playback-watchdog] %s is unavailable; skipping", video_id)
                if not runtime._auto_advance_after_failure(serial, video_id, 'unavailable'):
                    runtime._update_now_playing(
                        playing=False,
                        playback_error={'type': 'unavailable',
                                        'message': "This song isn't available. Playback stopped."})
                return
            # A resend during an active rate-limit cooldown cannot succeed —
            # YouTube is already throttling this IP, so a duplicate yt-dlp burst
            # only deepens the block. Skip straight to reporting the failure.
            if runtime._ytdlp_rate_limited():
                remaining = runtime._ytdlp_cooldown_remaining()
                runtime.logger.warning("[playback-watchdog] skipping retry for %s during "
                               "rate-limit cooldown (%.0fs left)", video_id, remaining)
                runtime._update_now_playing(playback_error={
                    'type': 'rate_limited',
                    'message': "YouTube is rate-limiting downloads. Try again in "
                               f"about {int(remaining)}s.",
                    'retry_after_s': int(remaining)})
                return
            # Race guard: a download can start in the instant between the last
            # _wait_once loop check and here. Resending now would let the Echo
            # open a second /proxy/ for the same video_id while the first
            # download is still running — the exact duplicate-yt-dlp-process bug
            # _download_in_progress exists to prevent. One more short wait lets
            # that in-flight download finish (or keep extending) instead.
            if runtime._download_in_progress(video_id):
                runtime.logger.info("[playback-watchdog] download started for %s just "
                            "before retry; waiting instead of resending", video_id)
                if _wait_once():
                    return
                if not _still_relevant():
                    return
            runtime.logger.warning("[playback-watchdog] no confirmation for %s in %ss, retrying once", video_id, runtime.PLAYBACK_CONFIRM_TIMEOUT)
            if _confirmed() or not _still_relevant():
                return
            disable = getattr(runtime.alexa_remote.remote, 'disable_control_launch', None)
            if callable(disable):
                disable()
            error = resend()
            if error:
                runtime.logger.error("[playback-watchdog] retry dispatch failed: %s", error)
                runtime._fail_play_dispatch(video_id, expected[0], expected[1], error)
                return
            if _wait_once():
                return
            if not _still_relevant():
                return
            runtime.logger.warning("[playback-watchdog] retry for %s also unconfirmed", video_id)
            # Device timeouts do not prove the selected song is unavailable.
            with runtime._np_lock:
                if not _relevant_locked():
                    return
                runtime._reset_progress(runtime._computed_position_ms())
                runtime._now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
                    playback_error={'type': 'timeout', 'message': runtime._playback_failure_message('timeout')},
                    updated_at=time.time())
                runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision', 0)) + 1
            runtime._notify_sse()
        except Exception:
            runtime.logger.exception("")

    def _watch_resume_confirmation(serial, video_id, staged_revision, expected=None):
        """Background watchdog for the website/voice resume transport.

        Unlike a fresh track play, a resume keeps the same video_id, so the
        generic `_watch_playback_confirmation` relevance check (video_id only)
        cannot tell "user paused again" from "device never confirmed". This
        watcher is bound to the staged intent, output token and revision captured
        before dispatch: any newer
        user intent (pause, seek, track change) bumps the revision and makes
        this watcher give up quietly instead of resending a stale play or
        surfacing a bogus timeout error.

        On an unconfirmed resume it resends the transport resume once, then --
        if the device still never confirms -- surfaces a terminal timeout
        `playback_error` so every browser stops its spinner with an explanation
        instead of sitting on (or falsely claiming) playback. Never raises."""
        if not runtime._valid_video_id(video_id):
            return

        with runtime._np_lock:
            if expected is None:
                expected = (runtime._now_playing.get('alexa_intent_at'),
                            runtime._playback_output.snapshot()['output_token'])
            resume_intent, resume_output = expected

        def _relevant_locked():
            output = runtime._playback_output.snapshot()
            return (runtime._now_playing.get('video_id') == video_id
                    and int(runtime._now_playing.get('playback_revision', 0)) == staged_revision
                    and runtime._now_playing.get('alexa_intent_at') == resume_intent
                    and output['output_token'] == resume_output
                    and output['playback_output'] == 'alexa')

        def _confirmed():
            with runtime._np_lock:
                return (runtime._now_playing.get('video_id') == video_id
                        and bool(runtime._now_playing.get('playing'))
                        and bool(runtime._now_playing.get('playback_confirmed')))

        def _superseded():
            # A newer user intent (pause/seek/track change) or a different track
            # means this resume is no longer the live request: stay quiet.
            with runtime._np_lock:
                return not _relevant_locked()

        def _wait_once():
            base_timeout = (runtime.PLAYBACK_CONFIRM_TIMEOUT_CACHED
                            if runtime._youtube_stream_for().current.has(video_id)
                            else runtime.PLAYBACK_CONFIRM_TIMEOUT)
            deadline = time.monotonic() + base_timeout
            while time.monotonic() < deadline:
                if _confirmed() or _superseded():
                    return True
                # Same "don't count download time" rule as a fresh play: the Echo
                # may be blocked on /proxy/'s first byte after a long pause
                # evicted the cached file, and a resend mid-download would not
                # start playback any sooner.
                if runtime._download_in_progress(video_id):
                    if (runtime._multiuser_layer is None
                            or runtime._now_playing.get('_alexa_verified_intent_at') == resume_intent):
                        deadline = time.monotonic() + runtime.PLAYBACK_CONFIRM_TIMEOUT
                time.sleep(runtime.PLAYBACK_CONFIRM_POLL_INTERVAL)
            return _confirmed() or _superseded()

        try:
            if _wait_once():
                return
            authentication = runtime._known_alexa_auth_failure()
            if authentication:
                runtime._stop_alexa_auth_failure('', authentication['code'], video_id, resume_intent, resume_output)
                return
            if (runtime._multiuser_layer is not None
                    and runtime._now_playing.get('_alexa_verified_intent_at') != resume_intent):
                runtime._stop_alexa_auth_failure('', 'alexa_request_unverified', video_id, resume_intent, resume_output)
                return
            runtime.logger.warning("[resume-watchdog] no confirmation for %s in %ss, retrying once",
                           video_id, runtime.PLAYBACK_CONFIRM_TIMEOUT)
            # Authentication checks may block. Recheck the original attempt after
            # them so a newer pause, resume or output handoff cannot be retriggered.
            if _confirmed() or _superseded():
                return
            disable = getattr(runtime.alexa_remote.remote, 'disable_control_launch', None)
            if callable(disable):
                disable()
            error = runtime.alexa_remote.remote.command(serial, 'play')
            if error:
                runtime.logger.error("[resume-watchdog] retry dispatch failed: %s", error)
                if runtime._alexa_auth_error(error):
                    runtime._stop_alexa_auth_failure(error, expected_video=video_id,
                        expected_intent=resume_intent, expected_output=resume_output)
                    return
                with runtime._np_lock:
                    still_staged = (_relevant_locked()
                                    and not runtime._now_playing.get('playback_confirmed'))
                    if still_staged:
                        runtime._reset_progress(runtime._computed_position_ms())
                        runtime._now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
                            playback_error={'type': 'dispatch_error', 'message': error}, updated_at=time.time())
                        runtime._now_playing['playback_revision'] = staged_revision + 1
                if still_staged:
                    runtime._notify_sse()
                return
            if _wait_once():
                return
            runtime.logger.warning("[resume-watchdog] retry for %s also unconfirmed", video_id)
            with runtime._np_lock:
                still_staged = (_relevant_locked()
                                and not runtime._now_playing.get('playback_confirmed'))
                if still_staged:
                    runtime._reset_progress(runtime._computed_position_ms())
                    runtime._now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
                        playback_error={'type': 'timeout',
                                        'message': "Couldn't resume playback. Check the device and try again."},
                        updated_at=time.time())
                    runtime._now_playing['playback_revision'] = staged_revision + 1
            if still_staged:
                runtime._notify_sse()
        except Exception:
            runtime.logger.exception("")


    # One failover budget per identity: a stream that keeps dying for one account
    # must not exhaust the retries another account's playback is entitled to.

    return (
        _confirm_stream_delivery,
        PLAYBACK_CONFIRM_TIMEOUT,
        PLAYBACK_CONFIRM_TIMEOUT_CACHED,
        PLAYBACK_CONFIRM_POLL_INTERVAL,
        PLAYBACK_BUFFERING_FEEDBACK_DELAY,
        _download_in_progress,
        _watch_playback_confirmation,
        _watch_resume_confirmation,
    )
