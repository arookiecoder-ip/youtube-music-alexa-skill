"""Skill queue traversal, radio and catalog search."""

from datetime import datetime
from flask import jsonify
from flask import request
import asyncio
import hashlib
import json
import re
import sys
import time


def register_skill_radio_routes(app, runtime):
    @app.route("/next_track/", methods=["GET"])
    def next_track():
        """Authoritative next-up track in the web remote's live queue.

        The Alexa skill's enqueue path is meant to call this (with
        ``?after=<current video_id>``) to resolve what plays next, instead of
        trusting a stale copy of the queue it holds locally. Because the answer is
        derived from the server queue at request time, every queue mutation
        (reorder, add/remove, shuffle) is already reflected, including changes made
        moments before a song ends. Returns {"track": {...}} or {"track": null}
        when the current video is gone or is last in the queue.
        """
        after = request.args.get("after") or ''
        strict = request.args.get('protocol') == '2'
        clock_corrected = False
        with runtime._np_lock:
            output = runtime._playback_output.snapshot()
            version = runtime._queue_version_locked()
            queue = list(runtime._now_playing.get('queue') or [])
            current_index = runtime._now_playing.get('queue_index') if runtime._now_playing.get('video_id') == after else None
            current_token = runtime._now_playing.get('alexa_token') or ''
            supplied_token = request.args.get('token') or ''
            permitted = (output['playback_output'] != 'phone' and
                         runtime._now_playing.get('video_id') == after and
                         bool(runtime._now_playing.get('playing')) and
                         (not current_token or current_token == supplied_token))
            item = runtime._resolve_next_track(queue, after, current_index)
            if item is None and request.args.get('loop') == '1' and queue:
                last_index = len(queue) - 1
                if queue[last_index].get('video_id') == after and (current_index is None or current_index == last_index):
                    item = queue[0]
            # Bound decisions to the receiver, process lifetime, queue and latest intent.
            # Metadata/volume polls do not invalidate a decision; pause/seek/skip do.
            identity = [output.get('output_epoch'), output.get('output_token'),
                        after, supplied_token, runtime._alexa_queue_signature_locked(), runtime._now_playing.get('alexa_intent_at'),
                        item.get('entry_id') if item else None, item.get('video_id') if item else None]
            decision_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
            response = {'track': None if item is None else {
                'title': item.get('title', ''), 'artist': item.get('artist', ''),
                'video_id': item.get('video_id', ''), 'thumbnail': runtime._thumbnail_metadata(item.get('thumbnail')),
                'duration_ms': item.get('duration_ms', 0), 'entry_id': item.get('entry_id')}}
            if strict:
                response.update(authoritative=True, permitted=permitted, queue_version=version,
                                decision_id=decision_id, valid=permitted,
                                allow_continuation=bool(queue and current_index == len(queue) - 1 and not item and request.args.get('loop') != '1'))
                if request.args.get('validate'):
                    response['valid'] = permitted and request.args['validate'] == decision_id
                    # Remember the exact token sent to the Echo, including its
                    # skill-window index and account binding. If Started is lost,
                    # the next NearlyFinished must still match this occurrence.
                    queued_token = request.args.get('queued_token', '')
                    pending = runtime._now_playing.get('_alexa_pending') or {}
                    if response['valid'] and item and queued_token and pending.get('decision_id') == decision_id:
                        pattern = r'[0-9]{1,6}\|' + re.escape(item['video_id']) + r'\|q' + decision_id + r'(?:\|b[0-9a-f]{64})?'
                        if re.fullmatch(pattern, queued_token):
                            pending['queued_token'] = queued_token
                elif permitted:
                    if request.args.get('sample_at'):
                        try:
                            sample_at = datetime.fromisoformat(request.args['sample_at'].replace('Z', '+00:00')).timestamp()
                        except (ValueError, TypeError, OverflowError):
                            sample_at = None
                        clock_corrected = runtime._correct_alexa_clock_locked(output, supplied_token, '',
                            request.args.get('sample_offset_ms'), sample_at)
                    runtime._now_playing['_alexa_pending'] = {
                        'decision_id': decision_id, 'queue_version': version, 'queue_signature': runtime._alexa_queue_signature_locked(),
                        'current_video': after, 'current_index': current_index, 'loop': request.args.get('loop') == '1',
                        'next_video': item.get('video_id') if item else None, 'token': supplied_token,
                        'intent_at': runtime._now_playing.get('alexa_intent_at'),
                        'output_token': output.get('output_token'), 'at': time.time()}
                    if item:
                        record = dict(runtime._now_playing['_alexa_pending'])
                        record['loop'] = request.args.get('loop') == '1'
                        record['current_entry'] = queue[current_index].get('entry_id') if isinstance(current_index, int) and 0 <= current_index < len(queue) else None
                        runtime._alexa_queue_decisions[decision_id] = record
                        while len(runtime._alexa_queue_decisions) > 32:
                            runtime._alexa_queue_decisions.popitem(last=False)
                if not permitted:
                    response['track'] = None
        if clock_corrected:
            runtime._notify_sse()
        # Only the authenticated receiver can obtain its permitted successor.
        # Bundling avoids another round trip during PlaybackNearlyFinished.
        if (strict and permitted and response['track'] and not request.args.get('validate')
                and request.args.get('include_stream') == '1'
                and request.environ.get('musicbox.alexa_token_authorized')
                and request.environ.get('musicbox.alexa_binding')):
            response['stream'] = asyncio.run(runtime.Supporting.get_stream(response['track']['video_id']))
            return jsonify(response), 200, {'Cache-Control': 'private, no-store'}
        return jsonify(response)

    @app.route("/get_radio/", methods=["GET"])
    async def get_radio():
        if runtime._now_playing.get('_jam_driver_room') and runtime._jam_token_valid(runtime._now_playing['_jam_driver_room']):
            return jsonify(playlist=[])
        """Radio/autoplay continuation for a seed video. The skill calls this
    lazily after playback starts so the initial play isn't blocked waiting for
    the queue. Returns {'playlist': [ {title, artist, video_id, thumbnail}, ... ]}."""
        start_time = time.time()
        video_id = request.args.get("video_id")
        if not video_id:
            return runtime.error_response('missing required parameter "video_id"', 400)
        if not runtime._valid_video_id(video_id):
            return runtime.error_response('invalid "video_id"', 400)
        continuation = request.args.get('continuation') == '1' and not request.environ.get('musicbox.audio_scoped')
        guard = None
        if continuation:
            with runtime._np_lock:
                out = runtime._playback_output.snapshot()
                queue = runtime._now_playing.get('queue') or []
                if (out['playback_output'] != 'alexa' or not runtime._now_playing.get('playing') or
                        runtime._now_playing.get('video_id') != video_id or
                        runtime._now_playing.get('queue_index') != len(queue) - 1 or
                        (runtime._now_playing.get('alexa_token') and request.args.get('token') != runtime._now_playing['alexa_token'])):
                    return jsonify({'playlist': []})
                guard = (runtime._queue_version_locked(), out['output_token'], runtime._now_playing.get('alexa_intent_at'))
        playlist = await runtime.Supporting.get_radio_queue(video_id)
        runtime.logger.info('Completed get_radio in %.2f seconds.', time.time() - start_time)
        if not playlist:
            return runtime.error_response('no radio queue found', 404)
        if continuation:
            with runtime._np_lock:
                out = runtime._playback_output.snapshot()
                now = (runtime._queue_version_locked(), out['output_token'], runtime._now_playing.get('alexa_intent_at'))
                if (now != guard or out['playback_output'] != 'alexa' or
                        not runtime._now_playing.get('playing') or runtime._now_playing.get('video_id') != video_id):
                    return jsonify({'playlist': []})
                queue = runtime._now_playing.get('queue') or []
                seen = {item.get('video_id') for item in queue}
                added = []
                for item in playlist:
                    if item.get('video_id') and item['video_id'] not in seen:
                        seen.add(item['video_id'])
                        added.append(dict(item))
                        if len(added) == 25:
                            break
                if added:
                    runtime._now_playing['queue'] = list(queue) + added
                    runtime._queue_version_locked()
            if added:
                runtime._notify_sse()
            return jsonify({'playlist': added})
        if (request.args.get('update_queue', '1') == '0'
                or request.environ.get('musicbox.audio_scoped')
                or runtime._playback_output.snapshot()['playback_output'] == 'phone'):
            return jsonify({'playlist': playlist})
        # Refresh the web remote's "Up Next" queue now that we have the full list
        # (find_stream_list only knew the seed). Keep the currently-playing track as
        # index 0; the radio queue is seeded from it so it's normally first anyway.
        try:
            queue = []
            for item in playlist:
                t = item.get('thumbnail')
                thumb = t.get('url', '') if isinstance(t, dict) else (t if isinstance(t, str) else '')
                queue.append({
                    'title': item.get('title', ''),
                    'artist': item.get('artist', ''),
                    'thumbnail': thumb,
                    'video_id': item.get('video_id', ''),
                    'duration_ms': item.get('duration_ms', 0),
                })
            cur = runtime._get_now_playing()
            existing_queue = cur.get('queue') or []
            # Overwrite the queue when it's empty/single, or when it's left over
            # from a previous play (the seed track isn't in it). A populated queue
            # that *does* contain the seed (e.g. user-shuffled) is never clobbered
            # — mirrors _refresh_radio_queue.
            queue_stale = not any(q.get('video_id') == video_id for q in existing_queue)
            if ((len(existing_queue) <= 1 or queue_stale)
                    and (cur.get('video_id') == video_id or not existing_queue)):
                idx = next((i for i, q in enumerate(queue) if q['video_id'] == video_id), 0)
                runtime._update_now_playing(queue=queue, queue_index=idx)
        except Exception:
            pass
        return jsonify({'playlist': playlist})

    @app.route("/find_stream_list/", methods=["GET"])
    async def find_stream_list():
        start_time = time.time()
        query = request.args.get("query")
        filter = request.args.get("filter", "songs")
        if not query:
            return runtime.error_response('missing required parameter "query"', 400)
        if filter not in ('songs', 'artists', 'albums'):
            return runtime.error_response(f'unknown filter "{filter}"', 400)
        runtime._claim_alexa_output()
        response = runtime._get_cached_stream_list(query, filter)
        if response is None:
            pending = runtime._pending_stream_list_event(query, filter)
            if pending:
                pending.wait(2)
                response = runtime._get_cached_stream_list(query, filter)
        if response is None:
            response = await runtime.Supporting.find_stream_list(query, filter)
            runtime._set_cached_stream_list(query, filter, response)
        runtime.logger.info('Completed request in %.2f seconds.', time.time() - start_time)
        if response is None:
            return runtime.error_response('no results found', 404)
        # Capture now-playing metadata + queue (the skill calls this before /proxy/)
        try:
            meta = response.get('song_info', {}).get('metadata', {})
            playlist = response.get('playlist', [])
            queue = []
            for item in playlist:
                thumb = ''
                t = item.get('thumbnail')
                if isinstance(t, dict):
                    thumb = t.get('url', '')
                elif isinstance(t, str):
                    thumb = t
                queue.append({
                    'title': item.get('title', ''),
                    'artist': item.get('artist', ''),
                    'thumbnail': thumb,
                    'video_id': item.get('video_id', ''),
                    'duration_ms': item.get('duration_ms', 0),
                })
            if meta.get('title'):
                thumb = ''
                t = meta.get('thumbnail')
                if isinstance(t, dict):
                    thumb = t.get('url', '')
                elif isinstance(t, str):
                    thumb = t
                # Keep an existing populated queue only when the requested track
                # is already part of it (replay/skip within the same queue, or a
                # user-shuffled queue). A play of a track *outside* the current
                # queue is a fresh request — the old queue is obsolete and must be
                # replaced, otherwise the remote keeps showing the previous play's
                # "Up Next" against the new song.
                cur_queue = (runtime._get_now_playing().get('queue') or [])
                new_vid = meta.get('video_id', '')
                np_fields = dict(playing=False, title=meta['title'],
                                 artist=meta.get('artist', ''),
                                 thumbnail=thumb,
                                 video_id=new_vid,
                                 duration_ms=meta.get('duration_ms', 0))
                cur_idx = next((i for i, q in enumerate(cur_queue)
                                if q.get('video_id') == new_vid), -1)
                if len(cur_queue) <= 1 or cur_idx < 0:
                    np_fields['queue'] = queue
                    np_fields['queue_index'] = 0
                else:
                    np_fields['queue_index'] = cur_idx
                runtime._update_now_playing(**np_fields)
                sys.stderr.write(f"[np] from find_stream_list: {meta['title']!r} queue={len(queue)}\n")
                sys.stderr.flush()
        except Exception:
            pass
        return jsonify(response)
