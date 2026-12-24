"""Delivery-aware queue promotion, neighbors and extension."""

import asyncio
import sys
import time


def build_queue_transition(runtime):
    def _promote_next_track(reason, position_ms=0):
        """Fallback when the Lambda's PlaybackStarted webhook is lost: the Echo has
        started the next (pre-buffered) track but the server never heard about it,
        so the now-playing card would stay wedged on the finished song.

        Only promotes when there is real evidence the Echo buffered the next
        track (a /proxy/ hit for another video_id while the finished track was
        still current — see proxy_stream's _prefetched_next bookkeeping). Without
        that evidence the Echo most likely went idle because PlaybackNearlyFinished
        never ENQUEUEd anything, and blindly advancing to queue[idx+1] as playing
        creates a split-brain: the website shows playing while the Echo is silent
        (observed 2026-09-19: E_SbwSe15y0 finished naturally, no /next_track/,
        no /proxy/ for go-j1EpaGVo, yet the card flipped to it as playing).
        In that case stay stopped on the finished track and return False."""
        with runtime._np_lock:
            queue = list(runtime._now_playing.get('queue') or [])
            cur_id = runtime._now_playing.get('video_id')
            pf = dict(runtime._playback_revision_state.prefetched_next) if runtime._playback_revision_state.prefetched_next else None
            if pf and 'owner' in pf and pf['owner'] != runtime._prefetch_owner_locked():
                pf = None
            pending = runtime._now_playing.get('_alexa_pending')
            if pending and pending.get('current_video') == cur_id and pf:
                expected = runtime._resolve_next_track(queue, cur_id, runtime._now_playing.get('queue_index'))
                if expected is None and pending.get('loop') and queue and runtime._now_playing.get('queue_index') == len(queue) - 1:
                    expected = queue[0]
                if not expected or pf.get('video_id') != expected.get('video_id'):
                    return False
        next_item = None
        next_idx = -1
        if pf and pf.get('delivered') is True and pf.get('video_id') and pf['video_id'] != cur_id \
                and time.time() - pf.get('at', 0) < runtime._PREFETCH_MAX_AGE:
            vid = pf['video_id']
            next_idx = next((i for i, it in enumerate(queue)
                             if it.get('video_id') == vid), -1)
            with runtime._np_lock:
                dirty = bool(runtime._now_playing.get('queue_web_dirty'))
                current_index = runtime._now_playing.get('queue_index')
            if dirty:
                desired = runtime._resolve_next_track(queue, cur_id, current_index)
                if desired is None and pending and pending.get('loop') and queue and current_index == len(queue)-1:
                    desired = queue[0]
                if not desired or desired.get('video_id') != vid:
                    return False
            next_item = queue[next_idx] if next_idx >= 0 else {'video_id': vid}
        else:
            # No evidence the Echo ever fetched the next audio — it is idle, not
            # silently playing queue[idx+1]. Leave the finished track selected as
            # stopped so the website matches the device.
            runtime.logger.warning(
                "[np] not promoting (%s): no /proxy/ prefetch for a next track "
                "(current=%r); staying stopped instead of guessing queue[idx+1]",
                reason, cur_id)
            return False
        if not next_item or next_item.get('video_id') == cur_id:
            return False
        vid = next_item['video_id']
        sys.stderr.write(f"[np] promote next ({reason}): {vid} {next_item.get('title', '?')!r}\n")
        sys.stderr.flush()
        fields = dict(playing=True, video_id=vid, position_ms=max(0, int(position_ms)),
                      playback_confirmed=True, queue_index=next_idx)
        if next_item.get('title'):
            fields.update(title=next_item['title'], artist=next_item.get('artist', ''),
                          thumbnail=next_item.get('thumbnail', ''),
                          duration_ms=next_item.get('duration_ms', 0))
        runtime._update_now_playing(**fields)
        with runtime._np_lock:
            if runtime._playback_revision_state.prefetched_next and runtime._playback_revision_state.prefetched_next.get('video_id') == vid:
                runtime._playback_revision_state.prefetched_next = None
        # This path exists because the real 'started' webhook for this track never
        # arrived — it's still a genuine new track starting, just detected late,
        # so it must be recorded the same as any other listen (blank metadata here
        # gets backfilled once the lookup below lands, same as the webhook path).
        runtime._record_listen(vid, next_item.get('title', ''), next_item.get('artist', ''),
                       runtime._thumbnail_url(next_item.get('thumbnail')))
        if not next_item.get('title'):
            runtime._bg_thread(runtime._lookup_and_update_np, args=(vid,))
        runtime._bg_thread(runtime._refresh_radio_queue, args=(vid,))
        return True

    def _check_track_overrun():
        """Heartbeat watchdog: playing+confirmed but the position ran well past the
        known duration means both 'finished' and 'started' webhooks were lost."""
        with runtime._np_lock:
            if not (runtime._now_playing.get('playing') and runtime._now_playing.get('playback_confirmed')):
                return
            duration = int(runtime._now_playing.get('duration_ms') or 0)
            started = runtime._now_playing.get('started_at') or 0
            if not duration or not started:
                return
            pos = int(runtime._now_playing.get('position_ms', 0) or 0) \
                + int((time.time() - started) * 1000)
            overshoot = pos - duration
        if overshoot > runtime._OVERRUN_GRACE_MS:
            runtime._promote_next_track('overran duration', position_ms=overshoot)

    def _promote_after_finish(prev_video_id, expected_token=None, expected_intent=None, expected_output=None):
        """Recover a missing boundary start using the latest queue, without undoing user intent."""
        with runtime._np_lock:
            if expected_token is None:
                expected_token = runtime._now_playing.get('alexa_token') or ''
            if expected_intent is None:
                expected_intent = runtime._now_playing.get('alexa_intent_at')
            if expected_output is None:
                expected_output = runtime._playback_output.snapshot()['output_token']
        time.sleep(runtime._FINISH_PROMOTE_DELAY)
        def relevant_locked():
            output = runtime._playback_output.snapshot()
            return (runtime._now_playing.get('video_id') == prev_video_id and not runtime._now_playing.get('playing')
                    and runtime._now_playing.get('alexa_intent_at') == expected_intent
                    and (runtime._now_playing.get('alexa_token') or '') == expected_token
                    and runtime._now_playing.get('_alexa_finished_token') == expected_token
                    and output['playback_output'] == 'alexa' and output['output_token'] == expected_output)
        with runtime._np_lock:
            if not relevant_locked():
                return
        if runtime._promote_next_track('finished, no started webhook', position_ms=int(runtime._FINISH_PROMOTE_DELAY * 1000)):
            return
        with runtime._np_lock:
            if not relevant_locked():
                return
            queue = runtime._now_playing.get('queue') or []
            index = runtime._now_playing.get('queue_index')
            target = runtime._resolve_next_track(queue, prev_video_id, index)
            pending = runtime._now_playing.get('_alexa_pending') or {}
            if target is None and pending.get('loop') and queue and index == len(queue)-1:
                target = queue[0]
            output = runtime._playback_output.snapshot()
            serial = output.get('output_serial')
            needs_continuation = (target is None and not pending.get('loop') and queue
                                  and index == len(queue) - 1 and queue[index].get('video_id') == prev_video_id
                                  and pending.get('current_video') == prev_video_id
                                  and pending.get('token') == expected_token
                                  and pending.get('intent_at') == expected_intent
                                  and pending.get('output_token') == expected_output)
        if not serial:
            return
        if needs_continuation:
            runtime._extend_server_queue(accept=relevant_locked)
        with runtime._np_lock:
            if not relevant_locked():
                return
            queue = runtime._now_playing.get('queue') or []
            index = runtime._now_playing.get('queue_index')
            target = runtime._resolve_next_track(queue, prev_video_id, index)
            if not target and pending.get('loop') and queue and index == len(queue)-1:
                target = queue[0]
            if not target:
                return
            signature = runtime._alexa_queue_signature_locked()
            unavailable_video = (pending.get('unavailable_video')
                if pending.get('queue_signature') == signature and pending.get('current_video') == prev_video_id
                and pending.get('intent_at') == expected_intent and pending.get('output_token') == expected_output
                and pending.get('token') == expected_token else None)
            start = next(i for i, item in enumerate(queue) if item is target)
            candidates = queue[start:start + 4]
        for target in candidates:
            video_id = target.get('video_id')
            if video_id == unavailable_video and unavailable_video:
                continue
            if not runtime._valid_video_id(video_id):
                break
            try:
                runtime._youtube_stream_for().resolve(video_id)
            except runtime.StreamError as error:
                if error.code == 'track_unavailable':
                    continue
            break
        else:
            with runtime._np_lock:
                if not relevant_locked() or runtime._alexa_queue_signature_locked() != signature:
                    return
                runtime._now_playing.update(playback_processing=False,
                    playback_error={'type': 'unavailable', 'message': 'No playable next song was found.'},
                    updated_at=time.time())
            runtime._notify_sse()
            return
        with runtime._np_lock:
            if not relevant_locked() or runtime._alexa_queue_signature_locked() != signature:
                return
            intent = time.time()
            runtime._now_playing.update(video_id=target['video_id'], title=target.get('title',''),
                artist=target.get('artist',''), artists=target.get('artists',[]), thumbnail=target.get('thumbnail',''),
                duration_ms=target.get('duration_ms',0), queue_index=next(i for i,item in enumerate(queue) if item is target),
                position_ms=0, started_at=intent, playing=True, playback_confirmed=False,
                playback_processing=True, alexa_intent_at=intent, updated_at=intent)
            runtime._now_playing['playback_revision'] = int(runtime._now_playing.get('playback_revision',0))+1
            runtime._now_playing.pop('_alexa_finished_token',None)
        runtime._notify_sse()
        runtime._schedule_play_dispatch(serial,target['video_id'],expected_intent=intent,expected_output=expected_output,delay=0)

    def _queue_neighbor(action):
        cur = runtime._get_now_playing()
        queue = cur.get('queue') or []
        video_id = cur.get('video_id', '')
        if len(queue) <= 1 and video_id:
            runtime._refresh_radio_queue(video_id)
            cur = runtime._get_now_playing()
            queue = cur.get('queue') or []
        if len(queue) <= 1:
            return None, "Recommendations are still loading. Try again in a moment."
        idx = cur.get('queue_index', -1)
        if idx < 0 and video_id:
            idx = next((i for i, item in enumerate(queue) if item.get('video_id') == video_id), -1)
        if idx < 0:
            idx = 0
        target_idx = idx + (1 if action == 'next' else -1)
        if target_idx < 0:
            return None, "You're already at the first recommendation."
        if target_idx >= len(queue):
            # End of the visible queue: extend it with the radio continuation of
            # the last track instead of dead-ending, mirroring what the skill does
            # at PlaybackNearlyFinished.
            extended = runtime._extend_server_queue()
            cur = runtime._get_now_playing()
            queue = cur.get('queue') or []
            if not extended or target_idx >= len(queue):
                return None, "No more recommendations are loaded yet."
        return (target_idx, queue[target_idx]), None

    def _extend_server_queue(accept=None):
        """Append the radio continuation of the queue's last track to the visible
        queue (dedup against what's already there). Returns True iff it grew."""
        try:
            cur = runtime._get_now_playing()
            queue = cur.get('queue') or []
            if not queue:
                return False
            last_id = queue[-1].get('video_id', '')
            if not runtime._valid_video_id(last_id):
                return False
            playlist = asyncio.run(runtime.Supporting.get_radio_queue(last_id))
            if not playlist:
                return False
            have = {q.get('video_id') for q in queue}
            new_items = []
            for item in playlist:
                vid = item.get('video_id', '')
                if not vid or vid in have:
                    continue
                have.add(vid)
                t = item.get('thumbnail')
                thumb = t.get('url', '') if isinstance(t, dict) else (t if isinstance(t, str) else '')
                new_items.append({
                    'title': item.get('title', ''),
                    'artist': item.get('artist', ''),
                    'thumbnail': thumb,
                    'video_id': vid,
                    'duration_ms': item.get('duration_ms', 0),
                })
            if not new_items:
                return False
            with runtime._np_lock:
                live = list(runtime._now_playing.get('queue') or [])
                # Only append if the queue hasn't been replaced meanwhile.
                if not live or live[-1].get('video_id') != last_id or (accept is not None and not accept()):
                    return False
                runtime._now_playing['queue'] = live + new_items
                runtime._now_playing['updated_at'] = time.time()
            runtime._notify_sse()
            return True
        except Exception:
            runtime.logger.exception("")
            return False

    return (
        _promote_next_track,
        _check_track_overrun,
        _promote_after_finish,
        _queue_neighbor,
        _extend_server_queue,
    )
