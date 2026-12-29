"""Delivery-aware queue promotion, neighbors and extension."""

import asyncio
import time


def build_queue_transition(runtime):
    def _promote_next_track(reason, position_ms=0, relevant_locked=None):
        """Recover a missing Started only for the live successor with delivered audio."""
        with runtime._np_lock:
            if relevant_locked is not None and not relevant_locked():
                return False
            pf = runtime._playback_revision_state.prefetched_next
            output = runtime._playback_output.snapshot()
            if (not pf or output['playback_output'] != 'alexa'
                    or time.time() - pf.get('at', 0) >= runtime._PREFETCH_MAX_AGE):
                return False
            if not pf.get('delivered') or ('owner' in pf and pf['owner'] != runtime._prefetch_owner_locked()):
                return False
            next_item = runtime._echo_successor_locked()
            if not next_item or next_item.get('video_id') != pf['video_id']:
                return False
            vid = next_item['video_id']
            queue = runtime._now_playing['queue']
            next_idx = next(i for i, item in enumerate(queue) if item is next_item)
            pending = runtime._now_playing.get('_alexa_pending') or {}
            if (pending.get('queued_token') and pending.get('next_video') == vid
                    and pending.get('current_video') == runtime._now_playing.get('video_id')
                    and pending.get('token') == runtime._now_playing.get('alexa_token')
                    and pending.get('intent_at') == runtime._now_playing.get('alexa_intent_at')
                    and pending.get('output_token') == output['output_token']):
                runtime._now_playing['alexa_token'] = pending['queued_token']
                decision = runtime._alexa_queue_decisions.get(pending['decision_id'])
                if decision:
                    decision['started'] = True
            # Commit under the same lock as the checks. A pause or selection
            # must not get overwritten between checking and promoting the track.
            now = time.time()
            runtime._now_playing.update(playing=True, video_id=vid, queue_index=next_idx,
                position_ms=max(0, int(position_ms)), started_at=now, updated_at=now,
                _last_playback_activity_at=now, playback_confirmed=True, playback_processing=False,
                playback_revision=int(runtime._now_playing.get('playback_revision', 0)) + 1,
                title=next_item.get('title', ''), artist=next_item.get('artist', ''),
                artists=next_item.get('artists') or [], thumbnail=next_item.get('thumbnail', ''),
                duration_ms=next_item.get('duration_ms', 0))
            runtime._now_playing.pop('_alexa_finished_token', None)
            runtime._playback_revision_state.prefetched_next = None
            runtime._bump_playback_generation()
        runtime.logger.info('[np] recovered buffered successor %s (%s)', vid, reason)
        runtime._notify_sse()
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
        # A cold next stream may still be opening when Finished arrives.
        # Allow up to one normal startup timeout before trying another Play.
        for _ in range(int(runtime.PLAYBACK_CONFIRM_TIMEOUT / runtime.PLAYBACK_CONFIRM_POLL_INTERVAL)):
            with runtime._np_lock:
                if not relevant_locked():
                    return
                target = runtime._echo_successor_locked()
                if not target or not runtime._echo_opening_locked(target['video_id']):
                    break
            time.sleep(runtime.PLAYBACK_CONFIRM_POLL_INTERVAL)
        if runtime._promote_next_track('finished, no started webhook', position_ms=int(runtime._FINISH_PROMOTE_DELAY * 1000),
                               relevant_locked=relevant_locked):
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
