"""Amazon device authentication, proxy and form sign-in."""

from flask import Response
from flask import jsonify
from flask import request
from flask import session
import hmac
import os


def register_amazon_routes(app, runtime):
    @app.route("/alexa/status/", methods=["GET"])
    def alexa_status():
        return jsonify(runtime.alexa_remote.remote.status())

    @app.route("/alexa/init/", methods=["GET"])
    def alexa_init():
        """Combined startup endpoint: returns auth status + device list + now-playing
        in one round-trip so the page can render instantly on load."""
        if not runtime._alexa_access_enabled():
            return jsonify(alexa_access_enabled=False, devices=[], now_playing=None)
        status = runtime.alexa_remote.remote.status()
        result = {'alexa_access_enabled': True, 'status': status, 'devices': [], 'now_playing': None}
        if status.get('logged_in'):
            devices, _ = runtime.alexa_remote.remote.devices(refresh=False)
            result['devices'] = devices
            # If a serial is provided, include now-playing for that device
            serial = request.args.get('serial') or (devices[0]['serial'] if devices else None)
            if serial:
                with runtime._np_lock:
                    result['now_playing'] = runtime._np_snapshot(serial)
                result['serial'] = serial
        else:
            retained = runtime._active_logged_out_echo()
            if retained:
                result['devices'] = [retained]
                result['serial'] = retained['serial']
                with runtime._np_lock:
                    result['now_playing'] = runtime._np_snapshot(retained['serial'])
        return jsonify(result)

    @app.get('/alexa/proxy_authorize/')
    def alexa_proxy_authorize():
        # Caddy copies this credential internally; only the active account may enter.
        if not runtime._logged_in() or not runtime._alexa_access_enabled():
            return runtime._no_store(Response(status=401))
        credential = runtime.alexa_remote.remote.proxy_authorization()
        if not credential:
            return runtime._no_store(Response(status=403))
        response = Response(status=204)
        response.headers['X-MusicBox-Proxy-Authorization'] = credential
        return runtime._no_store(response)

    @app.route("/alexa/proxy_login/", methods=["POST"])
    def alexa_proxy_login():
        """Start the interactive proxy login; returns the URL for the user to open.
        Credentials come from the request body, are used only to seed the proxy
        login, and are never stored server-side."""
        body = request.get_json(silent=True) or {}
        # str(): a non-string JSON value would 500 on .strip() / break AlexaLogin.
        email = str(body.get("email") or "").strip()
        password = str(body.get("password") or "")
        if not email or not password:
            return runtime.error_response('Enter your Amazon email or mobile number and password.', 400)
        proxy_base_url = None
        # Direct local development exposes AlexaProxy itself on 127.0.0.1:5001.
        # In Docker Compose that port is private and Caddy publishes the proxy at
        # /alexa/proxy/ on the normal site origin, even when Host is localhost.
        behind_caddy = os.environ.get("ALEXA_PROXY_BEHIND_CADDY") == "1"
        if runtime._is_local_host(request.host) and not behind_caddy:
            proxy_port = os.environ.get("ALEXA_PROXY_PORT", "5001")
            proxy_base_url = f"http://127.0.0.1:{proxy_port}/alexa/proxy/"
        if not runtime._logged_in():
            return runtime.error_response('Owner session required.', 401)
        remote = runtime.alexa_remote.remote
        if callable(getattr(remote, 'set_proxy_authorizer', None)):
            # Capture the concrete account instance: background proxy threads have no
            # request identity and must never resolve the owner's remote by default.
            instance = runtime.alexa_remote._remote_registry.state_for(runtime._current_identity())
            instance.set_proxy_authorizer(lambda cookie, attempt: runtime._authorize_amazon_proxy(cookie, attempt, instance))
        url, error = runtime.alexa_remote.remote.proxy_start_url(
            email, password, base_url=proxy_base_url, owner_sid=session.get('sid')
        )
        if error:
            # Every account signs into its own Amazon session now, so re-logging in
            # only ever replaces the caller's session. The single thing still shared
            # is the login proxy's port: a concurrent login is refused, not queued.
            status_code = 409 if error == runtime.alexa_remote.PROXY_PORT_BUSY else 502
            return runtime.error_response(error, status_code)
        return jsonify({'login_url': url,
                        'attempt_id': getattr(runtime.alexa_remote.remote, '_proxy_attempt_id', None)})

    @app.post('/alexa/proxy_cancel/')
    def alexa_proxy_cancel():
        if not runtime._logged_in():
            return runtime.error_response('Sign in to cancel the login attempt.', 401)
        body = request.get_json(silent=True) or {}
        cancelled = runtime.alexa_remote.remote.proxy_cancel(body.get('attempt_id'))
        return jsonify({'cancelled': bool(cancelled)})

    @app.route("/alexa/proxy_check/", methods=["GET"])
    def alexa_proxy_check():
        """Poll whether the browser has finished the proxy login."""
        return jsonify(runtime.alexa_remote.remote.proxy_check())

    @app.route("/alexa/amazon_signout/", methods=["POST"])
    def alexa_amazon_signout():
        """Sign out of Amazon account."""
        runtime.alexa_remote.remote.logout()
        return jsonify({"success": True})


    # Scripted Amazon sign-in: the user types each answer into Music Box's own
    # form and alexapy submits it in the background. No mirrored Amazon pages,
    # no embedded browser; the login state machine lives in AlexaRemote.
    @app.route("/alexa/form_login/", methods=["POST"])
    def alexa_form_login():
        if not runtime._logged_in():
            return runtime.error_response("Sign in to connect Amazon.", 401)
        body = request.get_json(silent=True) or {}
        email = str(body.get("email") or "").strip()
        password = str(body.get("password") or "")
        if not email or not password:
            return runtime.error_response("Enter your Amazon email or mobile number and password.", 400)
        return jsonify(runtime.alexa_remote.remote.form_login(email, password))


    _FORM_LOGIN_ANSWERS = ("securitycode", "verificationcode", "captcha",
                           "claimsoption", "authselectoption", "poll")

    @app.route("/alexa/form_login/step/", methods=["POST"])
    def alexa_form_login_step():
        if not runtime._logged_in():
            return runtime.error_response("Sign in to continue.", 401)
        body = request.get_json(silent=True) or {}
        expected = getattr(runtime.alexa_remote.remote, "_form_attempt_id", None)
        if not expected or not hmac.compare_digest(str(body.get("attempt_id") or ""), str(expected)):
            return runtime.error_response("This sign-in was replaced. Start again.", 409)
        kind = str(body.get("kind") or "")
        value = str(body.get("value") or "").strip()
        if kind not in _FORM_LOGIN_ANSWERS:
            return runtime.error_response("Amazon is not asking for that answer.", 400)
        if kind != "poll" and not value:
            return runtime.error_response("Enter the answer Amazon is waiting for.", 400)
        return jsonify(runtime.alexa_remote.remote.form_login_step(kind, value, attempt_id=expected))

    @app.route("/alexa/form_login/cancel/", methods=["POST"])
    def alexa_form_login_cancel():
        body = request.get_json(silent=True) or {}
        expected = getattr(runtime.alexa_remote.remote, "_form_attempt_id", None)
        if not expected or not hmac.compare_digest(str(body.get("attempt_id") or ""), str(expected)):
            return runtime.error_response("This sign-in was replaced. Start again.", 409)
        if not runtime._logged_in():
            return runtime.error_response("Sign in to cancel the login attempt.", 401)
        if not runtime.alexa_remote.remote.form_login_cancel(attempt_id=expected):
            return runtime.error_response("This sign-in was replaced. Start again.", 409)
        return jsonify({"cancelled": True})

    @app.route("/alexa/form_login/captcha/", methods=["GET"])
    def alexa_form_login_captcha():
        """The captcha picture for this identity's scripted login, if one is waiting.

        Served same-origin instead of as a data URL so a strict img-src policy
        cannot break the flow, and so the picture never travels inside JSON."""
        if not runtime._logged_in():
            return runtime.error_response("Sign in to continue.", 401)
        captcha = runtime.alexa_remote.remote.form_login_captcha()
        if captcha is None:
            return runtime.error_response("No captcha is waiting. Start again.", 404)
        content_type, data = captcha
        return runtime._no_store(Response(data, content_type=content_type,
                                  headers={"Cache-Control": "no-store"}))

    return alexa_proxy_login
