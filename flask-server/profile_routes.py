"""Credential health and account profile status."""

from flask import jsonify
from flask import request
import os


def register_profile_routes(app, runtime):
    def _configure_cookie_probe(command):
        runtime.Supporting.add_ytdlp_js_runtime(command)
        runtime.Supporting.add_ytdlp_pot_provider(command)

    @app.route("/api/youtube/download-cookies/status", methods=["GET"])
    def download_cookie_status():
        """Diagnostic for the one server jar; administrators only.

        Replacing that jar is the download account's job (see the admin YouTube
        page), so the player no longer offers an upload door at all."""
        if not runtime._admin_logged_in():
            return runtime.error_response('Administrator access required.', 401)
        try:
            result = runtime.download_cookies.status(runtime.Supporting.get_ytdlp_cookies_file(), _configure_cookie_probe,
                                            force=request.args.get('refresh') == '1')
        except runtime.download_cookies.ProbeBusy as exc:
            return runtime.error_response('A cookie check is already running. Try again shortly.', 429)
        return jsonify(result)

    @app.route("/api/profile_status/", methods=["GET"])
    def profile_status():
        """Auth statuses for the *caller's* account: Amazon, YouTube headers, cookies.

        Every YouTube figure describes this identity, so one account's "Not connected"
        is genuinely its own and not the owner's session leaking through the UI."""
        identity = runtime._current_identity()
        # Amazon
        alexa_enabled = runtime._alexa_access_enabled()
        amazon_status = runtime.alexa_remote.remote.status() if alexa_enabled else {}
        amazon_connected = bool(amazon_status.get("logged_in"))
        amazon_debug = f"logged_in={amazon_connected}, error={amazon_status.get('login_error')}"

        # YouTube Auth
        yt_home = runtime._get_ytmusic_home(identity)
        auth_type_str = str(getattr(yt_home, 'auth_type', 'UNAUTHORIZED'))
        yt_auth_working = runtime._ytmusic_client_is_authenticated(yt_home)
        if not yt_auth_working:
            auth_type_str = "UNAUTHORIZED"
            # Merely opening the profile menu must not start a browser refresh.
            # It races with the owner's Connect action and used to expose the
            # background capture browser as though it were the login browser.
        headers_debug = f"auth_type={auth_type_str}"

        cookies_file = runtime.Supporting.get_ytdlp_cookies_file(identity)
        # The effective jar is normally the shared server jar; an account's own jar
        # is only the fallback. Report which file is actually in use rather than
        # inferring it from which files exist.
        own_cookie_path = runtime._download_cookie_path(identity)
        own_cookies = runtime.download_cookies.is_usable(own_cookie_path)
        if not cookies_file:
            cookies_source = 'none'
        elif os.path.abspath(cookies_file) == os.path.abspath(runtime._server_download_cookie_path()):
            cookies_source = 'server'
        else:
            cookies_source = 'account'
        if request.args.get('audio_check') == '0':
            # Native startup only needs account linkage. Download probes are an
            # explicit profile action and can take up to 50 seconds.
            cookie_test = {'valid': False, 'message': 'Audio download has not been tested.'}
        else:
            try:
                cookie_test = runtime.download_cookies.status(cookies_file, _configure_cookie_probe)
            except runtime.download_cookies.ProbeBusy as exc:
                cookie_test = {'valid': False, 'message': 'A cookie check is already running. Try again shortly.'}
        cookies_working = cookie_test['valid']
        cookies_debug = cookie_test['message']

        browser_status = runtime._youtube_browser_sessions.status(identity)
        own_auth_file = runtime._youtube_credentials.path_for(identity)
        own_session = bool(own_auth_file and os.path.isfile(own_auth_file))
        if own_session and yt_auth_working:
            runtime._sync_local_library(identity)
        payload = {
            "alexa_access_enabled": alexa_enabled,
            "youtube_auth_working": yt_auth_working,
            "youtube_auth_type": auth_type_str,
            "youtube_own_session": own_session,
            "youtube_server_fallback": False,
            "youtube_cookies_own": own_cookies,
            "youtube_cookies_source": cookies_source,
            "youtube_cookies_present": cookies_source != 'none',
            "youtube_cookies_working": cookies_working,
            "youtube_browser_available": browser_status["available"],
            "youtube_browser_refreshing": browser_status["refreshing"],
            "youtube_browser_state": browser_status["state"],
            "youtube_browser_reconnect_required": browser_status["reconnect_required"],
            "youtube_browser_last_successful_renewal": browser_status["last_successful_renewal"],
            "debug": {
                "headers": headers_debug,
                "cookies": cookies_debug
            }
        }
        if alexa_enabled:
            payload["amazon_connected"] = amazon_connected
            payload["debug"]["amazon"] = amazon_debug
        return jsonify(payload)
