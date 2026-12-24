"""YouTube browser session lifecycle and account selection."""

from flask import Response
from flask import abort
from flask import jsonify
from flask import redirect
from flask import render_template
from flask import request


def register_youtube_browser_routes(app, runtime):
    @app.route("/api/youtube/browser-auth", methods=["POST"])
    def youtube_browser_auth():
        """Import YouTube Music browser request headers."""
        if not runtime._logged_in():
            return runtime.error_response("Sign in to connect YouTube Music.", 401)
        body = request.get_json(silent=True) or {}
        headers_raw = body.get("headers")
        if not isinstance(headers_raw, str) or not headers_raw.strip():
            return runtime.error_response("Paste the request headers from a music.youtube.com /browse request.", 400)
        if len(headers_raw) > 128 * 1024:
            return runtime.error_response("Headers input is too large.", 413)

        try:
            runtime._promote_youtube_browser_headers(headers_raw)
            runtime._invalidate_youtube_auth_caches()
            return jsonify({"success": True})
        except Exception as e:
            runtime.logger.warning("YouTube browser-header import failed: %s", e)
            return runtime.error_response(str(e), 400)

    def _browser_owner_id():
        """The identity that owns a capture session: its own credential, its own profile.

        This used to be the web session id, which is per-cookie rather than per-account:
        two tabs of the same account would have looked like two different owners. An
        admin driving a *user's* profile through the panel is the one exception, and it
        is scoped to this browser's calls by a signed token (see `_browser_as_target`)."""
        return runtime._browser_as_target() or runtime._current_identity()

    def _browser_profile_key():
        """The sidecar's Chromium profile directory for this identity.

        The owner keeps the base profile, where its existing Google login lives;
        an account gets its own directory so signing in never overwrites anyone else."""
        return runtime.account_user_id(runtime._browser_owner_id())

    def _browser_session_start(owner_id):
        """Open the touch sign-in surface for *this* identity's Chromium profile."""
        viewport = (request.get_json(silent=True) or {}).get('viewport')
        try:
            token, status = runtime._youtube_browser_sessions.start(
                owner_id, runtime._browser_profile_key(), viewport=viewport)
        except ValueError:
            return runtime.error_response('Invalid sign-in browser size.', 400)
        if token is None:
            # The sidecar drives one visible browser at a time, so a second account's
            # sign-in is refused rather than silently stealing the first one's window.
            return jsonify(status), 409
        response = jsonify(dict(status, url="/accounts/youtube"))
        response.set_cookie(runtime._youtube_browser_sessions.COOKIE_NAME, token,
                            max_age=int(runtime._youtube_browser_sessions.lease_ttl),
                            secure=app.config['SESSION_COOKIE_SECURE'], httponly=True,
                            samesite='Lax', path='/')
        return response

    @app.route("/api/youtube/browser-session/start", methods=["POST"])
    def youtube_browser_session_start():
        if not runtime._logged_in():
            return runtime.error_response("Sign in to connect YouTube Music.", 401)
        return _browser_session_start(runtime._browser_owner_id())

    @app.route("/api/youtube/browser-session/status", methods=["GET"])
    def youtube_browser_session_status():
        if not runtime._logged_in():
            return runtime.error_response("Sign in to connect YouTube Music.", 401)
        return jsonify(runtime._youtube_browser_sessions.poll(runtime._browser_owner_id()))

    @app.route("/api/youtube/browser-session/retry", methods=["POST"])
    def youtube_browser_session_retry():
        if not runtime._logged_in():
            return runtime.error_response("Sign in to connect YouTube Music.", 401)
        return _browser_session_start(runtime._browser_owner_id())

    @app.route("/api/youtube/browser-session/stop", methods=["POST"])
    def youtube_browser_session_stop():
        if not runtime._logged_in():
            return runtime.error_response("Sign in to connect YouTube Music.", 401)
        if not runtime._youtube_browser_sessions.authorize(runtime._browser_owner_id(), request.cookies.get(runtime._youtube_browser_sessions.COOKIE_NAME)):
            # Completion already revokes its lease; a late Close must not stop a
            # newer sign-in started on another device.
            return runtime.error_response("Sign-in session expired.", 403)
        runtime._youtube_browser_sessions.revoke(runtime._browser_owner_id())
        response = jsonify({"success": True})
        response.delete_cookie(runtime._youtube_browser_sessions.COOKIE_NAME, path='/')
        return response

    @app.route("/api/youtube/browser-session/open-youtube", methods=["POST"])
    def youtube_browser_session_open_youtube():
        if not runtime._logged_in():
            return runtime.error_response("Sign in to connect YouTube Music.", 401)
        # A late command from a stale tab must not drive another sign-in that has
        # since replaced this identity's lease.
        if not runtime._youtube_browser_sessions.authorize(
                runtime._browser_owner_id(), request.cookies.get(runtime._youtube_browser_sessions.COOKIE_NAME)):
            return runtime.error_response("Sign-in session expired.", 403)
        try:
            return jsonify(runtime._youtube_browser_sessions.open_youtube(runtime._browser_owner_id()))
        except Exception:
            return runtime.error_response("Browser window is unavailable.", 503)

    @app.route("/api/youtube/browser-session/capture", methods=["POST"])
    def youtube_browser_session_capture():
        if not runtime._logged_in():
            return runtime.error_response("Sign in to connect YouTube Music.", 401)
        if not runtime._youtube_browser_sessions.authorize(
                runtime._browser_owner_id(), request.cookies.get(runtime._youtube_browser_sessions.COOKIE_NAME)):
            return runtime.error_response("Sign-in session expired.", 403)
        try:
            return jsonify(runtime._youtube_browser_sessions.request_capture(runtime._browser_owner_id())), 202
        except Exception:
            return runtime.error_response("Browser window is unavailable.", 503)

    @app.route("/api/youtube/browser-session/authorize", methods=["GET"])
    def youtube_browser_session_authorize():
        token = request.cookies.get(runtime._youtube_browser_sessions.COOKIE_NAME)
        if not runtime._logged_in() or not runtime._youtube_browser_sessions.authorize(runtime._browser_owner_id(), token):
            return Response(status=401)
        return Response(status=204)

    @app.get("/accounts/<provider>")
    def account_signin_page(provider):
        if not runtime._logged_in():
            return redirect('/login')
        if provider not in ('amazon', 'youtube'):
            abort(404)
        as_token = ''
        return_to = ''
        target_name = ''
        if provider == 'youtube' and request.args.get('as'):
            target = runtime._browser_as_target()
            if target:
                as_token = request.args.get('as')
                return_to = '/admin/users/' + runtime.account_user_id(target) + '/'
                try:
                    target_name = (runtime._multiuser_layer.accounts.get_user(
                        runtime.account_user_id(target)) or {}).get('username') or ''
                except Exception:
                    target_name = ''
        return runtime._no_store(app.make_response(render_template(
            'account_signin.html', provider=provider, asset_v=runtime._STATIC_VERSION,
            as_token=as_token, return_to=return_to, target_name=target_name)))

    @app.post('/api/youtube/browser-session/choose-account')
    def youtube_browser_choose_account():
        if not runtime._logged_in():
            return runtime.error_response('Sign in to connect YouTube Music.', 401)
        if not runtime._youtube_browser_sessions.authorize(
                runtime._browser_owner_id(), request.cookies.get(runtime._youtube_browser_sessions.COOKIE_NAME)):
            return runtime.error_response('Sign-in session expired.', 403)
        try:
            with runtime.BROKER.lock, runtime._youtube_browser_sessions._lock, runtime.browser_scope(runtime._browser_owner_id()):
                return jsonify(runtime._youtube_browser_sessions.controller.call('/interactive/choose-account','POST'))
        except Exception:
            return runtime.error_response('Sign-in browser is not ready.',503)

    @app.route('/api/youtube/browser-session/surface', methods=['GET', 'POST'])
    def youtube_browser_surface():
        if not runtime._logged_in():
            return runtime.error_response('Sign in to connect YouTube Music.', 401)
        if not runtime._youtube_browser_sessions.authorize(
                runtime._browser_owner_id(), request.cookies.get(runtime._youtube_browser_sessions.COOKIE_NAME)):
            return runtime.error_response('Sign-in session expired. Start again.', 403)
        try:
            path='/interactive/frame' if request.method == 'GET' else '/interactive/input'
            with runtime.BROKER.lock, runtime._youtube_browser_sessions._lock, runtime.browser_scope(runtime._browser_owner_id()):
                data=runtime._youtube_browser_sessions.controller.call(path, request.method,
                    payload=request.get_json(silent=True) or {}) if request.method == 'POST' else runtime._youtube_browser_sessions.controller.call(path)
            return runtime._no_store(app.make_response(jsonify(data)))
        except Exception:
            return runtime.error_response('Sign-in browser is not ready. Try again.', 503)


    # Scripted Google sign-in: the user types each answer into Music Box's own
    # form and the sidecar's automation ladder submits it into a headless
    # Chromium. No screenshot surface, no remote keyboard. The sidecar keeps the
    # page open between steps, so the server guards the one browser with a claim
    # that expires when the person stops answering.

    return _browser_owner_id, _browser_profile_key
