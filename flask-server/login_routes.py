"""Account login, second factor challenges and logout."""

from flask import jsonify
from flask import redirect
from flask import render_template
from flask import request
from flask import session
import hmac
import secrets


def register_login_routes(app, runtime):
    @app.route("/login/", methods=["GET", "POST"])
    def login():
        if request.content_length and request.content_length > 32768:
            return runtime.error_response("Sign-in request is too large.", 413)
        if not runtime._remote_login_enabled() and runtime._multiuser_layer is None:
            # No credentials configured; fall back to the key-in-URL scheme.
            return redirect('/remote/')
        if request.method == "GET":
            if runtime._logged_in():
                return redirect(runtime._safe_spa_target(request.args.get('next')))
            signup_open, forgot_url = runtime._login_door_links()
            # `totp` is deliberately not passed any more: which accounts need a code is
            # a per-account fact the page cannot know before the password is typed, so
            # step two is always in the document and revealed by the response.
            return runtime._no_store(app.make_response(render_template(
                "login.html", asset_v=runtime._STATIC_VERSION,
                email_changed=request.args.get('email_changed') == '1',
                next_target=runtime._safe_spa_target(request.args.get('next')),
                signup_open=signup_open, forgot_url=forgot_url, otp_available=runtime._multiuser_layer is not None,
                initial_username=(session.get('mu_ss_pending_verify') or ['', ''])[1],
                otp_start=request.args.get('otp') == '1', code_ready=request.args.get('code') == '1')))

        if request.method == "POST" and not request.is_json:
            return runtime.error_response("JSON sign-in required.", 415)
        body = request.get_json(silent=True) or request.form

        # Email sign-in uses the existing single-use magic credential storage, with
        # encrypted numeric codes rather than administrator sign-in URLs.
        if body.get("step") in {"send_otp", "email_otp"}:
            layer = runtime._multiuser_layer
            if layer is None:
                return runtime.error_response('Email sign-in is unavailable.', 404)
            from multiuser import emails
            identifier = str(body.get("username") or "").strip()[:254]
            ip = runtime._client_ip()
            user_agent = request.headers.get('User-Agent', '')[:400]
            sending = body.get("step") == "send_otp"
            user = (layer.accounts.find_user_by_email(identifier) if '@' in identifier
                    else layer.accounts.get_user_by_username(identifier))
            # Canonicalize aliases: username and email share one account budget.
            account_key = (user or {}).get('id') or runtime._netids().identifier_bucket(identifier)
            for scope, key, limit, window in (
                ('otp-send-ip' if sending else 'otp-check-ip', runtime._netids().ip_bucket(ip), 30, 600),
                ('otp-send-account' if sending else 'otp-check-account', account_key,
                 5 if sending else layer.config.login_max_attempts, 600),
            ):
                allowed, retry = layer.rate_limiter.allow(scope, key, limit, window)
                if not allowed:
                    response, status = runtime.error_response(f'Too many attempts. Try again in {retry}s.', 429)
                    response.headers['Retry-After'] = str(max(1, retry))
                    return response, status
            if sending:
                if not user:
                    return runtime.error_response('No account exists with that email or username.', 404)
                if user.get('status') != 'active':
                    return runtime.error_response('This account is not active. Contact an administrator.', 403)
                if not user.get('email'):
                    return runtime.error_response('This account has no email address. Sign in with your password.', 422)
                # The cooldown is server-enforced even across tabs and aliases.
                allowed, retry = layer.rate_limiter.allow('otp-send-cooldown', account_key, 1, 60)
                if not allowed:
                    response, status = runtime.error_response(f'Wait {retry}s before requesting another code.', 429)
                    response.headers['Retry-After'] = str(max(1, retry))
                    return response, status
                code = layer.accounts.create_email_code(user['id'], 'magic', user['email'], ip, user_agent)
                delivery = emails.send_code_email(layer, user, 'magic', code, where='the Music Box sign-in page',
                                                  ip=ip, user_agent=user_agent)
                if delivery.status != 'sent':
                    response, status = runtime.error_response('The email could not be sent. Try again later or sign in with your password.', 503)
                    response.headers['Retry-After'] = '60'
                    return response, status
                return jsonify(ok=True, retry_after=60, message='A six-digit code was sent to your email.')
            proof = (layer.accounts.consume_email_code(user['id'], 'magic', str(body.get('code') or ''))
                     if user and user.get('status') == 'active' else None)
            if (not proof and user and user.get('status') == 'active'
                    and not user.get('email_verified') and not user.get('pending_email')):
                # A signup verification code proves the same current mailbox. Pending
                # email-change codes must never become login credentials.
                proof = layer.accounts.consume_email_code(user['id'], 'verify', str(body.get('code') or ''))
            if not proof:
                return runtime.error_response('Invalid or expired code. Request a new code and try again.', 401)
            # Mailbox possession also completes initial address verification. Pending
            # address changes remain bound to their separate verification purpose.
            if not user.get('email_verified'):
                layer.accounts.mark_email_verified(user, user['id'], ip=ip, user_agent=user_agent, method='email_otp')
            user = layer.accounts.get_user(user['id'])
            if not user or user.get('status') != 'active':
                return runtime.error_response('This account cannot sign in.', 401)
            if layer.accounts.totp_is_enabled(user):
                store, bind = runtime._pending_2fa_door()
                token = store.issue({'kind': 'account', 'uid': user['id'],
                                     'security_version': user['security_version'],
                                     'next': runtime._safe_spa_target(body.get('next'))}, bind)
                return jsonify(ok=True, totp_required=True, token=token)
            raw_sid = runtime.create_browser_session(layer.accounts, user, ip=ip, user_agent=user_agent)
            runtime.complete_login(layer, user, ip)
            runtime.replace_identity()
            session['mu_sid'] = raw_sid
            session['mu_user_id'] = user['id']
            session['sid'] = runtime._session_open()
            session.permanent = True
            return jsonify(ok=True, next=runtime._safe_spa_target(body.get('next')))

        # Step 2: a password-verified session submitting its 2FA code.
        if body.get("step") == "totp":
            store, bind = runtime._pending_2fa_door()
            # consume() pops: a replay, a second tab, and a wrong code all land on
            # None, which is why there is no code-retry oracle here.
            pending = store.consume(str(body.get("token") or ""), bind)
            if not pending:
                return runtime.error_response('login timed out, start again', 401)
            # JSON numbers lose leading zeroes; restore exactly six digits while
            # leaving booleans, fractions and out-of-range values invalid.
            raw_code = body.get("code")
            code = (f"{raw_code:06d}" if type(raw_code) is int and 0 <= raw_code <= 999999
                    else str(raw_code or "").strip())
            if pending.get('kind') == 'account':
                layer = runtime._multiuser_layer
                uid = str(pending.get('uid') or '')
                if layer is None:
                    return runtime.error_response('login timed out, start again', 401)
                if pending.get('security_version') != layer.accounts.security_version(uid):
                    return runtime.error_response('login changed, start again', 401)
                if not layer.accounts.verify_totp_code(uid, code):
                    return runtime.error_response('invalid authentication code', 401)
                # Re-read the account: it could have been disabled, deleted, or had
                # its second factor turned off between the two steps.
                user = layer.accounts.get_user(uid)
                if (not user or user.get('status') != 'active'
                        or not layer.accounts.totp_is_enabled(user)):
                    return runtime.error_response('login timed out, start again', 401)
                raw_sid = runtime.create_browser_session(layer.accounts,
                    user, ip=runtime._client_ip(),
                    user_agent=request.headers.get('User-Agent', '')[:400])
                runtime.complete_login(layer, user, runtime._client_ip())
                runtime.replace_identity()
                session['mu_sid'] = raw_sid
                session['mu_user_id'] = user['id']
                session['sid'] = runtime._session_open()
                session.permanent = True
                return jsonify({'ok': True, 'next': pending.get('next') or '/home'})
            if pending.get('user') != runtime.REMOTE_USER:
                return runtime.error_response('login timed out, start again', 401)
            if not runtime._totp_verify(code):
                return runtime.error_response('invalid authentication code', 401)
            runtime.replace_identity()
            session['remote_user'] = runtime.REMOTE_USER
            session['sid'] = runtime._session_open()
            session.permanent = True
            return jsonify({'ok': True, 'next': pending.get('next') or '/home'})

        # Step 1: verify username + password. Coerce to str: a JSON body can send
        # a non-string (number/bool/null) for either field, and compare_digest
        # raises TypeError on mismatched types instead of just failing the check.
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        # Multi-user accounts sign in through the same door as the legacy owner.
        if runtime._multiuser_layer is not None and username:
            layer = runtime._multiuser_layer
            netids = runtime._netids()
            ip = runtime._client_ip()
            user_agent = request.headers.get('User-Agent', '')[:400]
            # Two budgets, byte-identical to the administrator door's scope strings:
            # one attacker does not get a fresh allowance per way into the same
            # password, and a successful sign-in clears both.
            account_key = netids.identifier_bucket(username)
            ip_key = netids.ip_bucket(ip)
            account_allowed, account_retry = layer.rate_limiter.allow(
                "login-account", account_key,
                layer.config.login_max_attempts, layer.config.login_window_seconds)
            ip_allowed, ip_retry = layer.rate_limiter.allow(
                "login-ip", ip_key,
                layer.config.login_max_attempts * 10, layer.config.login_window_seconds)
            if not account_allowed or not ip_allowed:
                retry = max(account_retry, ip_retry, 1)
                layer.accounts.audit(
                    None, 'login_rate_limited', None,
                    {'retry_after': retry, 'attempted': username[:120]}, ip, user_agent)
                response, status = runtime.error_response(
                    f'too many sign-in attempts, try again in {retry}s', 429,
                    code='rate_limited', retryable=True)
                response.status_code = status
                response.headers['Retry-After'] = str(retry)
                return response
            mu_user, mu_error = layer.accounts.authenticate(
                username, password, ip=ip, user_agent=user_agent)
            if mu_user is not None:
                if layer.accounts.totp_is_enabled(mu_user):
                    # The password alone no longer buys a session: hold the verified
                    # identity for a few minutes under a token bound to this browser.
                    store, bind = runtime._pending_2fa_door()
                    pending_token = store.issue({
                        'kind': 'account', 'uid': mu_user['id'],
                        'security_version': mu_user['security_version'],
                        'next': runtime._safe_spa_target(body.get('next')),
                    }, bind)
                    return jsonify({'ok': True, 'totp_required': True, 'token': pending_token})
                raw_sid = runtime.create_browser_session(layer.accounts,
                    mu_user, ip=ip, user_agent=user_agent)
                runtime.complete_login(layer, mu_user, ip)
                runtime.replace_identity()
                session['mu_sid'] = raw_sid
                session['mu_user_id'] = mu_user['id']
                session['sid'] = runtime._session_open()
                session.permanent = True
                return jsonify({'ok': True, 'next': runtime._safe_spa_target(body.get('next'))})
            # A named failure (locked, inactive, unverified) is real feedback;
            # the generic invalid-credentials reply may still be the legacy owner,
            # so fall through to the REMOTE_USER comparison in that case.
            if mu_error and mu_error != "Invalid username or password.":
                return runtime.error_response(mu_error, 401)
        if not (runtime._remote_login_enabled() and hmac.compare_digest(username, runtime.REMOTE_USER) and hmac.compare_digest(password, runtime.REMOTE_PASSWORD)):
            return runtime.error_response('invalid username or password', 401)
        if runtime._totp_enabled():
            # Hold the verified identity briefly while the browser collects the code.
            store, bind = runtime._pending_2fa_door()
            token = store.issue({
                'kind': 'owner', 'user': runtime.REMOTE_USER,
                'next': runtime._safe_spa_target(body.get('next')),
            }, bind)
            return jsonify({'ok': True, 'totp_required': True, 'token': token})
        runtime.replace_identity()
        session['remote_user'] = runtime.REMOTE_USER
        session['sid'] = runtime._session_open()
        session.permanent = True
        return jsonify({'ok': True, 'next': runtime._safe_spa_target(body.get('next'))})

    @app.route("/logout/", methods=["POST", "GET"])
    def logout():
        if request.method in ('GET', 'HEAD'):
            if not (runtime._logged_in() or runtime._jam_guest()):
                return redirect('/login/')
            token = session.get('logout_csrf') or secrets.token_urlsafe(32)
            session['logout_csrf'] = token
            return runtime._no_store(app.make_response(render_template('logout.html', logout_csrf=token)))
        if not request.is_json:
            supplied = request.form.get('_csrf', '')
            tokens = (session.get('logout_csrf'), session.get('mu_ss_csrf'))
            if not any(token and hmac.compare_digest(supplied.encode(), token.encode()) for token in tokens):
                return runtime.error_response('Invalid logout request.', 403)
        # Revoke the sid server-side so every copy of this cookie dies now, not at
        # its 30-day expiry. "everywhere" kills all sessions on all devices; it is
        # accepted only from a JSON body (a cross-site form can't send one without
        # failing CORS preflight) and only from a currently-valid session.
        body = request.get_json(silent=True) or {}
        mu_user = runtime._mu_web_identity()
        legacy_logged_in = mu_user is None and runtime._logged_in()
        if (mu_user is not None or legacy_logged_in) and (runtime._jam_membership() or runtime._jam_active_token(runtime._jam_identity_id())):
            runtime._jam_detach_account_output()
        if mu_user is not None:
            # An account logout must not disturb the owner's Jam or YouTube
            # browser session — it closes this account's own jam and session only.
            runtime._jam_close_all(runtime._jam_identity_id())
            try:
                accounts = runtime._multiuser_layer.accounts
                if body.get('everywhere'):
                    accounts.revoke_all_sessions(mu_user, mu_user['id'])
                else:
                    web_session, _ = accounts.validate_session(session.get('mu_sid'))
                    if web_session:
                        accounts.revoke_session(web_session['sid_hash'])
            except Exception:
                runtime.logger.exception('multiuser session revoke failed at logout')
                return runtime.error_response('Could not sign out. Try again.', 503)
            # Only the capture window closes; the account's stored YouTube session
            # stays, so signing out of the web remote is not a forced re-login.
            runtime._youtube_browser_sessions.revoke(runtime._current_identity())
        elif legacy_logged_in:
            runtime._jam_close_all()
            runtime._youtube_browser_sessions.revoke(runtime._current_identity())
        if body.get('everywhere') and legacy_logged_in:
            runtime._sessions_close_all()
        elif session.get('sid'):
            runtime._session_close(session['sid'])
        # Clear the whole session (not just remote_user) so nothing — pending 2FA
        # state included — survives a sign-out.
        runtime._jam_members.leave(session.get('jam_member'))
        session.clear()
        if not request.is_json:
            return redirect('/login/', code=303)
        return jsonify({'ok': True})

    return login
