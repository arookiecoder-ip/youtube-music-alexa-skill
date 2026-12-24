"""Playback event, polling and compatibility stream snapshots."""

from flask import Response
from flask import jsonify
from flask import request
import json
import time


def register_now_playing_routes(app, runtime):
    @app.route('/api/app/events/snapshot/', methods=['GET'])
    def playback_event_snapshot():
        # This read is also the gateway's authorization check on connect and every
        # heartbeat. Never let an API key or Jam guest subscribe to owner state.
        if not runtime._logged_in():
            return jsonify({'error': 'web_session_required'}), 401
        serial = runtime._effective_serial(request.args.get('serial')) or 'phone'
        with runtime._np_lock:
            snapshot = runtime._np_snapshot(serial, retain_errors=True)
            epoch, revision = runtime.playback_events.version()
            if (request.args.get('queue_version') == str(snapshot['queue_version']) and
                    request.args.get('output_token') == snapshot['output_token']):
                snapshot.pop('queue', None)
        response = jsonify(type='playback_state', event_epoch=epoch,
                           event_revision=revision, state=snapshot)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.route("/alexa/now_playing/", methods=["GET"])
    def alexa_now_playing():
        is_jam = runtime._jam_guest()
        serial = runtime._effective_serial(request.args.get("serial"))
        if not serial:
            return runtime.error_response('missing "serial"', 400)
        # Same shape as the SSE payload (progress fields included) so the poll
        # fallback keeps the bar in sync just like the live stream does.
        with runtime._np_lock:
            snapshot = runtime._np_snapshot(serial, retain_errors=request.args.get('error_events') == '1')
            # Only offer a lyrics transition for this account's actually buffered
            # queue occurrence. Never advance playback based on a duration estimate.
            pending = runtime._now_playing.get('_alexa_pending') or {}
            if (not is_jam and pending.get('audio_delivered')
                    and snapshot.get('playback_output') == 'alexa'
                    and not snapshot.get('playing') and not snapshot.get('playback_processing')
                    and pending.get('token') and pending['token'] == runtime._now_playing.get('_alexa_finished_token')
                    and 0 <= time.time() - runtime._now_playing.get('_alexa_finished_at', 0) < 3
                    and pending.get('current_video') == snapshot['video_id']
                    and pending.get('current_index') == snapshot['queue_index']
                    and pending.get('token') == runtime._now_playing.get('alexa_token')
                    and pending.get('intent_at') == runtime._now_playing.get('alexa_intent_at')
                    and pending.get('output_token') == snapshot.get('output_token')
                    and pending.get('queue_signature') == runtime._alexa_queue_signature_locked()
                    and pending.get('next_video') != snapshot['video_id']
                    and 0 <= time.time() - pending.get('at', 0) < runtime._PREFETCH_MAX_AGE):
                snapshot['buffered_next_video'] = pending['next_video']
                snapshot['boundary_elapsed_ms'] = int((time.time() - runtime._now_playing['_alexa_finished_at']) * 1000)
        # Queue updates replace the list. Keep JSON encoding of long queues
        # outside the player lock so a poll cannot stall a transport command.
        if request.args.get('queue_version') == str(snapshot['queue_version']):
            snapshot.pop('queue', None)
        return jsonify(runtime._jam_safe_now_playing(snapshot) if is_jam else snapshot)

    @app.route("/alexa/now_playing/stream")
    def now_playing_stream():
        serial = runtime._effective_serial(request.args.get("serial"))
        """Return one SSE snapshot for compatibility with older browser tabs."""
        # A never-ending WSGI response owns one Waitress worker. Enough old or
        # reloading tabs therefore prevent the HTML for every direct SPA URL from
        # being served until the process restarts. Send one valid SSE event and
        # close instead. Legacy EventSource tabs reconnect after ``retry`` while
        # current tabs use the finite JSON polling endpoint above.
        with runtime._np_lock:
            snap = runtime._np_snapshot(serial)
        if runtime._jam_guest():
            snap = runtime._jam_safe_now_playing(snap)
        body = 'retry: 3000\n' + f'data: {json.dumps(snap)}\n\n'
        return Response(body, content_type='text/event-stream',
                        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


    # The remote's play box accepts pasted YouTube / YT Music links as well as typed
    # song names. Song URLs play by exact video id; playlist-only URLs still fall
    # back through the older resolver below.
