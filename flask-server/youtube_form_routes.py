"""YouTube form sign-in, challenges and browser ownership leases."""

from flask import Response
from flask import has_request_context
from flask import jsonify
from flask import request
from urllib.parse import quote
import base64
import re
import threading
import time


def register_youtube_form_routes(app, runtime):
    _YOUTUBE_FORM_BUSY = ('Another sign-in is using the browser right now. '
                          'Try again in a minute.')
    _YOUTUBE_FORM_TTL = 300.0
    _google_form_guard = threading.Lock()
    _google_form_holder = ['']
    _google_form_expires = [0.0]

    def _google_form_claim(identity):
        with _google_form_guard:
            holder, expires = _google_form_holder[0], _google_form_expires[0]
            now = time.monotonic()
            if holder and holder != identity and now < expires:
                return False
            _google_form_holder[0] = identity
            _google_form_expires[0] = now + _YOUTUBE_FORM_TTL
            return True

    def _google_form_renew(identity):
        with _google_form_guard:
            if _google_form_holder[0] == identity:
                _google_form_expires[0] = time.monotonic() + _YOUTUBE_FORM_TTL

    def _google_form_release(identity):
        if has_request_context():
            from browser_coordination import BROKER
            supplied = (request.get_json(silent=True) or {}).get("attempt_id")
            if supplied and BROKER.token and supplied != BROKER.token:
                return
        with _google_form_guard:
            if _google_form_holder[0] == identity:
                _google_form_holder[0] = ''
                _google_form_expires[0] = 0.0

    def _google_form_held_by(identity):
        with _google_form_guard:
            return (_google_form_holder[0] == identity
                    and time.monotonic() < _google_form_expires[0])

    def _youtube_form_sidecar(path, payload=None, method='POST'):
        """One scripted sidecar step. Returns the answer dict, or None when the
        sidecar itself could not be reached."""
        try:
            with runtime.browser_scope(runtime._browser_owner_id(), request.get_json(silent=True).get('attempt_id') if has_request_context() and isinstance(request.get_json(silent=True), dict) else None):
                answer = runtime._youtube_auto_login_controller.call(path, method, payload)
                if isinstance(answer, dict) and answer.get("attempt_id") and has_request_context():
                    request.environ["musicbox.auth_attempt"] = answer["attempt_id"]
                return answer
        except Exception:
            runtime.logger.warning('YouTube form sign-in sidecar call %s failed', path, exc_info=True)
            return None

    def _youtube_form_stop(profile, identity):
        """Release the sidecar browser and this identity's claim on it."""
        if not _google_form_held_by(identity):
            return
        _youtube_form_sidecar('/google/stop', {'profile': profile})
        _google_form_release(identity)


    # The only ways this popup offers to verify.  Google's chooser can also list a
    # passkey or a recovery email; neither can be finished by typing an answer here,
    # so they are deliberately absent.
    _YOUTUBE_VERIFY_METHODS = (
        {'value': 'totp', 'label': 'Authenticator code'},
        {'value': 'phone', 'label': 'Text message code'},
        {'value': 'backup', 'label': 'Backup code'},
    )
    _YOUTUBE_METHOD_VALUES = {method['value'] for method in _YOUTUBE_VERIFY_METHODS}

    def _method_state(message):
        return {'state': 'need_method', 'message': message,
                'options': [dict(method) for method in _YOUTUBE_VERIFY_METHODS]}

    def _masked_phone(value):
        """The sidecar's masked number, re-masked here so only four digits survive.

        Two digits are enough when Google itself only prints the tail ("a code at
        •••50"); showing that tail is what lets the person tell which phone rang.
        """
        digits = re.sub(r'\D', '', str(value or ''))
        return f'•••• {digits[-4:]}' if len(digits) >= 2 else ''

    def _captcha_state(answer):
        answer = answer or {}
        # A step answer nests the picture's shape under ``captcha``; the capture
        # answer carries the same keys at the top because the picture is the answer.
        meta = answer.get('captcha')
        if not isinstance(meta, dict):
            meta = answer
        typed = bool(meta.get('text'))
        message = ('Google wants a security check. Type the characters you see.'
                   if typed else
                   'Google wants a security check. Tap every picture that matches the '
                   'prompt, then choose Verify.')
        return {'state': 'need_captcha', 'message': message, 'text': typed,
                'hint': str(meta.get('hint') or '')[:160]}

    def _youtube_form_map(owner, profile, answer):
        """One sidecar verdict, as the sign-in form's next state."""
        answer = answer or {}
        outcome = answer.get('outcome') or 'unsupported'
        detail = (answer.get('detail') or '').strip()
        if outcome == 'signed_in':
            _google_form_renew(owner)
            return _youtube_form_capture(owner, profile)
        if outcome in ('need_totp', 'need_backup_code', 'bad_code'):
            _google_form_renew(owner)
            return {'state': 'need_code',
                    'kind': 'backup' if outcome == 'need_backup_code' else 'totp',
                    'different': True,
                    'message': ('That code was not accepted. Check it and try again.'
                                if outcome == 'bad_code' else
                                'Enter one of your backup codes.' if outcome == 'need_backup_code'
                                else 'Enter the code from your authenticator app.')}
        if outcome == 'need_phone':
            _google_form_renew(owner)
            phone = _masked_phone(answer.get('phone'))
            return {'state': 'need_code', 'kind': 'phone', 'different': True,
                    'message': (f'Google sent a code to the number ending {phone.split()[-1]}. '
                                'Enter it below.' if phone else
                                'Google sent a code to your phone. Enter it below.')}
        if outcome == 'need_choice':
            _google_form_renew(owner)
            return _method_state('Choose how to verify it is you.')
        if outcome == 'method_unavailable':
            _google_form_renew(owner)
            return _method_state('That way did not work for this account. '
                                 'Choose another.')
        if outcome == 'need_passkey':
            _google_form_renew(owner)
            return _method_state('Google asked for a passkey, which this sign-in cannot '
                                 'answer. Choose a different way to verify.')
        if outcome == 'need_prompt':
            # The browser stays on the waiting page; approving on the phone
            # navigates it, which the poll endpoint then reads.
            _google_form_renew(owner)
            prompt = str(answer.get('prompt') or '').strip()
            devices = str(answer.get('devices') or '').strip()[:160]
            message = (f'Google sent a notification to {devices}. Confirm it there, '
                       'then continue.' if devices else
                       'Google is waiting for you to confirm this sign-in on your phone '
                       'or tablet.')
            if prompt:
                message += f' Tap {prompt} there so the numbers match.'
            return {'state': 'need_prompt', 'different': True, 'message': message}
        if outcome == 'captcha':
            _google_form_renew(owner)
            return _captcha_state(answer)
        if outcome == 'browser_in_use':
            _google_form_release(owner)
            return {'state': 'busy', 'message': _YOUTUBE_FORM_BUSY}
        _youtube_form_stop(profile, owner)
        runtime.logger.info('YouTube form sign-in stopped at %s: %s', outcome, detail)
        return {'state': 'error', 'message': runtime.youtube_auto_login.describe_outcome(outcome)}

    def _youtube_form_follow(owner, profile, answer, steps, auto=2):
        """Answer the pages the server can answer itself, then report the first
        one only a person can.

        ``steps`` is the ordered list of scripted answers this request carries
        (start carries the address and the password; later steps carry none).
        ``auto`` bounds the consent hops, which are always ours to click.  The
        verification chooser is deliberately *not* hopped: which way to prove the
        account is the person's decision, not the sequence's."""
        while True:
            outcome = (answer or {}).get('outcome') or 'unsupported'
            if outcome == 'consent' and auto > 0:
                auto -= 1
                answer = _youtube_form_sidecar('/google/consent', {'profile': profile})
                if answer is None:
                    _youtube_form_stop(profile, owner)
                    return {'state': 'error',
                            'message': 'The automatic sign-in stopped responding. Try again in a moment.'}
                continue
            matched = next((index for index, step in enumerate(steps)
                            if step['expect'] == outcome), None)
            if matched is None:
                break
            step = steps.pop(matched)
            answer = _youtube_form_sidecar(step['path'], dict(step['payload'], profile=profile))
            if answer is None:
                _youtube_form_stop(profile, owner)
                return {'state': 'error',
                        'message': 'The automatic sign-in stopped responding. Try again in a moment.'}
        return _youtube_form_map(owner, profile, answer)


    _CAPTURE_FAILURES = {
        'signed_out': 'The sign-in finished, but YouTube Music stayed signed out. '
                      'Try again.',
        'timeout': 'The sign-in finished, but YouTube Music did not finish loading. '
                   'Try again.',
        'not_signed_in': 'The sign-in browser closed before the session could be saved. '
                         'Try again.',
        'cancelled': 'The sign-in was cancelled before the session could be saved.',
    }

    def _youtube_form_capture(owner, profile):
        """Turn the signed-in browser into this identity's saved session."""
        answer = _youtube_form_sidecar('/google/capture', {'profile': profile}) or {}
        if answer.get('outcome') != 'captured':
            outcome = answer.get('outcome') or 'timeout'
            if outcome == 'captcha':
                # The browser is still on the check, so the person can clear it and
                # the capture can be tried again without repeating the password.
                _google_form_renew(owner)
                return _captcha_state(answer)
            _youtube_form_stop(profile, owner)
            runtime.logger.warning('YouTube form sign-in could not be saved: %s at %s (%s)',
                           outcome, answer.get('url') or '', answer.get('detail') or '')
            return {'state': 'error',
                    'message': _CAPTURE_FAILURES.get(
                        outcome,
                        'Signed in, but the YouTube Music session could not be saved. '
                        'Try again.')}
        try:
            runtime._promote_youtube_browser_headers(answer.get('headers'), owner)
        except Exception as exc:
            runtime.logger.warning('YouTube form sign-in could not be saved: %s', exc, exc_info=True)
            _youtube_form_stop(profile, owner)
            return {'state': 'error',
                    'message': 'Signed in, but the YouTube Music session could not be saved. '
                               'Try again.'}
        cookies = answer.get('cookies') or ''
        if cookies:
            try:
                runtime._write_cookie_jar(cookies, runtime._download_cookie_path(owner))
            except Exception:
                # The headers are the credential; a jar that cannot be written only
                # costs the download path its authenticated formats.
                runtime.logger.warning('YouTube form sign-in could not save download cookies', exc_info=True)
        runtime._invalidate_youtube_auth_caches(owner)
        runtime._youtube_browser_sessions.mark_connected(owner)
        _youtube_form_stop(profile, owner)
        runtime.logger.info('YouTube Music form sign-in completed for %s', owner)
        return {'state': 'connected'}

    def _fenced_browser_capture(operation):
        def capture(owner, profile):
            expected = request.environ.get('musicbox.auth_attempt') or (request.get_json(silent=True) or {}).get('attempt_id')
            with runtime.BROKER.lock:
                if runtime.BROKER.owner != owner or not expected or runtime.BROKER.token != expected:
                    return {'state':'error', 'message':'This sign-in was replaced. Start again.'}
                return operation(owner, profile)
        return capture


    _youtube_form_capture = _fenced_browser_capture(_youtube_form_capture)

    def _youtube_form_guard_busy(owner):
        """True when the one scripted browser belongs to someone else right now."""
        if _google_form_held_by(owner):
            return ''
        if not _google_form_claim(owner):
            return _YOUTUBE_FORM_BUSY
        if getattr(runtime._youtube_server_login, '_run_lock', None).locked():
            _google_form_release(owner)
            return 'The server is renewing its own YouTube session. Try again in a minute.'
        return ''

    @app.after_request
    def _provider_attempt_response(response):
        attempt = request.environ.get('musicbox.auth_attempt')
        if attempt and response.is_json:
            data = response.get_json()
            if isinstance(data, dict) and 'state' in data:
                response.set_data(app.json.dumps(dict(data, attempt_id=attempt)))
        return response

    @app.post('/api/youtube/browser-session/form/start')
    def youtube_form_signin_start():
        if not runtime._logged_in():
            return runtime.error_response('Sign in to connect YouTube Music.', 401)
        body = request.get_json(silent=True) or {}
        email = str(body.get('email') or '').strip()
        password = str(body.get('password') or '')
        if not email or not password:
            return runtime.error_response('Enter your Google account email and password.', 400)
        owner = runtime._browser_owner_id()
        busy = _youtube_form_guard_busy(owner)
        if busy:
            return jsonify({'state': 'busy', 'message': busy}), 409
        profile = runtime._browser_profile_key()
        answer = _youtube_form_sidecar('/google/start', {'profile': profile, 'email': email})
        if answer is None:
            _google_form_release(owner)
            return runtime.error_response(
                'The automatic sign-in could not start. Try again in a moment.', 503)
        steps = [
            {'expect': 'need_identifier', 'path': '/google/identifier',
             'payload': {'email': email}},
            {'expect': 'need_password', 'path': '/google/password',
             'payload': {'password': password}},
        ]
        return jsonify(_youtube_form_follow(owner, profile, answer, steps))

    @app.post('/api/youtube/browser-session/form/code')
    def youtube_form_signin_code():
        if not runtime._logged_in():
            return runtime.error_response('Sign in to continue.', 401)
        body = request.get_json(silent=True) or {}
        code = str(body.get('code') or '').strip()
        if not 4 <= len(code) <= 16 or not re.fullmatch(r'[A-Za-z0-9-]+', code):
            return runtime.error_response('Enter the code exactly as your app shows it.', 400)
        owner = runtime._browser_owner_id()
        attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
        if not isinstance(attempt, str) or not attempt:
            return runtime.error_response("Sign-in attempt required. Start again.", 409)
        if not _google_form_held_by(owner):
            return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
        profile = runtime._browser_profile_key()
        answer = _youtube_form_sidecar('/google/code', {'profile': profile, 'code': code})
        if answer is None:
            _youtube_form_stop(profile, owner)
            return runtime.error_response(
                'The automatic sign-in stopped responding. Try again in a moment.', 503)
        return jsonify(_youtube_form_follow(owner, profile, answer, []))

    @app.post('/api/youtube/browser-session/form/methods')
    def youtube_form_signin_methods():
        """Open the full chooser, then let the person pick one of the three ways."""
        if not runtime._logged_in():
            return runtime.error_response('Sign in to continue.', 401)
        owner = runtime._browser_owner_id()
        attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
        if not isinstance(attempt, str) or not attempt:
            return runtime.error_response("Sign-in attempt required. Start again.", 409)
        if not _google_form_held_by(owner):
            return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
        profile = runtime._browser_profile_key()
        answer = _youtube_form_sidecar('/google/methods', {'profile': profile})
        if answer is None:
            _youtube_form_stop(profile, owner)
            return runtime.error_response(
                'The automatic sign-in stopped responding. Try again in a moment.', 503)
        return jsonify(_youtube_form_follow(owner, profile, answer, []))

    @app.post('/api/youtube/browser-session/form/method')
    def youtube_form_signin_method():
        if not runtime._logged_in():
            return runtime.error_response('Sign in to continue.', 401)
        body = request.get_json(silent=True) or {}
        method = str(body.get('method') or '').strip()
        if method not in _YOUTUBE_METHOD_VALUES:
            return runtime.error_response('Choose one of the verification methods.', 400)
        owner = runtime._browser_owner_id()
        attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
        if not isinstance(attempt, str) or not attempt:
            return runtime.error_response("Sign-in attempt required. Start again.", 409)
        if not _google_form_held_by(owner):
            return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
        profile = runtime._browser_profile_key()
        answer = _youtube_form_sidecar(
            '/google/method', {'profile': profile, 'method': method})
        if answer is None:
            _youtube_form_stop(profile, owner)
            return runtime.error_response(
                'The automatic sign-in stopped responding. Try again in a moment.', 503)
        return jsonify(_youtube_form_follow(owner, profile, answer, []))

    @app.get('/api/youtube/browser-session/form/captcha')
    def youtube_form_captcha():
        """The security-check picture for this identity's sign-in, same-origin.

        Served as a picture rather than JSON so the page's strict ``img-src 'self'``
        policy keeps working and the capture never has to travel inside an answer.
        """
        if not runtime._logged_in():
            return runtime.error_response('Sign in to continue.', 401)
        owner = runtime._browser_owner_id()
        attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
        if not isinstance(attempt, str) or not attempt:
            return runtime.error_response("Sign-in attempt required. Start again.", 409)
        if not _google_form_held_by(owner):
            return runtime.error_response('This sign-in has ended. Start again.', 409)
        answer = _youtube_form_sidecar(
            '/google/captcha?profile=' + quote(runtime._browser_profile_key()), None, method='GET')
        image = (answer or {}).get('image') or ''
        if not image:
            return runtime.error_response('No security check is waiting.', 404)
        try:
            picture = base64.b64decode(image, validate=True)
        except (ValueError, TypeError):
            return runtime.error_response('The security check could not be shown.', 503)
        return runtime._no_store(Response(picture, content_type='image/jpeg',
                                  headers={'Cache-Control': 'no-store'}))

    @app.post('/api/youtube/browser-session/form/captcha')
    def youtube_form_captcha_answer():
        if not runtime._logged_in():
            return runtime.error_response('Sign in to continue.', 401)
        body = request.get_json(silent=True) or {}
        text = str(body.get('text') or '').strip()
        points = body.get('points') or []
        if text and len(text) > 120:
            return runtime.error_response('That answer is too long.', 400)
        if text and points:
            return runtime.error_response('Answer the security check one way only.', 400)
        if points:
            if not isinstance(points, list) or not 1 <= len(points) <= 20:
                return runtime.error_response('Choose the pictures the check asks for.', 400)
            for point in points:
                if (not isinstance(point, list) or len(point) != 2
                        or not all(isinstance(value, (int, float))
                                   and not isinstance(value, bool) and 0 <= value <= 1
                                   for value in point)):
                    return runtime.error_response('Choose the pictures the check asks for.', 400)
        if not text and not points:
            return runtime.error_response('Answer the security check.', 400)
        owner = runtime._browser_owner_id()
        attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
        if not isinstance(attempt, str) or not attempt:
            return runtime.error_response("Sign-in attempt required. Start again.", 409)
        if not _google_form_held_by(owner):
            return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
        profile = runtime._browser_profile_key()
        answer = _youtube_form_sidecar(
            '/google/captcha', {'profile': profile, 'text': text, 'points': points})
        if answer is None:
            _youtube_form_stop(profile, owner)
            return runtime.error_response(
                'The automatic sign-in stopped responding. Try again in a moment.', 503)
        return jsonify(_youtube_form_follow(owner, profile, answer, []))

    @app.post('/api/youtube/browser-session/form/poll')
    def youtube_form_signin_poll():
        """Read the waiting page again after an out-of-band answer (phone prompt)."""
        if not runtime._logged_in():
            return runtime.error_response('Sign in to continue.', 401)
        owner = runtime._browser_owner_id()
        attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
        if not isinstance(attempt, str) or not attempt:
            return runtime.error_response("Sign-in attempt required. Start again.", 409)
        if not _google_form_held_by(owner):
            return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
        profile = runtime._browser_profile_key()
        answer = _youtube_form_sidecar('/google/state', None, method='GET')
        if answer is None:
            _youtube_form_stop(profile, owner)
            return runtime.error_response(
                'The automatic sign-in stopped responding. Try again in a moment.', 503)
        if (answer.get('outcome') or 'idle') == 'idle':
            _youtube_form_stop(profile, owner)
            return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'})
        return jsonify(_youtube_form_follow(owner, profile, answer, []))

    @app.post('/api/youtube/browser-session/form/stop')
    def youtube_form_signin_stop():
        if not runtime._logged_in():
            return runtime.error_response('Sign in to cancel.', 401)
        owner = runtime._browser_owner_id()
        if not (request.get_json(silent=True) or {}).get("attempt_id"):
            return runtime.error_response("Sign-in attempt required.", 409)
        _youtube_form_stop(runtime._browser_profile_key(), owner)
        return jsonify({'success': True})
