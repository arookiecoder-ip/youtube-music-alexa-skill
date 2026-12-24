"""Playback failover and bounded dispatch retries."""




def build_playback_recovery(runtime):
    def _playback_failure_message(reason, stopped=False):
        text = {
            'offline': 'Alexa is offline. Reconnect the Echo and try again.',
            'timeout': 'Alexa did not reply. Check the Echo connection and try again.',
            'server_issue': 'The audio server could not serve this song. Check the server and try again.',
            'MEDIA_ERROR_SERVICE_UNAVAILABLE': 'Alexa could not reach the audio service. Check the Echo connection and server.',
            'unavailable': 'This song is unavailable.'
        }.get(reason, 'Alexa could not play the song. Check the device connection and audio server.')
        return ('Stopped after 5 consecutive failed songs. ' if stopped else '') + text

    def _auto_advance_after_failure(serial, video_id, reason):
        """Best-effort skip to the next queue item after `video_id` fails to play.

        Returns True if a next track was found and dispatched, in which case the
        caller must NOT also surface a `playback_error` (a fresh dispatch, once
        confirmed, clears any stale error on its own). Returns False if there is
        nothing to advance to, leaving the caller's own error-and-stop path as the
        fallback so the user is never left with silence and no explanation.
        """
        if not runtime._still_relevant_video(video_id):
            return False
        if runtime._alexa_auth_error(reason, reason):
            runtime._stop_alexa_auth_failure(reason, reason, expected_video=video_id)
            return True
        authentication = runtime._known_alexa_auth_failure()
        if authentication:
            runtime._stop_alexa_auth_failure('', authentication['code'], expected_video=video_id)
            return True
        with runtime._np_lock:
            if runtime._now_playing.get('_alexa_auth_blocked'):
                return True
            occurrence = (serial, video_id, runtime._now_playing.get('queue_index', -1))
        count, fresh = runtime._playback_failover_budget.fail(occurrence)
        if not fresh:
            return True  # Duplicate webhook/watchdog for the same failed occurrence.
        if count >= runtime._playback_failover_budget.limit:
            runtime._update_now_playing(playing=False, playback_processing=False,
                playback_error={'type': reason, 'message': runtime._playback_failure_message(reason, stopped=True),
                                'consecutive_failures': count})
            return True  # Handled terminally; caller must not overwrite the message.
        target, err = runtime._queue_neighbor('next')
        if not target:
            runtime.logger.info("[playback-watchdog] no next track to auto-advance to "
                        "after %s (%s): %s", video_id, reason, err)
            return False
        next_idx, next_item = target
        next_id = next_item.get('video_id')
        if not next_id or not runtime._valid_video_id(next_id):
            return False
        runtime.logger.warning("[playback-watchdog] auto-advancing to %s after %s (%s)",
                       next_id, video_id, reason)
        staged = runtime._update_now_playing(_require_alexa_access=True,
            video_id=next_id, queue_index=next_idx, playing=True,
            title=next_item.get('title', ''), artist=next_item.get('artist', ''),
            thumbnail=next_item.get('thumbnail', ''),
            duration_ms=next_item.get('duration_ms', 0),
            playback_confirmed=False,
            playback_error={'type': reason, 'message': f'Song failed ({count}/5). Trying the next song.',
                            'terminal': False, 'skipped_video_id': video_id})
        if staged is False:
            return True
        dispatch_error = runtime._dispatch_play_with_retry(serial, next_id)
        if dispatch_error:
            runtime.logger.error("[playback-watchdog] auto-advance dispatch failed: %s", dispatch_error)
            if runtime._alexa_auth_error(dispatch_error):
                runtime._stop_alexa_auth_failure(dispatch_error, expected_video=next_id)
                return True
            runtime._update_now_playing(playing=False, playback_processing=False, playback_error={
                'type': 'offline' if 'offline' in str(dispatch_error).lower() else 'dispatch_error',
                'message': str(dispatch_error)})
        return True

    def _still_relevant_video(video_id):
        with runtime._np_lock:
            return runtime._now_playing.get('video_id') == video_id

    def _dispatch_play_with_retry(serial, video_id, offset_ms=0):
        """Arm+send video_id for playback, watchdog-guarded: if the Echo never
        confirms within PLAYBACK_CONFIRM_TIMEOUT, resend once automatically.
        Returns an error string from the *initial* send, or None. The retry (if
        any) happens in the background and reports failure via 'playback_error'
        in now_playing rather than this return value."""
        def _send():
            if runtime._now_playing.get('_alexa_auth_blocked'):
                return 'Alexa authentication failed. Reconnect Amazon or correct the skill settings before retrying.'
            runtime._arm_play(serial, video_id, offset_ms)
            return runtime.alexa_remote.remote.play_video_id(serial, video_id, offset_ms)

        with runtime._np_lock:
            expected = (runtime._now_playing.get('alexa_intent_at'),
                        runtime._playback_output.snapshot()['output_token'])
        error = _send()
        if error:
            if runtime._alexa_auth_error(error):
                runtime._stop_alexa_auth_failure(error, expected_video=video_id,
                    expected_intent=expected[0], expected_output=expected[1])
            return error
        runtime._spawn_for_identity(runtime._current_identity(), runtime._watch_playback_confirmation,
                            args=(serial, video_id, _send, expected), name='playback-watchdog')
        return None


    # ---------- web remote (controls Echo devices via alexa_remote) ----------

    # How long a password-verified login has to enter its 2FA code before the
    # pending state expires and it must start over.

    return (
        _playback_failure_message,
        _auto_advance_after_failure,
        _still_relevant_video,
        _dispatch_play_with_retry,
    )
