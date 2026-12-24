"""Operator health panel, journal and error APIs."""

from flask import jsonify
from flask import redirect
from flask import render_template
from flask import request
from flask import session
import os
import re
import tempfile
import time


def register_status_routes(app, runtime):
    def _status_snapshot():
        now = time.time()
        telemetry = runtime._operational.snapshot()
        telemetry.pop('caches', None)
        unavailable = []
        def read_component(name, function, fallback):
            try:
                return function()
            except Exception:
                unavailable.append(name)
                return fallback
        storage = read_component('storage', lambda: runtime._status_storage.get(lambda: {
            'captured_at': time.time(), 'system': runtime.system_snapshot(tempfile.gettempdir(), runtime.DB_FILE)}), {'available': False})
        streaming = runtime._youtube_streams.snapshot()
        cookie = read_component('download cookies', lambda: runtime.download_cookies.inspection(runtime.Supporting.get_ytdlp_cookies_file()), {'present': False})
        amazon = read_component('Amazon session', runtime.alexa_remote.remote.is_logged_in, None)
        if isinstance(amazon, tuple):
            amazon = amazon[0]
        with runtime._dead_video_ids_lock:
            dead = len(runtime._dead_video_ids)
        with runtime._flaky_video_ids_lock:
            flaky = len(runtime._flaky_video_ids)
        with runtime._np_lock:
            queue_length = len(runtime._now_playing.get('queue') or [])
            playback = {'playing': bool(runtime._now_playing.get('playing')), 'queue_length': queue_length,
                        'confirmed': bool(runtime._now_playing.get('playback_confirmed'))}
        reserve = storage.get('system', {}).get('disk', {}).get('free_bytes')
        cooldown = runtime._ytdlp_cooldown_remaining()
        inbox = read_component('error journal', runtime._status_journal.summary, {'available': False, 'unseen': None})
        alerts = [{'level': 'warning', 'title': name + ' unavailable', 'detail': 'This local collector could not complete. Other metrics remain available.'} for name in unavailable]
        if not inbox.get('available'):
            alerts.append({'level': 'warning', 'title': 'Operational log storage unavailable', 'detail': 'Error counts and log history cannot currently be read. Playback continues independently.'})
        if inbox.get('dropped', 0):
            alerts.append({'level': 'warning', 'title': 'Some operational logs were dropped', 'detail': 'The bounded log queue or storage could not retain every event. The log section reports the process-local dropped count.'})
        if storage.get('system', {}).get('database', {}).get('readable') is False:
            alerts.append({'level': 'critical', 'title': 'Database read check failed', 'detail': 'The read-only database check could not complete.'})
        if reserve is not None and reserve < 64 * 1024 * 1024:
            alerts.append({'level':'critical', 'title':'Storage space is low', 'detail':'Less than 64 MiB remains available. Streaming continues if temporary audio cannot be retained.'})
        if cooldown:
            alerts.append({'level': 'warning', 'title': 'YouTube cooldown active', 'detail': 'Speculative fetching is paused after upstream rate limiting.'})
        if not cookie['present']:
            alerts.append({'level': 'warning', 'title': 'Download cookies are not configured', 'detail': 'Some YouTube formats may require authenticated downloads.'})
        elif cookie.get('format_valid') is False:
            alerts.append({'level': 'warning', 'title': 'Cookie export format is invalid', 'detail': 'Replace it with a Netscape-format YouTube cookie export.'})
        elif cookie.get('format_valid') and not cookie.get('youtube_active'):
            alerts.append({'level': 'warning', 'title': 'No unexpired YouTube cookies', 'detail': 'The saved export has no active YouTube cookies. Session cookies may still require a fresh validation.'})
        elif cookie.get('validation') is False:
            alerts.append({'level': 'warning', 'title': 'Last cookie validation failed', 'detail': 'Run a fresh audio check or replace the cookie export from your account menu.'})
        return dict(telemetry, generated_at=now, uptime_seconds=max(0, now - runtime._start_time_epoch),
            health='critical' if any(row['level'] == 'critical' for row in alerts) else ('warning' if alerts else 'healthy'),
            alerts=alerts, storage=storage,
            error_inbox=inbox,
            search_activity=next(({'requests': row['requests'], 'errors': row['errors'], 'average_ms': row['average_ms']}
                                  for row in telemetry['routes'] if row['route'] == 'GET /alexa/search/'), {'requests': 0, 'errors': 0, 'average_ms': None}),
            fetching={**streaming, 'queued_and_running': runtime._audio_jobs.snapshot()['queued'] + runtime._audio_jobs.snapshot()['active'],
                      'preparation': runtime._audio_jobs.snapshot(), 'resolver_slots': runtime._RESOLVE_CONCURRENCY,
                      'prefetch_slots': runtime._PREFETCH_CONCURRENCY, 'cooldown_seconds': cooldown,
                      'known_dead': dead, 'temporarily_flaky': flaky},
            cookies={'downloads': cookie, 'youtube_headers': runtime.file_info(os.environ.get('YTMUSIC_AUTH_FILE') or 'headers_auth.json'),
                     'amazon_session_in_memory': bool(amazon)}, playback=playback)

    @app.route('/status', methods=['GET'])
    @app.route('/status/', methods=['GET'])
    def status_panel():
        # Service status lives with the administrator now; players never saw
        # anything actionable there and it exposes server-wide figures. The owner
        # key still opens it because the middleware promises diagnostics while the
        # database — and therefore an admin login — is unavailable.
        if not (runtime._valid_key_supplied() or runtime._admin_logged_in()):
            return runtime._no_store(redirect('/admin/' if runtime._logged_in() else '/login/?next=%2Fstatus'))
        # Rendered inside the administrator shell rather than as its own site: the
        # page is an admin destination, and opening it used to feel like leaving the
        # panel. The route stays here, not on the blueprint, because the owner key
        # must still open diagnostics while the database -- and so any admin session
        # -- is unavailable.
        layer = runtime._multiuser_layer
        identity = runtime._mu_web_identity()
        # The status page is rendered by this route instead of the blueprint, so it
        # has to ask for the shell's theme itself -- otherwise a light-theme panel
        # would open a dark page at the one destination admins actually visit.
        from multiuser.admin import _theme_for
        response = runtime._no_store(app.make_response(render_template(
            'status.html', asset_v=runtime._STATIC_VERSION, back_href='/admin/', back_label='Back to admin',
            page='status', title='Service status',
            base_path=layer.config.base_path if layer is not None else '/admin',
            mu_config=layer.config if layer is not None else None,
            admin_user=identity,
            theme=_theme_for(layer, identity) if layer is not None else 'dark',
            csrf_token=session.get('mu_csrf', ''))))
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return response

    @app.route('/api/status', methods=['GET'])
    @app.route('/api/status/', methods=['GET'])
    def status_api():
        if not (runtime._valid_key_supplied() or runtime._admin_logged_in()):
            return runtime._no_store(app.make_response(runtime.error_response('Owner or administrator access required.', 401)))
        response = runtime._no_store(jsonify(runtime._status_snapshot()))
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    def _status_owner_error():
        # The API key stays valid here on purpose: the middleware above promises
        # diagnostics during a database outage, and an admin session cannot exist
        # while the login store is down.
        if not (runtime._valid_key_supplied() or runtime._admin_logged_in()):
            return runtime._no_store(app.make_response(runtime.error_response('Owner or administrator access required.', 401)))

    def _status_args():
        try:
            limit = int(request.args.get('limit', 50))
            before = int(request.args['before']) if request.args.get('before') else None
            if not 1 <= limit <= 100 or (before is not None and not 1 <= before <= 9223372036854775807): raise ValueError()
            return limit, before
        except (ValueError, TypeError):
            raise ValueError('Invalid pagination') from None

    def _status_journal_response(function):
        denied = _status_owner_error()
        if denied is not None: return denied
        try:
            if not runtime._status_journal.available:
                return runtime._no_store(app.make_response(runtime.error_response('Log storage is temporarily unavailable.', 503)))
            return runtime._no_store(jsonify(function()))
        except ValueError:
            return runtime._no_store(app.make_response(runtime.error_response('Invalid log filter or cursor.', 400)))
        except Exception:
            return runtime._no_store(app.make_response(runtime.error_response('Log storage is temporarily unavailable.', 503)))

    @app.route('/api/status/logs')
    @app.route('/api/status/errors')
    def status_logs():
        def read():
            limit, before = _status_args()
            level, source, search = request.args.get('level', ''), request.args.get('source', ''), request.args.get('q', '')
            if level not in ('', 'INFO', 'WARNING', 'ERROR', 'CRITICAL') or len(source)>80 or len(search)>200: raise ValueError()
            return runtime._status_journal.query(errors=request.path.endswith('/errors'), level=level, source=source, search=search, before=before, limit=limit)
        return _status_journal_response(read)

    @app.route('/api/status/errors/<ident>')
    def status_error_detail(ident):
        denied = _status_owner_error()
        if denied is not None: return denied
        if not re.fullmatch(r'[a-f0-9]{32}', ident):
            return runtime._no_store(app.make_response(runtime.error_response('Error not found.', 404)))
        result = _status_journal_response(lambda: runtime._status_journal.detail(ident))
        if result.status_code == 200 and result.get_json() is None:
            return runtime._no_store(app.make_response(runtime.error_response('Error expired or is no longer retained.', 404)))
        return result

    @app.route('/api/status/errors/seen', methods=['POST'])
    def status_error_seen():
        def mark():
            body = request.get_json(silent=True) or {}
            ids = body.get('ids') if isinstance(body, dict) else None
            if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or any(not isinstance(ident, str) or not re.fullmatch(r'[a-f0-9]{32}', ident) for ident in ids): raise ValueError()
            return runtime._status_journal.seen(ids)
        return _status_journal_response(mark)

    return _status_snapshot
