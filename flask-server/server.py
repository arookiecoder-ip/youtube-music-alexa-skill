from playback_events import playback_events
from liked_songs_cache import LikedSongsCache
from auth_sessions import create_browser_session
from browser_coordination import browser_scope, BROKER
import provider_commands
from auth_sessions import replace_identity, password_change_allowed, complete_login
from flask import has_request_context
import download_cookies
import account_purge
import youtube_auto_login
import traceback
from status_journal import Journal, JournalHandler
from status_monitor import Metrics, CachedCollector, file_info, system_snapshot
from playback_failover import PlaybackFailoverBudget
from alexa_playback_errors import authentication_failure as _alexa_auth_error
from audio_jobs import AudioJobs
from echo_hls import EchoHLS, SegmentRelay
from youtube_stream import Resolver, YouTubeStream, StreamError, warm_shared_downloader
from playback_contract import restore_snapshot
from player_state import (IDENTITY as _PLAYER_IDENTITY, PlayerStateRegistry as _PlayerStateRegistry,
                          PlayerStateView as _PlayerStateView, PlayerStateProxy as _PlayerStateProxy,
                          IdentityLock as _IdentityLock, spawn as _spawn_for_identity,
                          IdentityIterator as _IdentityIterator)
import asyncio, base64, collections, hashlib, hmac, json, os, secrets, shutil, sys, threading, time, re, logging, copy, uuid, tempfile
from datetime import timedelta
from urllib.parse import parse_qs, quote, urlencode, urlparse

import home_feed
from ytmusicapi import YTMusic

import alexa_remote
from youtube_credentials import (OWNER as _OWNER_IDENTITY, SERVER as _SERVER_IDENTITY,
                                 YouTubeCredentialStore, account_user_id)
from youtube_browser_session import (BrowserController, YouTubeBrowserSessionManager,
                                     browser_client_is_signed_in,
                                     is_authentication_error,
                                     normalize_browser_headers,
                                     promote_browser_headers)
from flask import (Flask, request, render_template, jsonify,
                   send_from_directory, abort, session, redirect, Response, g)
from werkzeug.exceptions import HTTPException

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)

from stream_pools import _YouTubeStreamPool, _YouTubeResolverPool

_YOUTUBE_STREAMING_ENABLED = os.environ.get('YOUTUBE_STREAMING', '0').lower() in ('1', 'true', 'yes')

_YOUTUBE_STREAM_LIMIT = os.environ.get('YOUTUBE_STREAM_WORKERS', '4')

_global_audio_slots = threading.BoundedSemaphore(max(1, int(os.environ.get("AUDIO_GLOBAL_STREAMS", "8"))))

_youtube_resolvers = _YouTubeResolverPool(limit=_YOUTUBE_STREAM_LIMIT)

def _account_audio_cookie_path(identity):
    if identity == _SERVER_IDENTITY:
        return None
    path = _download_cookie_path(identity)
    return path if download_cookies.is_usable(path) else None


_youtube_streams = _YouTubeStreamPool(
    lambda identity: YouTubeStream(
        lambda: _account_audio_cookie_path(identity) or Supporting.get_ytdlp_cookies_file(identity),
        enabled=_YOUTUBE_STREAMING_ENABLED, global_slots=_global_audio_slots,
        # Resolved per play, not captured: when the credential changes the next
        # song uses the worker for the new jar, and the old worker stays warm for
        # whoever is still on it until the LRU drops it.
        resolver_for=lambda: _youtube_resolvers.get(
            _account_audio_cookie_path(identity) or Supporting.get_ytdlp_cookies_file(identity)),
        shared_cookie_file=lambda: _server_cookie_fallback(),
        fallback_resolver_for=lambda: (
            _youtube_resolvers.get(path) if (path := _server_cookie_fallback()) else None
        ) if identity != _SERVER_IDENTITY else None),
    limit=_YOUTUBE_STREAM_LIMIT, enabled=lambda: _YOUTUBE_STREAMING_ENABLED, global_limit=max(1, int(os.environ.get("AUDIO_GLOBAL_STREAMS", "8"))))


def _youtube_stream_for(identity=None):
    """This identity's relay facade over its credential's shared resolver."""
    return _youtube_streams.get(identity)



_start_time_epoch = time.time()


def _is_local_host(host):
    host = (host or "").split(":", 1)[0].strip().lower()
    return host in {"localhost", "127.0.0.1", "::1"}

app = Flask(__name__, static_folder=None)
# Inject the running module once. Importing server from a feature when launched
# as __main__ would create a second app, playback registry and worker pool.
_runtime = sys.modules[__name__]
_operational = Metrics()
_status_storage = CachedCollector(10)


@app.before_request
def _operational_request_start():
    if not request.path.startswith('/static/') and request.path.rstrip('/') != '/status' and not request.path.startswith('/api/status'):
        request.environ['musicbox.metrics_start'] = _operational.begin_request()
        request.environ['musicbox.request_started_at'] = time.monotonic()
        request.environ['musicbox.trace'] = uuid.uuid4().hex


@app.after_request
def _operational_request_end(response):
    started = request.environ.pop('musicbox.metrics_start', None)
    if started is not None:
        route = str(request.url_rule) if request.url_rule else '/unmatched'
        _operational.finish_request(started, request.method, route, response.status_code)
        journal = globals().get('_status_journal')
        if journal:
            journal.record('ERROR' if response.status_code >= 500 else 'WARNING' if response.status_code >= 400 else 'INFO',
                'http', f'{request.method} {route} → {response.status_code}',
                request_id=request.environ.get('musicbox.trace', ''), route=route)
    return response


@app.teardown_request
def _operational_request_abort(error):
    started = request.environ.pop('musicbox.metrics_start', None)
    if started is not None:
        _operational.finish_request(started, request.method,
            str(request.url_rule) if request.url_rule else '/unmatched', 500)

# CSS/JS are served as external, versioned files under /static/ (see
# _TEMPLATE_STATIC_DIR below), so the compiled-template cache can no longer
# hide asset edits: a deployed file change alters _STATIC_VERSION and the
# browser re-fetches the new ?v= URLs. Template caching is therefore the
# correct production default -- set TEMPLATES_AUTO_RELOAD=1 to re-render
# templates on every request in development.
app.config["TEMPLATES_AUTO_RELOAD"] = os.environ.get(
    "TEMPLATES_AUTO_RELOAD", "").lower() in {"1", "true", "yes", "on"}

# Signs the session cookie used by the web remote login. Prefer an explicit
# SECRET_KEY. When it is omitted, persist an automatically generated key beside
# DB_FILE so a container restart does not invalidate every browser session.
_default_db_file = os.environ.get(
    "DB_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db"))
_secret_key_file = os.environ.get(
    "SECRET_KEY_FILE", os.path.join(os.path.dirname(_default_db_file), "secret_key.txt"))
_secret_key = os.environ.get("SECRET_KEY")
if not _secret_key:
    try:
        with open(_secret_key_file, "r", encoding="utf-8") as _secret_file:
            _secret_key = _secret_file.read().strip()
    except OSError:
        _secret_key = secrets.token_hex(32)
        try:
            with open(_secret_key_file, "w", encoding="utf-8") as _secret_file:
                _secret_file.write(_secret_key)
            os.chmod(_secret_key_file, 0o600)
        except OSError:
            # Read-only filesystems can still run; sessions simply reset on
            # restart when there is nowhere safe to persist the generated key.
            logger.warning("Could not persist generated SECRET_KEY at %s", _secret_key_file)
app.secret_key = _secret_key or secrets.token_hex(32)

# A Secure cookie is correct behind HTTPS, but browsers silently discard it
# when the remote is opened over plain HTTP. Keep HTTPS secure by default;
# explicit COOKIE_INSECURE or an explicitly configured http:// public URL opts
# into the development/HTTP behavior.
_cookie_insecure = os.environ.get("COOKIE_INSECURE")
_public_base_url = os.environ.get("PUBLIC_BASE_URL", "").lower()
if _cookie_insecure is None:
    # No public URL means local/dev mode; do not issue a cookie that HTTP
    # browsers silently refuse. A configured HTTPS origin keeps Secure on.
    _session_cookie_secure = _public_base_url.startswith("https://")
else:
    _session_cookie_secure = _cookie_insecure.strip().lower() not in {"1", "true", "yes", "on"}

app.config.update(
    # Read-only responses must not renew an old cookie snapshot over a concurrent
    # Jam join/leave. SID validity already has an absolute 30-day deadline.
    SESSION_REFRESH_EACH_REQUEST=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_session_cookie_secure,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=16 * 1024 * 1024,
    # Static assets are safe to cache long-term: remote.html references them
    # with a ?v=<fingerprint> that changes on every deploy (see
    # _STATIC_VERSION), so browsers re-fetch exactly when the files change
    # instead of revalidating on every page load.
    SEND_FILE_MAX_AGE_DEFAULT=timedelta(days=7),
)

# Fingerprint of the front-end assets. Changing any static file changes this,
# which (a) busts browser HTTP caches via the ?v= asset URLs and (b) byte-
# changes the service worker source, making installed PWAs re-install it and
# precache the fresh copies.
def _compute_static_version():
    app_dir = os.path.dirname(os.path.abspath(__file__))
    asset_dirs = (
        os.path.join(app_dir, 'static'),
        # The main UI bundles are Jinja includes under templates/static.  They
        # must participate in the fingerprint too; otherwise CSS/JS-only
        # deploys keep the previous service-worker/page-cache version.
        os.path.join(app_dir, 'templates', 'static'),
    )
    h = hashlib.sha1()
    for asset_dir in asset_dirs:
        for root_dir, dirs, files in os.walk(asset_dir):
            dirs.sort()
            for name in sorted(files):
                path = os.path.join(root_dir, name)
                try:
                    with open(path, 'rb') as asset:
                        payload = asset.read()
                except OSError:
                    continue
                rel = os.path.relpath(path, app_dir).replace(os.sep, '/')
                h.update(rel.encode())
                h.update(b'\0')
                h.update(payload)
    return h.hexdigest()[:12]

_STATIC_VERSION = _compute_static_version()


@app.template_global('asset_url')
def _asset_url(relative: str) -> str:
    """One idiom for a versioned asset URL, available to every template.

    The multi-user blueprints register their own per-file-mtime version, which
    wins wherever they are mounted; this exists so a page outside those
    blueprints -- /status, rendered here -- can share the same shell markup
    without failing on a missing global when MULTI_USER_ENABLED=0."""
    return f'/static/{relative}?v={_STATIC_VERSION}'


@app.context_processor
def _shell_context():
    """Defaults the shared admin shell reads, so one template works for the
    panel, for /status, and for a single-owner deployment with no layer at all."""
    return {'asset_v': _STATIC_VERSION, 'base_path': '/admin'}


# ---- static asset serving ----
# The web-remote shell loads its CSS/JS as external files under /static/,
# versioned with ?v=<_STATIC_VERSION> so browsers can cache them long-term and
# re-fetch exactly when a deploy changes any asset. Flask's default static
# folder is disabled (static_folder=None above) so a single route serves the
# real asset directory (templates/static, where the historical inlined assets
# live) plus the legacy static/ folder for older references.
_TEMPLATE_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    'templates', 'static')
_LEGACY_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  'static')


@app.route('/static/<path:filename>')
def static_assets(filename):
    # send_from_directory guards against path traversal and picks the correct
    # Content-Type; conditional=True enables ETag/304 revalidation. werkzeug's
    # send_file wants max_age in seconds, not a timedelta.
    max_age = int(app.config['SEND_FILE_MAX_AGE_DEFAULT'].total_seconds())
    # Local development (no PUBLIC_BASE_URL): ?v= is only recomputed on
    # restart, so a long Cache-Control would serve stale asset edits for days.
    if not PUBLIC_BASE_URL:
        max_age = 0
    for base in (_TEMPLATE_STATIC_DIR, _LEGACY_STATIC_DIR):
        if os.path.isfile(os.path.join(base, filename)):
            return send_from_directory(base, filename,
                                       conditional=True, max_age=max_age)
    abort(404)

# Human login for the web remote. When both are set, /remote/ and the /alexa/*
# endpoints accept a logged-in session cookie *instead of* the long ?key=, so
# the API key never has to appear in the browser URL. The API key still works
# (Alexa devices fetch /proxy/ with it), and still gates the ytmusic endpoints.
REMOTE_USER = os.environ.get("REMOTE_USER")
REMOTE_PASSWORD = os.environ.get("REMOTE_PASSWORD")
if REMOTE_USER and not REMOTE_PASSWORD:
    # bool("") is False, so _remote_login_enabled() would silently treat this
    # as "login not configured" and fall back to key-only access -- warn loudly
    # instead of disabling auth without telling anyone.
    logger.warning("REMOTE_USER is set but REMOTE_PASSWORD is empty/unset; "
                   "web-remote login is DISABLED and /remote/ falls back to key-only access.")

# Optional TOTP 2FA on top of the username/password login. Set REMOTE_TOTP_SECRET
# to a base32 secret (same one you add to Google Authenticator / Authy). When set,
# login also requires the current 6-digit code. Generate a secret with e.g.
#   python -c "import base64,os;print(base64.b32encode(os.urandom(20)).decode())"
REMOTE_TOTP_SECRET = os.environ.get("REMOTE_TOTP_SECRET", "").replace(" ", "").upper()


def _totp_enabled():
    return bool(REMOTE_TOTP_SECRET)


def _totp_at(secret_b32: str, counter: int) -> str:
    import base64, hashlib, struct
    # base32 decode, padding to a multiple of 8 chars
    padded = secret_b32 + "=" * (-len(secret_b32) % 8)
    key = base64.b32decode(padded, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def _totp_verify(code: str, window: int = 1) -> bool:
    from multiuser.security import totp_counter
    if not _totp_enabled():
        return False
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT v FROM kv WHERE k='remote_totp_budget'").fetchone()
        failures, locked_until = json.loads(row[0]) if row else (0, 0)
        now = time.time()
        if locked_until > now:
            return False
        if locked_until:
            failures = 0
        step = totp_counter(REMOTE_TOTP_SECRET, code, window)
        previous = conn.execute("SELECT v FROM kv WHERE k='remote_totp_last_step'").fetchone()
        if step is None or (previous and step <= int(previous[0])):
            failures += 1
            conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('remote_totp_budget',?)",
                         (json.dumps([failures, now + 300 if failures >= 5 else 0]),))
            conn.commit()
            return False
        conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('remote_totp_last_step',?)", (str(step),))
        conn.execute("DELETE FROM kv WHERE k='remote_totp_budget'")
        conn.commit()
    return True

# Public authenticated audio origin used by Echo stream URLs. The server
# relays YouTube audio and retains only temporary current-track bytes.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip('/')
if PUBLIC_BASE_URL and '://' not in PUBLIC_BASE_URL:
    PUBLIC_BASE_URL = 'https://' + PUBLIC_BASE_URL

# When set, every request must carry ?key=<API_KEY> (or X-Api-Key header).
# Key rides in the URL because Alexa devices fetch /proxy/ with no custom headers.
# If not set in env, read from api_key.txt or generate a persistent one
API_KEY = os.environ.get("API_KEY")
if not API_KEY:
    api_key_path = os.path.join(os.path.dirname(os.environ.get("DB_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db"))), 'api_key.txt')
    try:
        if os.path.exists(api_key_path):
            with open(api_key_path, 'r') as f:
                API_KEY = f.read().strip()
    except OSError:
        API_KEY = None
    if not API_KEY:
        # Derive the fallback from the already protected persistent signing key.
        # Existing explicit credentials and legacy key files keep their identity;
        # new installations need no additional plaintext secret file.
        import hashlib as _key_hashlib
        import hmac as _key_hmac
        _signing_material = app.secret_key.encode() if isinstance(app.secret_key, str) else app.secret_key
        API_KEY = _key_hmac.new(_signing_material, b'musicbox-legacy-api-key-v1', _key_hashlib.sha256).hexdigest()

if not os.environ.get("API_KEY"):
    logger.warning("No API key configured in environment; using persistent generated credential.")

# ---- Armed-play store (web-remote direct plays) ----
# The web remote can't reliably smuggle a video id through Alexa's speech NLU
# (a hex blob gets split/mangled), so instead it "arms" the exact video id here
# per device and sends the skill a short, NLU-safe trigger phrase. The skill
# then GETs /armed_play/ to learn what to play. Latest-arm-wins, single slot per
# serial, with a short TTL so a stale arm never plays unexpectedly.
_armed_plays_registry = _PlayerStateRegistry(lambda identity: {})
_ARMED_PLAYS = _PlayerStateView(_armed_plays_registry)
_ARMED_PLAYS_LOCK = _IdentityLock(_armed_plays_registry)
ARMED_PLAY_TTL = 60.0  # seconds

# ---- play-intent claims (rapid-click coalescing) ----
# Clicking five songs in quick succession fires five concurrent
# POST /alexa/play_queue/ requests. Each one used to update now-playing and
# dispatch its own trigger phrase to Alexa, so:
#   * whichever request's thread finished last won the now-playing state,
#     which is not necessarily the song the user clicked last, and
#   * Alexa received five play commands and the Echo dutifully played all five
#     in turn, pushing an SSE snapshot per track. On screen that appeared as
#     "shows 5, then jumps back to 1, then 2, 3, 4, then 5".
# The web remote stamps each play with its monotonic `_playIntentSeq`; we keep
# the highest seq seen per device and drop anything older, so a burst of clicks
# collapses into exactly one dispatch for the song the user actually landed on.
# Requests without a seq (voice commands, the Lambda, older clients) always
# claim, preserving existing behaviour.
_play_intent_registry = _PlayerStateRegistry(lambda identity: {})
_PLAY_INTENT_SEQS = _PlayerStateView(_play_intent_registry)
_PLAY_INTENT_LOCK = _IdentityLock(_play_intent_registry)


def _claim_play_intent(serial, seq, client_id=''):
    """True when this play request is the newest for `serial`.

    `seq` is the client's play-intent sequence number. None means "unsequenced"
    and always claims. Equal sequences are treated as superseded so a retried
    or duplicated POST cannot dispatch twice.
    """
    if seq is None:
        return True
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        return True
    key = (serial or '', str(client_id)[:128]) if client_id else (serial or '')
    with _PLAY_INTENT_LOCK:
        previous = _PLAY_INTENT_SEQS.get(key)
        if previous is not None and seq <= previous:
            return False
        _PLAY_INTENT_SEQS[key] = seq
        # Bound memory on a long-lived process with many devices.
        if len(_PLAY_INTENT_SEQS) > 64:
            for stale in list(_PLAY_INTENT_SEQS)[:-32]:
                del _PLAY_INTENT_SEQS[stale]
        return True


def _play_intent_seq_arg(body):
    """Read the client's play-intent sequence from a request body."""
    value = body.get('intent_seq')
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---- dispatch coalescing ----
# The sequence claim above only rejects clicks that arrive *out of order*. A
# human clicking five songs produces five requests in ascending order, so every
# one of them claims -- and each sends its own trigger phrase to Alexa, which
# queues them and makes the Echo play all five in turn.
#
# Coalescing is therefore done on the dispatch itself: each play request arms
# its song (the arm is keyed by device, so it overwrites) and schedules the
# trigger a short moment later, cancelling any trigger the previous click had
# scheduled. A burst of clicks collapses into exactly one trigger phrase for
# whatever the user landed on. The delay is short enough to be invisible next to
# the ~9-10s cold-start path but long enough to absorb ordinary rapid clicking.
PLAY_DISPATCH_DEBOUNCE = float(os.environ.get('PLAY_DISPATCH_DEBOUNCE', '0.15'))
_pending_dispatch_registry = _PlayerStateRegistry(lambda identity: {})
_PENDING_DISPATCH = _PlayerStateView(_pending_dispatch_registry)
_PENDING_DISPATCH_LOCK = _IdentityLock(_pending_dispatch_registry)

# A short debounce only merges clicks that land within its window; clicks ~1s
# apart still produced one trigger each. The timing-independent half of the fix
# exploits how playback is actually requested: the trigger phrase carries no
# song, the skill fetches it from /armed_play/, and the arm is per-device and
# overwritten. So a trigger that has been sent but not yet served will pick up
# whatever is armed *when it lands* -- one in-flight trigger can serve any
# number of subsequent clicks. While one is outstanding we therefore only
# re-arm, and send no further triggers.
#
# The TTL bounds the case where Alexa silently drops a trigger: after it we
# allow a fresh one rather than blocking playback forever.
TRIGGER_INFLIGHT_TTL = 15.0
# Do not let a trigger that Amazon accepted but never delivered suppress a
# later, deliberate play for the entire marker lifetime.  Five seconds keeps a
# normal rapid-click burst behind one trigger (and matches the cached-stream
# confirmation watchdog), while a later click gets a new chance to reach the
# skill instead of waiting for the 15-second cleanup TTL.
TRIGGER_REUSE_WINDOW = float(os.environ.get('TRIGGER_REUSE_WINDOW', '5.0'))
_trigger_inflight_registry = _PlayerStateRegistry(lambda identity: {})
_TRIGGER_INFLIGHT = _PlayerStateView(_trigger_inflight_registry)
_TRIGGER_INFLIGHT_LOCK = _IdentityLock(_trigger_inflight_registry)


def _note_trigger_sent(serial):
    with _TRIGGER_INFLIGHT_LOCK:
        _TRIGGER_INFLIGHT[serial or ''] = time.time()


def _trigger_in_flight(serial, max_age=None):
    """True while a trigger phrase for this device is sent but not yet served.

    ``max_age`` is a non-destructive freshness bound for callers deciding
    whether an old, unserved trigger is still safe to reuse.  The full TTL is
    retained for cleanup and observability, but dispatch must not be wedged by
    an accepted Amazon command that never invokes the skill.
    """
    key = serial or ''
    limit = TRIGGER_INFLIGHT_TTL if max_age is None else max(0.0, max_age)
    with _TRIGGER_INFLIGHT_LOCK:
        sent_at = _TRIGGER_INFLIGHT.get(key)
        if sent_at is None:
            return False
        if time.time() - sent_at > limit:
            # A bounded reuse check must not erase the marker early: another
            # observer may still need the full-TTL state.  The dispatcher will
            # overwrite it immediately when it sends the replacement trigger.
            if max_age is None:
                del _TRIGGER_INFLIGHT[key]
            return False
        return True


def _clear_trigger_inflight(serial=None):
    """The outstanding trigger has been served (or playback was confirmed).

    `serial=None` clears the most recent entry: the skill calls /armed_play/
    without a serial because it cannot map its Alexa deviceId to the AlexaPy
    serialNumber, the same single-user assumption `_consume_armed_play` documents.
    """
    with _TRIGGER_INFLIGHT_LOCK:
        if serial is not None:
            _TRIGGER_INFLIGHT.pop(serial, None)
        elif _TRIGGER_INFLIGHT:
            newest = max(_TRIGGER_INFLIGHT, key=_TRIGGER_INFLIGHT.get)
            del _TRIGGER_INFLIGHT[newest]


def _cancel_pending_dispatch(serial):
    """Cancel a scheduled trigger for this device. True if one was cancelled."""
    with _PENDING_DISPATCH_LOCK:
        pending = _PENDING_DISPATCH.pop(serial or '', None)
    if pending is None:
        return False
    pending['timer'].cancel()
    return True


def _schedule_play_dispatch(serial, video_id, offset_ms=0, delay=None, expected_intent=None, expected_output=None):
    """Schedule the single trigger phrase for a (possibly ongoing) click burst.

    Replaces any trigger the previous click scheduled for the same device, so
    only the newest song is ever dispatched. Dispatch errors surface through
    now-playing's `playback_error` (the web remote already toasts it) rather than
    this call's return value, because the send happens after the response.
    """
    correction = expected_intent is not None
    if expected_intent is None:
        with _np_lock:
            if _now_playing.get('_alexa_auth_blocked'):
                return None
            _now_playing['alexa_intent_at'] = time.time()
            _now_playing.pop('_alexa_finished_token', None)
    with _np_lock:
        dispatch_intent = _now_playing.get('alexa_intent_at')
        dispatch_output = _playback_output.snapshot()['output_token']
    key = serial or ''
    if delay is None:
        delay = PLAY_DISPATCH_DEBOUNCE

    if expected_intent is None:
        expected_intent, expected_output = dispatch_intent, dispatch_output

    def _fire():
        if _now_playing.get('_alexa_auth_blocked'):
            return
        with _PENDING_DISPATCH_LOCK:
            pending = _PENDING_DISPATCH.get(key)
            # A newer click replaced us between the timer firing and this lock.
            if not pending or pending['token'] != token:
                return
            del _PENDING_DISPATCH[key]
        if expected_intent is not None:
            with _np_lock:
                out = _playback_output.snapshot()
                if (_now_playing.get('alexa_intent_at') != expected_intent or
                        (correction and (not _now_playing.get('playing') or _now_playing.get('video_id') != video_id)) or
                        out['playback_output'] != 'alexa' or out['output_token'] != expected_output):
                    return
        # Always keep the arm current: this is what an in-flight trigger, or the
        # one we are about to send, will actually play.
        _arm_play(serial, video_id, offset_ms)
        if _trigger_in_flight(serial, max_age=TRIGGER_REUSE_WINDOW):
            # A trigger is already on its way to Alexa and will fetch the arm we
            # just refreshed. Sending another would make the Echo play this song
            # *and then* the next one. But that in-flight trigger can be dropped
            # or serve an older song, so watch for confirmation: if the newest
            # song never confirms, the watchdog retries it with a fresh trigger
            # (or surfaces an error) instead of leaving it silently unplayed
            # while the web remote already shows it as "playing".
            logger.info("[play-dispatch] reusing in-flight trigger for %s", video_id)
            def _resend():
                if _now_playing.get('_alexa_auth_blocked'):
                    return 'Alexa authentication failed. Reconnect Amazon before retrying.'
                _arm_play(serial, video_id, offset_ms)
                return alexa_remote.remote.play_video_id(serial, video_id, offset_ms)
            _spawn_for_identity(_current_identity(), _watch_playback_confirmation,
                               args=(serial, video_id, _resend, (dispatch_intent, dispatch_output)), name='playback-watchdog')
            return
        try:
            _note_trigger_sent(serial)
            trigger_started = time.monotonic()
            error = _dispatch_play_with_retry(serial, video_id, offset_ms)
            logger.info('[play-dispatch] video=%s command completed in %.0fms', video_id,
                        (time.monotonic() - trigger_started) * 1000)
            if error:
                _clear_trigger_inflight(serial)
                logger.error("[play-dispatch] %s failed: %s", video_id, error)
                _fail_play_dispatch(video_id, dispatch_intent, dispatch_output, error)
        except Exception:
            _clear_trigger_inflight(serial)
            logger.exception("[play-dispatch] unexpected failure for %s", video_id)
            _fail_play_dispatch(video_id, dispatch_intent, dispatch_output,
                                'Alexa could not start playback. Check the device is online and retry.')

    token = object()
    timer = _delayed(delay, _fire, start=False)
    with _np_lock:
        if _now_playing.get('_alexa_auth_blocked'):
            return None
        if expected_intent is not None:
            output = _playback_output.snapshot()
            if (_now_playing.get('alexa_intent_at') != expected_intent or
                    (correction and (not _now_playing.get('playing') or _now_playing.get('video_id') != video_id)) or
                    output['playback_output'] != 'alexa' or output['output_token'] != expected_output):
                return None
        # Stage under the same lock as the fence: a superseded correction must
        # not cancel a newer user's pending timer before its own fire is rejected.
        with _PENDING_DISPATCH_LOCK:
            previous = _PENDING_DISPATCH.get(key)
            if previous is not None:
                previous['timer'].cancel()
            _PENDING_DISPATCH[key] = {
                'timer': timer, 'token': token, 'video_id': video_id,
                'offset_ms': offset_ms, 'scheduled_at': time.time(),
            }
    timer.start()
    return previous['video_id'] if previous else None


def _arm_play(serial, video_id, offset_ms=0, kind='play'):
    with _ARMED_PLAYS_LOCK:
        _ARMED_PLAYS[serial] = {
            'video_id': video_id,
            'offset_ms': max(0, int(offset_ms or 0)),
            'armed_at': time.time(),
            # 'play': a fresh track the skill plays via the app-selection
            # trigger phrase. 'resume': the exact track+offset a web resume
            # shows -- the skill only ever *peeks* at these on resume, so a
            # resume can never steal a fresh play's arm.
            'kind': kind or 'play',
        }


def _peek_armed_play(serial=None):
    """Return (video_id, offset_ms, armed_at, kind) for the freshest arm
    without consuming it, or None. Powers the skill's resume self-correction:
    unlike /armed_play/ (which pops), peeking leaves fresh-play/seek arms in
    place for their own trigger."""
    with _ARMED_PLAYS_LOCK:
        if serial is not None:
            entry = _ARMED_PLAYS.get(serial)
        elif _ARMED_PLAYS:
            latest_serial = max(_ARMED_PLAYS, key=lambda s: _ARMED_PLAYS[s]['armed_at'])
            entry = _ARMED_PLAYS.get(latest_serial)
        else:
            entry = None
    if not entry:
        return None
    if time.time() - entry['armed_at'] > ARMED_PLAY_TTL:
        return None
    return (entry['video_id'], entry['offset_ms'], entry['armed_at'],
            entry.get('kind') or 'play')


def _consume_armed_play(serial=None):
    """Return (video_id, offset_ms, armed_at, kind) and clear the arm, or None
    if there is no fresh arm. Expired arms (> TTL) are dropped without playing.

    The skill can't map its opaque Alexa deviceId to the AlexaPy serialNumber
    used when arming, so when ``serial`` is None (the skill's call) we return the
    most-recently-armed play belonging to the authenticated account.
    Other accounts' arms are never visible to this lookup."""
    with _ARMED_PLAYS_LOCK:
        if serial is not None:
            entry = _ARMED_PLAYS.pop(serial, None)
        elif _ARMED_PLAYS:
            latest_serial = max(_ARMED_PLAYS, key=lambda s: _ARMED_PLAYS[s]['armed_at'])
            entry = _ARMED_PLAYS.pop(latest_serial, None)
        else:
            entry = None
    if not entry:
        return None
    if time.time() - entry['armed_at'] > ARMED_PLAY_TTL:
        return None
    return (entry['video_id'], entry['offset_ms'], entry['armed_at'],
            entry.get('kind') or 'play')

# ---- Database (SQLite) ----
import sqlite3
import server_storage

DB_FILE = os.environ.get("DB_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db"))
_db_initialized = False
_db_init_lock = threading.Lock()


def get_db():
    return server_storage.connect(DB_FILE)


def init_db():
    server_storage.initialize(get_db)


def _ensure_db():
    """Keep startup lazy and serialize concurrent first requests."""
    global _db_initialized
    if not _db_initialized:
        with _db_init_lock:
            if not _db_initialized:
                init_db()
                _db_initialized = True


# /proxy/, /alexa/play_queue/, and the skill's 'started' webhook can each
# record the same track within one play cycle. Every push calls get_song +
# add_history_item on YT Music, so a per-video cooldown keeps one play from
# pushing the same song several times (local history rows are INSERT OR
# REPLACE, so duplicates were already harmless there).
_listen_pushed = {}  # (identity, video_id) -> time.time() of the most recent push
_listen_pushed_lock = threading.Lock()
_LISTEN_PUSH_COOLDOWN = 60.0  # seconds between YouTube history pushes per video


def _record_listen(video_id, title, artist, thumbnail_url):
    from ytmusicapi.auth.types import AuthType
    identity = _current_identity()
    if not video_id:
        return
    with _listen_pushed_lock:
        last = _listen_pushed.get((identity, video_id), 0.0)
        if time.time() - last < _LISTEN_PUSH_COOLDOWN:
            return
        _listen_pushed[(identity, video_id)] = time.time()
        if len(_listen_pushed) > 512:
            for stale in list(_listen_pushed)[:-256]:
                del _listen_pushed[stale]
    def push_bg():
        try:
            # ytmusicapi add_history_item requires a song object with tracking parameters
            yt_home = _get_ytmusic_home()
            if yt_home.auth_type == AuthType.UNAUTHORIZED:
                return
            song = yt_home.get_song(video_id)
            if song:
                yt_home.add_history_item(song)
        except Exception as e:
            logger.debug("Failed to push history for %s (likely unauthenticated): %s", video_id, e)
    # Threads do not inherit the request identity; without this the song would land
    # in the owner's YouTube history no matter who played it.
    _spawn_for_identity(identity, push_bg, name='yt-history-push')





# Endpoints that never need auth (public policy pages + the login flow itself,
# plus the PWA manifest / service worker / icons, which the browser fetches with
# no ?key= and which contain no private data).
# The multi-user self-service door pages are listed here too: they are anonymous
# by design and each enforces its own CSRF token, rate limit and email
# verification rule inside multiuser/selfservice.py. They only exist at all when
# MULTI_USER_ENABLED=1 registers that blueprint, so on a single-owner deployment
# these entries match nothing and Flask answers 404.
_PUBLIC_PATHS = ('/health/live', '/health/ready', '/', '/welcome', '/privacy_policy', '/terms_of_use', '/login', '/logout', '/favicon.ico',
                 '/manifest.webmanifest', '/service-worker.js', '/__not_found__',
                 '/signup', '/resend-code', '/verify', '/forgot-password',
                 '/reset-password')
# Public path prefixes (startswith match) — static assets (CSS, JS, icons),
# plus jam join links (/j/<token> and legacy /jam/<token> — the token itself is
# the credential). Amazon proxy access is checked by Caddy forward_auth
# against the signed-in account and its active login attempt.
# Verification and reset are typed six-digit codes now, so no emailed credential
# lives in a URL on the player door: /signup/ is the sign-up form itself, and
# /invite/ carries the one remaining emailed link, an administrator's invitation.
_PUBLIC_PREFIXES = ('/static/', '/j/', '/jam/', '/jam-invite/', '/signup/', '/invite/')

# Canonical SPA document URLs. These exact paths (no trailing slash) render
# the same protected shell as `/`; nearby API paths such as `/history/` remain
# normal Flask endpoints and are deliberately not matched by a catch-all.
_SPA_DOCUMENT_PATHS = (
    '/home', '/search', '/playlist', '/album', '/artist', '/artist/songs',
    '/explore', '/library', '/history', '/mood', '/now-playing',
)

# Browsers (and bookmark/email/share-link generators) routinely normalize a
# pasted URL to its canonical form with a trailing `/`. Without this set
# every shared album/search/playlist/mood/art­ist URL would silently fall
# through to the API-key path and bounce to /login/, which is the bug
# "copy-paste URL fails while click navigation works":
#   /album/   →  request.path  =  "/album/"  NOT IN  _SPA_DOCUMENT_PATHS
# So the SPA bypass also accepts those slashed variants. The lone exception
# is `/history/` itself — that exact path is owned by the JSON listening-
# history endpoint, which must stay on the API authorization + JSON-error
# path so direct `/history/` calls from device clients keep returning data.
_SPA_DOCUMENT_PATH_SLASH_VARIANTS = frozenset(
    p + '/' for p in _SPA_DOCUMENT_PATHS
) - {'/history/'}

# Whichever variant the request arrived in, we look up query-field rules and
# membership checks against this canonical set so there is one place to add
# new SPA routes.
_SPA_DOCUMENT_PATHS_ALL = frozenset(_SPA_DOCUMENT_PATHS) | _SPA_DOCUMENT_PATH_SLASH_VARIANTS


def _is_spa_document_path(path):
    """Recognize canonical and path-style SPA document URLs.

    Keep the exact ``/history/`` endpoint out of the SPA bypass: it is the
    JSON history API, not a document. Other recognized document variants are
    shell-first and leave detail-data validation to the browser/API.
    """
    raw = path or ''
    normalized = raw.rstrip('/') or '/'
    # `/history` is the browser screen, while `/history/` is the JSON API.
    # Reject every slash-expanded variant of the API path from the SPA bypass.
    if normalized == '/history' and raw != '/history':
        return False
    if normalized in _SPA_DOCUMENT_PATHS_ALL:
        return True
    return bool(re.fullmatch(
        # `/artist/songs` is the canonical songs screen (query carries the
        # channel), not a path-style artist deep link; only the ID-bearing
        # variants `/artist/<id>`, `/artist/<id>/songs` and
        # `/artist/songs/<id>` count as path-style documents.
        r'/(?:album|playlist)/[^/]+'
        r'|/artist/(?!songs(?:/|$))[^/]+(?:/songs)?'
        r'|/artist/songs/[^/]+',
        normalized,
    ))


_SPA_QUERY_FIELDS = {
    '/search': ('q',), '/playlist': ('list',), '/album': ('browse',),
    '/artist': ('channel',), '/artist/songs': ('channel',),
    '/mood': ('params', 'title'),
}
# Keep direct-document validation in lockstep with router.js's route codec.
# Flask has already percent-decoded request arguments by the time they reach
# this helper, so reject the same malformed/control values the browser router
# rejects instead of booting the shell for a URL that will become Home.
_MAX_SPA_ROUTE_VALUE = 2048


def _valid_spa_route_value(value, trim=False):
    if not isinstance(value, str):
        return False
    if trim:
        value = value.strip()
    # JavaScript String.length counts UTF-16 code units rather than Unicode
    # code points. Encode with surrogatepass so astral characters are counted
    # exactly like the browser route codec.
    try:
        js_length = len(value.encode('utf-16-le', 'surrogatepass')) // 2
    except UnicodeEncodeError:
        return False
    return (bool(value) and js_length <= _MAX_SPA_ROUTE_VALUE and
            not re.search(r'[\x00-\x1f\x7f\ufffd]', value))


def _first_query_value(query, name):
    value = query.get(name)
    if isinstance(value, (list, tuple)):
        return value[0] if value else ''
    return value or ''


def _spa_query_is_valid(canonical_path, query):
    allowed = _SPA_QUERY_FIELDS.get(canonical_path, ())
    required = allowed[:1]
    if any(not _valid_spa_route_value(
                _first_query_value(query, name), trim=(name == 'q'))
           for name in required):
        return False
    # Optional values may be omitted or empty (the client treats an empty
    # optional mood title as absent), but a supplied non-empty value must still
    # satisfy the route codec's size/control-character checks.
    for name in allowed[1:]:
        value = _first_query_value(query, name)
        if value and not _valid_spa_route_value(value):
            return False
    return True


_JAM_PRIVATE_SPA_PATHS = {
    '/library', '/history',
}


def _safe_spa_target(value, default='/home'):
    """Return a canonical local SPA URL suitable for redirects/login state."""
    try:
        parsed = urlparse(str(value or ''))
    except (TypeError, ValueError):
        return default
    if parsed.scheme or parsed.netloc or parsed.fragment:
        return default
    path = parsed.path or ''
    # Browsers, mail clients, and share-link builders routinely append a
    # trailing `/`. Treat the slashed variant exactly like the canonical
    # slash-less form so the original destination survives a login redirect
    # — otherwise a cookie-bearing owner who pastes `/album/?browse=ABC`
    # while signed out would complete login and land on `/home`, losing
    # the album they were trying to open.
    normalized_path = path.rstrip('/') if path else ''
    if normalized_path == '/jam-room':
        return '/jam-room/'
    if re.fullmatch(r'/jam-invite/[A-Za-z0-9_-]{8,128}', normalized_path):
        return normalized_path
    path_style = bool(re.fullmatch(
        # `/artist/songs` is a canonical document path (channel arrives as a
        # query value), so it must NOT be classified path-style here or its
        # query would be dropped by the early return below.
        r'/(?:album|playlist)/[^/]+'
        r'|/artist/(?!songs(?:/|$))[^/]+(?:/songs)?'
        r'|/artist/songs/[^/]+',
        normalized_path,
    ))
    if (normalized_path and normalized_path != '/' and
            normalized_path not in _SPA_DOCUMENT_PATHS and not path_style):
        return default
    # Path-style links are already canonical enough for a login `next=` target;
    # do not reinterpret their identifier as a query value before the shell has
    # loaded and the client router has normalized it.
    if path_style:
        return '/' + normalized_path.lstrip('/')
    canonical_path = normalized_path or '/'
    query = parse_qs(parsed.query, keep_blank_values=True)
    allowed = _SPA_QUERY_FIELDS.get(canonical_path, ())
    if not _spa_query_is_valid(canonical_path, query):
        return default
    clean = []
    for name in allowed:
        value = _first_query_value(query, name)
        if value:
            clean.append((name, value))
    return '/' + canonical_path.lstrip('/') + (('?' + urlencode(clean)) if clean else '')

# Endpoints reachable with a logged-in web-remote session cookie (so the long
# API key stays out of the browser URL). Everything here plus the remote page.
_SESSION_PATHS = ('/api/jam/session', '/audio', '/get_radio', '/status', '/api/status', '/remote', '/alexa/status', '/alexa/init', '/alexa/devices', '/alexa/command',
                  '/alexa/play', '/alexa/suggest', '/alexa/proxy_login',
                  '/alexa/proxy_cancel', '/alexa/proxy_authorize', '/alexa/proxy_check', '/alexa/now_playing', '/alexa/state_event',
                  '/alexa/seek', '/alexa/volume', '/alexa/play_queue',
                  '/alexa/shuffle_queue', '/alexa/search', '/alexa/clear',
                  '/alexa/queue_add', '/alexa/queue_remove',
                  '/alexa/queue_reorder', '/history', '/recommendations',
                  '/alexa/jam/start', '/alexa/jam/stop', '/alexa/jam/status',
                  '/alexa/jam/qr', '/alexa/jam/remove', '/api/home', '/api/library',
                  '/api/subscribed_artists', '/api/app/output', '/api/app/devices', '/api/app/events/snapshot', '/api/app/audio-token', '/api/app/sleep-timer',
                  '/alexa/like', '/api/liked_songs', '/api/profile_status',
                  '/api/youtube/download-cookies', '/api/youtube/download-cookies/status',
'/alexa/amazon_signout', '/alexa/form_login', '/alexa/form_login/step',
'/alexa/form_login/cancel', '/alexa/form_login/captcha',
                   '/api/youtube/browser-auth',
                   '/api/youtube/browser-session/start',
                   '/api/youtube/browser-session/status',
                   '/api/youtube/browser-session/stop',
                   '/api/youtube/browser-session/retry',
                   '/api/youtube/browser-session/open-youtube',
                   '/api/youtube/browser-session/capture',
                   '/api/youtube/browser-session/surface',
                   '/api/youtube/browser-session/choose-account',
                   '/api/youtube/browser-session/authorize',
                   '/api/youtube/browser-session/form/start',
                   '/api/youtube/browser-session/form/code',
                   '/api/youtube/browser-session/form/poll',
                   '/api/youtube/browser-session/form/stop',
                   '/api/youtube/browser-session/form/methods',
                   '/api/youtube/browser-session/form/method',
                   '/api/youtube/browser-session/form/captcha',
)
_SESSION_PREFIXES = ('/accounts/', '/api/jam/', '/api/status/', '/alexa/now_playing/', '/history/', '/api/playlists/', '/recommendations/',
                    '/api/artist/', '/api/album/', '/api/library/', '/api/explore/', '/api/home/',
                    '/api/track/', '/api/app/queue/', '/api/account/')

# API/device endpoints: the Alexa skill and web-remote JS hit these directly
# and need a machine-readable JSON error, never an HTML redirect, on failure.
_API_PATH_ROOTS = (
    '/api', '/alexa', '/proxy', '/audio', '/get_stream', '/get_radio',
    '/find_stream_list', '/armed_play', '/stream_video',
    '/stream_playlist', '/get_playlist_info', '/queue_tracks',
    '/next_track', '/play_genre', '/history', '/recommendations',
)


def _is_api_path(path):
    """Match API/device roots without classifying lookalike browser paths."""
    normalized = path.rstrip('/') or '/'
    return any(normalized == root or normalized.startswith(root + '/')
               for root in _API_PATH_ROOTS)


def _is_web_session_path(path):
    """True for endpoints intended to be called by the logged-in web remote."""
    normalized = path.rstrip('/') or '/'
    return (normalized in {p.rstrip('/') for p in _SESSION_PATHS} or
            any(normalized == prefix.rstrip('/') or
                normalized.startswith(prefix.rstrip('/') + '/')
                for prefix in _SESSION_PREFIXES))


def _remote_login_enabled():
    return bool(REMOTE_USER and REMOTE_PASSWORD)


# Server-side registry of live web-remote sessions. The session cookie is a
# signed client-side token, so on its own any copy of it stays valid until it
# expires — even after "sign out". Each login mints a random sid recorded in
# the web_sessions table; logout deletes the row, which invalidates every copy
# of that cookie immediately. SQLite persistence means revocations (and live
# sessions) survive restarts when SECRET_KEY is set.
_SID_MAX_AGE = timedelta(days=30).total_seconds()  # mirrors PERMANENT_SESSION_LIFETIME
_valid_sids = None  # in-memory mirror of web_sessions; None = not loaded yet
_sid_deadlines = {}
_sids_lock = threading.Lock()


def _sid_cache():
    global _valid_sids
    with _sids_lock:
        if _valid_sids is None:
            with get_db() as conn:
                conn.execute('DELETE FROM web_sessions WHERE created_at < ?',
                             (time.time() - _SID_MAX_AGE,))
                rows = conn.execute('SELECT sid, created_at FROM web_sessions').fetchall()
                conn.commit()
            _valid_sids = {r['sid'] for r in rows}
            _sid_deadlines.clear()
            _sid_deadlines.update((r['sid'], r['created_at'] + _SID_MAX_AGE) for r in rows)
        return _valid_sids


def _session_open():
    """Record a new login and return its sid (store it in the cookie)."""
    sid = secrets.token_urlsafe(32)
    with get_db() as conn:
        conn.execute('INSERT INTO web_sessions (sid, created_at) VALUES (?, ?)',
                     (sid, time.time()))
        conn.commit()
    _sid_cache().add(sid)
    _sid_deadlines[sid] = time.time() + _SID_MAX_AGE
    return sid


def _session_close(sid):
    with get_db() as conn:
        conn.execute('DELETE FROM web_sessions WHERE sid = ?', (sid,))
        conn.commit()
    _sid_cache().discard(sid)
    _sid_deadlines.pop(sid, None)
    playback_events.publish()


def _sessions_close_all():
    """Sign out everywhere: invalidate every session cookie ever issued.
    Also permanently closes the legacy-cookie adoption path in _logged_in()
    — after this, a pre-sid cookie is revoked, not grandfathered."""
    global _legacy_adoption_closed
    with get_db() as conn:
        conn.execute('DELETE FROM web_sessions')
        conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES ('sessions_revoked_all', '1')")
        conn.commit()
    _sid_cache().clear()
    _sid_deadlines.clear()
    _legacy_adoption_closed = True
    playback_events.publish()


# Whether "sign out everywhere" has ever been used (None = not checked yet).
# Once it has, cookies from before the sid upgrade must be treated as revoked
# rather than adopted, or a stale legacy cookie would outlive the revocation.
_legacy_adoption_closed = None


def _legacy_adoption_allowed():
    global _legacy_adoption_closed
    if _legacy_adoption_closed is None:
        with get_db() as conn:
            row = conn.execute("SELECT v FROM kv WHERE k = 'sessions_revoked_all'").fetchone()
        _legacy_adoption_closed = row is not None
    return not _legacy_adoption_closed


def _client_ip():
    """The visitor's real address, not the reverse proxy's.

    Caddy is the only published port, so `request.remote_addr` is the same
    container address for every browser on earth. The multi-user layer owns the
    one correct derivation; importing it lazily keeps this optional layer
    optional, and a deployment without it falls back to the raw peer address."""
    try:
        from multiuser import netids
        from multiuser.netids import client_ip
        if request.remote_addr == '127.0.0.1' and request.headers.get('X-MusicBox-Client-IP'):
            return netids.parse_ip(request.headers['X-MusicBox-Client-IP']) or request.remote_addr
        return client_ip(request)
    except Exception as exc:
        # Worth a line when the audit trail disagrees with the access log: this
        # fallback is what a deployment without the layer (or with a broken
        # import) lands on, and behind a proxy it means one shared bucket.
        logger.debug('[client-ip] address resolution fell back to the peer: %s', exc)
        return request.remote_addr or ''


def _mu_web_identity():
    """The signed-in multi-user account for this request, or None.

    Validates the `mu_sid` cookie against the account session table once per
    request and caches the user on `g`. Background/CLI callers have no request
    context and get None, which keeps them on the legacy owner path."""
    if _multiuser_layer is None or not has_request_context():
        return None
    if not session.get('mu_sid'):
        return None
    if hasattr(g, '_mu_user_cache'):
        return g._mu_user_cache
    try:
        _sess, user = _multiuser_layer.accounts.validate_session(session['mu_sid'])
    except Exception:
        logger.exception('multiuser session validation failed')
        from werkzeug.exceptions import ServiceUnavailable
        raise ServiceUnavailable(description='Account validation is temporarily unavailable. Retry shortly.')
    g._mu_user_cache = user or None
    return g._mu_user_cache


def _logged_in():
    if _mu_web_identity() is not None:
        return True
    if session.get("mu_sid"):
        return False
    if not (_remote_login_enabled() and session.get('remote_user') == REMOTE_USER):
        return False
    sid = session.get('sid')
    if _audio_session_valid(sid):
        return True
    if sid is None and _legacy_adoption_allowed():
        # Cookie issued before server-side sids existed. It carries the same
        # signed remote_user that made it fully valid pre-upgrade, so adopt it:
        # mint a sid now, making it revocable like every other session instead
        # of forcing a one-time re-login on every device after deploy. Only
        # until the first "sign out everywhere" — that must kill these too.
        session['sid'] = _session_open()
        return True
    return False  # sid revoked (signed out here or everywhere)


def _admin_logged_in():
    """Whether this session may see server-wide administration.

    A multi-user owner, or the legacy single-user owner session on
    a deployment without the layer. Plain players and Jam guests never qualify."""
    user = _mu_web_identity()
    if user is not None:
        return user.get('role') == 'owner' and user.get('status') == 'active'
    # The owner API key is the legacy single-user credential: the skill, CLI
    # diagnostics and key-in-URL status page have no session cookie, but they
    # are still the owner. Without this, moving /status behind the admin check
    # locked the key out of the diagnostics it has always used.
    return bool(_valid_key_supplied()) or _logged_in()


# ---- Jam invitations and membership ----
# Invites open a consent page. Accepted membership is bound to the acting
# account (or anonymous browser); room playback never replaces account identity.
# Personal likes and playlist writes continue through their normal account APIs.
JAM_MAX_AGE = float(os.environ.get("JAM_TTL_HOURS", "24")) * 3600  # auto-expiry safety net
_valid_jams = None  # in-memory mirror of jam_tokens ({token: created_at}); None = not loaded
_jams_lock = threading.Lock()


def _jam_cache():
    global _valid_jams
    with _jams_lock:
        if _valid_jams is None:
            with get_db() as conn:
                conn.execute('DELETE FROM jam_tokens WHERE created_at < ?',
                             (time.time() - JAM_MAX_AGE,))
                rows = conn.execute('SELECT token, created_at, user_id FROM jam_tokens').fetchall()
                conn.commit()
            _valid_jams = {r['token']: {'created_at': r['created_at'], 'user_id': r['user_id']} for r in rows}
        return _valid_jams


from jam_members import JamMembers
from jam_rooms import JamRooms, JamConflict
_jam_members = JamMembers(get_db, schema_key=lambda: DB_FILE)
_jam_rooms = JamRooms(get_db, schema_key=lambda: DB_FILE)

def _jam_membership():
    token = session.get('jam')
    if not token or not _jam_token_valid(token):
        return None
    user = _mu_web_identity()
    return _jam_members.get(session.get('jam_member'), token,
                            str(user['id']) if user else session.get('jam_guest_identity'))


def _jam_identity_id():
    """Who a Jam belongs to on this request: the signed-in account id, or None
    for the legacy owner. Guests never open jams; they only join one."""
    user = _mu_web_identity()
    return str(user['id']) if user else None


def _jam_token_valid(token):
    if not isinstance(token, str) or not token:
        return False
    with get_db() as conn:
        row = conn.execute('SELECT token, created_at, user_id FROM jam_tokens WHERE token=?', (token,)).fetchone()
    if not row:
        _jam_cache().pop(token, None)
        return False
    if time.time() - row['created_at'] > JAM_MAX_AGE:
        _jam_purge_token(token)
        return False
    _jam_cache()[token] = {'created_at': row['created_at'], 'user_id': row['user_id']}
    return True


def _jam_detach_account_output():
    """Logout stops this account's output without touching another member's."""
    output = _playback_output.snapshot()
    with _np_lock:
        _reset_progress(_computed_position_ms())
        if output['playback_output'] == 'phone':
            _playback_output.close_phone(output['output_owner'])
        _now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
    _notify_sse()
    if output['playback_output'] == 'alexa' and output['output_serial']:
        _bg_thread(lambda: alexa_remote.remote.command(output['output_serial'], 'pause'))


def _jam_prune_records():
    _jam_members.ensure()
    _jam_rooms.ensure()
    with get_db() as conn:
        for table in ('jam_members', 'jam_rooms', 'jam_outputs', 'jam_commands', 'jam_device_commands', 'jam_echo_intents'):
            conn.execute(f'DELETE FROM {table} WHERE token NOT IN (SELECT token FROM jam_tokens)')
        conn.commit()


def _jam_purge_token(token):
    with get_db() as conn:
        conn.execute('DELETE FROM jam_tokens WHERE token = ?', (token,))
        conn.commit()
    _jam_cache().pop(token, None)
    _jam_prune_records()


def _jam_open(user_id=None):
    """Create a room without allowing a concurrent or stale start to erase one."""
    token = secrets.token_urlsafe(24)
    now = time.time()
    clause = 'user_id IS NULL' if user_id is None else 'user_id = ?'
    params = () if user_id is None else (user_id,)
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute(f'SELECT 1 FROM jam_tokens WHERE {clause} AND created_at >= ?',
                        params + (now - JAM_MAX_AGE,)).fetchone():
            raise JamConflict('A Jam is already active. Open it to manage the invitation.')
        conn.execute(f'DELETE FROM jam_tokens WHERE {clause}', params)
        conn.execute('INSERT INTO jam_tokens (token, created_at, user_id) VALUES (?, ?, ?)', (token, now, user_id))
        conn.commit()
    cache = _jam_cache()
    for existing, entry in [item for item in cache.items() if item[1]['user_id'] == user_id]:
        cache.pop(existing, None)
    cache[token] = {'created_at': now, 'user_id': user_id}
    _jam_prune_records()
    return token


def _jam_close_all(user_id=None):
    clause = 'user_id IS NULL' if user_id is None else 'user_id = ?'
    params = () if user_id is None else (user_id,)
    with get_db() as conn:
        conn.execute(f'DELETE FROM jam_tokens WHERE {clause}', params)
        conn.commit()
    cache = _jam_cache()
    for existing, entry in [item for item in cache.items() if item[1]['user_id'] == user_id]:
        cache.pop(existing, None)
    _jam_prune_records()


def _jam_active_token(user_id=None):
    clause = 'user_id IS NULL' if user_id is None else 'user_id = ?'
    params = () if user_id is None else (user_id,)
    with get_db() as conn:
        row = conn.execute(f'SELECT token FROM jam_tokens WHERE {clause} AND created_at >= ? ORDER BY created_at DESC LIMIT 1',
                           params + (time.time() - JAM_MAX_AGE,)).fetchone()
    return row['token'] if row else None


def _jam_guest():
    """True when this request carries a guest cookie for a still-live jam."""
    return bool(_jam_membership()) and not _logged_in()


def _clear_stale_jam_cookie():
    if session.get('jam') and not _jam_membership():
        session.pop('jam', None)
        session.pop('jam_member', None)
        return True
    return False


def _valid_key_supplied():
    """True when the request itself proves owner access via the API key. Used
    to avoid rendering the guest UI for an owner (key-in-URL scheme) who also
    happens to carry a jam cookie from opening their own share link."""
    if not API_KEY:
        return False
    supplied = request.args.get('key') or request.headers.get('X-Api-Key')
    return hmac.compare_digest((supplied or "").encode(), API_KEY.encode())


def _jam_url(token):
    base = PUBLIC_BASE_URL or request.url_root.rstrip('/')
    return f"{base}/j/{_jam_members.invite(token)}"


# Anonymous browsers may control the independent room and browse public music.
# They cannot call host playback or any private account action.
_JAM_PATHS = ('/api/jam/session', '/api/jam/home', '/api/jam/leave', '/api/jam/state', '/api/jam/control', '/api/jam/presence', '/alexa/search', '/alexa/suggest')
_JAM_PUBLIC_GET_PREFIXES = (
    '/api/artist/', '/api/album/', '/api/explore/', '/api/track/',
    '/api/library/playlists/',
)


def _jam_request_allowed(path):
    """Allow-list for guest sessions; `path` is the trailing-slash-normalized
    request path."""
    if path in _JAM_PATHS or request.method in ('GET', 'HEAD') and path.startswith('/api/jam/audio/'):
        return True
    return (request.method in ('GET', 'HEAD') and
            request.path.startswith(_JAM_PUBLIC_GET_PREFIXES))


def _jam_resolve_serial():
    """The host's live speaker, as ``mobile:<id>`` or an Echo serial.

    A jam used to require an Echo on the host's Amazon account, so a host
    listening in the web player was told they had no playback device even
    though their browser was playing. The browser/phone player is a full
    output (it leases, acknowledges pauses and accepts commands), so it wins
    whenever it is the active, still-online output.
    """
    output = _playback_output.snapshot()
    owner = output.get('output_owner') or ''
    if output['playback_output'] == 'phone' and owner:
        if any(device['id'] == owner for device in _mobile_devices.list()):
            return 'mobile:' + owner
    if output['playback_output'] == 'alexa' and output['output_serial']:
        return output['output_serial']
    devices, error = alexa_remote.remote.devices(refresh=False)
    if not error:
        for device in devices or []:
            if device.get('online') and device.get('serial'):
                return device['serial']
    return None


def _jam_device_serial(claim=''):
    """Resolve the shared playback target server-side.

    Device names and serials are personal account data, so the guest browser
    receives only the opaque value ``jam`` and never the real device record.

    ``claim`` names the host's own browser when they start a jam: without it a
    host who had never played anything (and has no Echo) would mint a link that
    could not play. Only the host opening a jam passes it; guest requests never
    select a speaker on the host's behalf.
    """
    serial = _jam_resolve_serial()
    if serial or not claim:
        return serial
    try:
        _mobile_devices.require_online(claim)
    except ValueError:
        return None
    with _np_lock:
        output = _playback_output.snapshot()
        if output['playback_output'] != 'phone' or output['output_owner'] != claim:
            _playback_output.select_idle_phone(claim, output['output_token'])
    return 'mobile:' + claim


def _effective_serial(serial):
    return _jam_device_serial() if _jam_guest() else serial


def _jam_safe_now_playing(snapshot):
    """Return the live room state, including its shared queue.

    Queue media is part of the Jam experience; owner account identity and
    device metadata are never stored in this snapshot.
    """
    return dict(snapshot or {})


from audio_credentials import AudioCredentials
_audio_credentials = AudioCredentials(app.secret_key)

def _audio_session_valid(sid):
    if not isinstance(sid, str) or not sid:
        return False
    if sid.startswith('account:'):
        if _multiuser_layer is None:
            return False
        _, user = _multiuser_layer.accounts.validate_session(sid[8:])
        return bool(user and not user.get('must_change_password'))
    valid = _sid_cache()
    return sid in valid and _sid_deadlines.get(sid, 0) > time.time()


def _authorize_amazon_proxy(cookie_header, attempt, remote_instance=None):
    remote = remote_instance if remote_instance is not None else alexa_remote.remote
    bound = getattr(remote, '_proxy_owner_sid', None)
    current = getattr(remote, '_proxy_attempt_id', None)
    with app.test_request_context('/alexa/proxy/', headers={'Cookie': cookie_header}):
        return bool(_logged_in() and isinstance(bound, str) and isinstance(current, str) and
                    hmac.compare_digest(session.get('sid', ''), bound) and hmac.compare_digest(attempt, current))


def _audio_subject_valid(data):
    sid = data.get('sid')
    if not _audio_session_valid(sid):
        return False
    if isinstance(sid, str) and sid.startswith('account:'):
        _, user = _multiuser_layer.accounts.validate_session(sid[8:])
        if (not user or user['id'] != data.get('user_id')
                or user['security_version'] != data.get('security_version')):
            return False
        _PLAYER_IDENTITY.set(_player_identity_for_user_id(user['id'], user['role']))
    elif data.get('user_id'):
        return False
    return True


@app.route('/api/app/audio-token/', methods=['POST'], strict_slashes=False)
def app_audio_token():
    if not _logged_in():
        return error_response('Web session required.', 401)
    body = request.get_json(silent=True) or {}
    user = _mu_web_identity()
    sid = 'account:' + session['mu_sid'] if user else session.get('sid')
    return _no_store(jsonify({'token': _audio_credentials.issue(sid, body.get('download') is True,
        user_id=user['id'] if user else None,
        security_version=user['security_version'] if user else None),
        'expires_in': 86400 if body.get('download') is True else 7200}))

_owner_row_read = [0.0, '']


def _owner_row_id():
    """The id of the account that owns this install, or '' when there is none.

    It is the one account that keeps the pre-multiuser slot -- the auth file, download
    jar, Chromium profile and persisted queue it already built -- so switching on
    multi-user does not ask its owner to reconnect everything. Cached because callers
    that lack the role on hand (jam guests) resolve it per request, and a read here
    would open a SQLite connection each time; sixty seconds is the worst a role change
    takes to land. The bootstrap identity remains fixed even if that account is
    disabled or demoted: changing administrators must never transfer its cookies
    or queue to somebody else."""
    now = time.monotonic()
    if _owner_row_read[0] > 0 and now - _owner_row_read[0] < 60:
        return _owner_row_read[1]
    user_id = ''
    if _multiuser_layer is not None:
        try:
            user_id = _multiuser_layer.accounts.legacy_owner_id()
        except Exception:
            logger.exception('Could not look up the owning account')
            return _owner_row_read[1]
    _owner_row_read[0], _owner_row_read[1] = now, user_id
    return user_id


def _player_identity_for_user_id(user_id, role=None):
    """The playback and provider slot belonging to one account id.

    `role` is the account's role when the caller already loaded it, which is the
    usual case for a signed-in web request."""
    if not user_id:
        return _OWNER_IDENTITY
    owner = str(user_id) == _owner_row_id()
    return _OWNER_IDENTITY if owner else 'user:' + str(user_id)


def _alexa_access_enabled():
    if _multiuser_layer is None:
        return True
    user_id = _identity_account_id(_current_identity())
    return bool(user_id and _multiuser_layer.alexa_access.enabled(user_id))


@app.context_processor
def _alexa_access_template_context():
    return {'alexa_access_enabled': _alexa_access_enabled()}


@app.before_request
def _bind_player_identity():
    # Every request must resolve playback state to exactly one identity, and it
    # must happen before anything touches _now_playing. A signed-in account owns
    # its queue; a Jam guest is bound to the host's identity through the jam
    # token; everything else (owner web session, Alexa, API keys, background
    # threads) stays on the legacy 'owner' state.
    layer = _multiuser_layer
    from multiuser.alexa_access import AccessDenied, SKILL_PATHS
    if layer is not None and request.headers.get('Authorization', '').startswith('Bearer '):
        if request.path.rstrip('/') not in SKILL_PATHS:
            return jsonify(error={'code': 'alexa_scope_denied', 'message': 'This token is restricted to skill playback.'}), 403
        try:
            linked, credential = layer.alexa_access.authenticate(request.headers)
            if not request.headers.get('X-Alexa-User-Id') or not request.headers.get('X-Alexa-Device-Id'):
                raise AccessDenied()
            supplied = request.headers.get('X-Alexa-Binding')
            if supplied and not hmac.compare_digest(supplied.encode(), credential['version'].encode()):
                raise AccessDenied()
        except AccessDenied as exc:
            # A denied route stays denied. Only possession of a current token
            # may report a failure to that token's own pending playback.
            owner = layer.alexa_access.failure_owner(request.headers)
            if owner:
                _report_alexa_auth_denial(owner['id'], exc.code)
            if request.environ.get('musicbox.alexa_denial_stale'):
                return jsonify(error={'code':'stale_alexa_request', 'message':'A newer playback request superseded this Alexa request.'}), 403
            failure = _alexa_auth_error(exc, exc.code)
            return jsonify(error={'code': exc.code, 'message': failure['message'] if failure else 'Alexa authorization denied.'}), 403
        _PLAYER_IDENTITY.set(_player_identity_for_user_id(linked['id']))
        request.environ['musicbox.alexa_identity'] = linked['id']
        request.environ['musicbox.alexa_binding'] = credential
        request.environ['musicbox.alexa_token_authorized'] = True
        _accept_verified_alexa_retry()
        with _np_lock:
            _now_playing['_alexa_verified_token_id'] = credential['id']
            blocked = _now_playing.get('_alexa_auth_blocked')
            failure = _now_playing.get('_alexa_auth_failure') or _alexa_auth_error('', 'alexa_authentication_required')
        if blocked:
            failure = _alexa_auth_error(failure.get('message', ''), failure.get('code')) or failure
            return jsonify(error={'code':failure['code'], 'message':failure['message']}), 403
        return None
    subject, device = request.headers.get('X-Alexa-User-Id'), request.headers.get('X-Alexa-Device-Id')
    skill = ''
    if layer is not None:
        skill = layer.alexa_identity.skill_namespace(request.headers.get('X-Alexa-Skill-Id'))
        if skill is None:
            return jsonify(error={'code':'invalid_skill','message':'Invalid Alexa skill identity.'}), 400
    alexa_headers = any(name in request.headers for name in
                        ('X-Alexa-User-Id', 'X-Alexa-Device-Id', 'X-Alexa-Skill-Id', 'X-Alexa-Binding'))
    if layer is not None and alexa_headers:
        if not _valid_key_supplied():
            return jsonify(error={'code': 'unauthorized', 'message': 'Invalid skill credential.'}), 401
        if not subject or not device:
            return jsonify(error={'code': 'link_account_required', 'message': 'Complete Echo identity required.'}), 403
        if request.path.rstrip('/') == '/api/alexa/link':
            return None
        linked, binding = layer.alexa_identity.binding(subject, device, skill)
        if not linked or not layer.alexa_access.enabled(linked['id']):
            return jsonify(error={'code':'link_account_required','message':'This Echo is not authorized for this account.'}), 403
        supplied_binding = request.headers.get('X-Alexa-Binding')
        if supplied_binding is not None and not hmac.compare_digest(supplied_binding.encode(), binding['version'].encode()):
            return jsonify(error={'code': 'link_account_required', 'message': 'Echo account binding changed.'}), 403
        _PLAYER_IDENTITY.set(_player_identity_for_user_id(linked['id'], linked['role']))
        request.environ['musicbox.alexa_identity'] = linked['id']
        request.environ['musicbox.alexa_skill'] = skill
        request.environ['musicbox.alexa_binding'] = binding
        return None
    if layer is not None and request.path.rstrip('/') == '/proxy' and request.args.get('cap'):
        linked = layer.alexa_identity.stream_user(request.args['cap'], request.args.get('video_id'))
        if not linked:
            return jsonify(error='unauthorized'), 401
        _PLAYER_IDENTITY.set(_player_identity_for_user_id(linked['id'], linked['role']))
        request.environ['musicbox.echo_capability'] = True
        return None
    user = _mu_web_identity()
    if user is not None:
        _PLAYER_IDENTITY.set(_player_identity_for_user_id(user['id'], user.get('role')))
        if not layer.alexa_access.enabled(user['id']):
            with _np_lock:
                if _playback_output.restrict_alexa():
                    _reset_progress(_computed_position_ms())
                    _now_playing.update(playing=False, playback_confirmed=True, playback_processing=False,
                        output_serial='', alexa_token=None, alexa_intent_at=time.time())
        return
    _PLAYER_IDENTITY.set('owner')


@app.before_request
def require_api_key():
    path = request.path.rstrip('/') or '/'
    user = _mu_web_identity()
    if request.environ.get('musicbox.alexa_token_authorized'):
        return None
    if user and user.get('must_change_password') and not password_change_allowed(path, request.method):
        if request.method == 'GET' and not _is_api_path(request.path):
            return redirect('/account?step=password')
        return jsonify({'error': {'code': 'password_change_required', 'message': 'Change your temporary password first.'}}), 403
    if user and _multiuser_layer is not None and not _multiuser_layer.alexa_access.enabled(user['id']):
        amazon_paths = ('/accounts/amazon', '/alexa/login', '/alexa/form_login', '/alexa/proxy',
                        '/alexa/status', '/alexa/devices', '/alexa/logout', '/alexa/volume', '/alexa/text_command',
                        '/alexa/proxy_login', '/alexa/proxy_check', '/alexa/proxy_cancel', '/alexa/amazon_signout')
        if any(path == prefix or path.startswith(prefix + '/') for prefix in amazon_paths):
            return jsonify(error={'code': 'alexa_access_disabled', 'message': 'Amazon access is disabled.'}), 403
    # The optional multi-user admin panel owns its own session/CSRF auth. Its
    # routes must not be blocked by the device API key middleware, but only
    # once the layer has actually registered itself.
    if (path == '/admin' or path.startswith('/admin/')) and app.extensions.get('multiuser'):
        return None
    # Keep diagnostics available to a valid owner key during a database outage.
    if (path == '/status' or path == '/api/status' or path.startswith('/api/status/')) and _valid_key_supplied():
        return None
    # An ended/removed guest must be able to observe revocation and clear its
    # own cookie. These routes disclose no room state without valid membership.
    if session.get('jam') and path in ('/api/jam/state', '/api/jam/leave'):
        if request.method not in ('GET', 'HEAD') and not request.is_json:
            return jsonify(error='Expected JSON.'), 401
        return None
    # Allow jam session endpoint for authenticated users and jam guests
    if path == '/api/jam/session' and (_logged_in() or _jam_guest()):
        return None
    # Allow jam home endpoint for authenticated users
    if path == '/api/jam/home' and _logged_in():
        return None
    if request.environ.get('musicbox.echo_capability'):
        return None
    if (_multiuser_layer is not None and _valid_key_supplied()
            and path in ('/armed_play', '/next_track', '/alexa/state_event', '/proxy')
            and not request.environ.get('musicbox.alexa_identity')
            and os.environ.get('ALLOW_LEGACY_SKILL_OWNER', '0') != '1'):
        return jsonify(error={'code': 'link_account_required', 'message': 'An authorized Alexa skill identity is required.'}), 403
    _ensure_db()
    # Let the shared shell renderer apply the same owner/jam/login policy as
    # the public root document. The SPA bypass accepts both the slash-less
    # canonical paths (`/album`) and their slashed variants (`/album/`) so a
    # pasted URL whose browser normalized the trailing slash still serves
    # the same shell instead of bouncing to /login. The exact `/history/`
    # path is intentionally NOT bypassed — that endpoint serves JSON for
    # the device and must keep going through API authorization so it
    # returns a machine-readable 401/JSON error on failure.
    if request.method in ('GET', 'HEAD') and _is_spa_document_path(request.path):
        return None
    if path in ('/.well-known/assetlinks.json', '/jam-room') or path in _PUBLIC_PATHS or any(request.path.startswith(p) for p in _PUBLIC_PREFIXES):
        return None
    # A guest may refresh the legacy /remote/ URL after the host revokes the
    # Jam. Handle that stale marker before normal auth redirects it to login.
    if (request.method in ('GET', 'HEAD') and path == '/remote' and
            not _logged_in() and session.get('jam') and not _jam_guest()):
        session.pop('jam', None)
        session.pop('jam_member', None)
        return _no_store(app.make_response((JAM_ENDED_HTML, 410)))
    if path in ('/audio', '/get_radio', '/queue_tracks', '/next_track'):
        token = request.headers.get('X-MusicBox-Audio-Token', '')
        if token and _audio_credentials.verify(token, path, _audio_session_valid, subject_valid=_audio_subject_valid):
            request.environ['musicbox.audio_scoped'] = True
            return None
    # A valid session cookie authorizes the remote page and its /alexa/* calls.
    if _logged_in() and _is_web_session_path(request.path):
        # Mutating requests must be JSON. A cross-site HTML form or plain
        # <script> fetch cannot set Content-Type: application/json without
        # triggering a CORS preflight that our lack of CORS headers would
        # fail, so this blocks classic CSRF against the cookie-authenticated
        # command endpoints without needing a token.
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            if not (request.content_type or '').startswith('application/json'):
                return jsonify({'error': 'unauthorized'}), 401
        return None
    # Let a revoked participant read the terminal state so its player can stop.
    if path == '/api/jam/state' and request.method == 'GET' and session.get('jam'):
        return None
    # Jam guests: a valid guest cookie authorizes only the play/search/read
    # subset in _jam_request_allowed. Same JSON-body CSRF rule as above.
    # Checked after _logged_in() so the owner opening their own jam link
    # keeps full access.
    if _jam_guest() and _jam_request_allowed(path):
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            if not (request.content_type or '').startswith('application/json'):
                return jsonify({'error': 'unauthorized'}), 401
        return None
    if not API_KEY:
        return jsonify({'error': {'code': 'unauthorized', 'message': 'Authentication required.'}}), 401
    supplied = request.args.get('key') or request.headers.get('X-Api-Key')
    if not _valid_key_supplied():
        # Device/skill endpoints must get a JSON error, never an HTML redirect.
        if _is_api_path(request.path):
            # Keep API/device auth failures machine-readable and distinguish
            # a missing web session from an invalid API key. The browser uses
            # this code to avoid calling every unrelated 401 "session expired".
            supplied_key = request.args.get('key') or request.headers.get('X-Api-Key')
            if _is_web_session_path(request.path) and path not in ('/audio', '/get_radio') and not supplied_key:
                return jsonify({'error': {
                    'code': 'web_session_required',
                    'message': 'Web session required.'
                }}), 401
            return jsonify({'error': {'code': 'unauthorized', 'message': 'unauthorized',
                                            'retryable': False}}), 401
        # Let browser document misses reach Flask's 404 handler. This keeps a
        # typo such as /not-a-real-page from being mistaken for an auth failure
        # and lets the user see the helpful 404 page before its safe /home
        # redirect. Known browser routes still pass through their normal
        # handler and login policy.
        if request.method in ('GET', 'HEAD'):
            return None
        return redirect('/login/')
    return None


# v3.1: Rate limit check - runs after auth but before the actual handler.
@app.before_request
def _check_rate_limit():
    path = request.path.rstrip('/') or '/'
    group = _rate_limit_group(path)
    if group == 'static':
        return None
    if (path == '/api/app/events/snapshot' and request.remote_addr == '127.0.0.1'
            and request.headers.get('X-MusicBox-Internal-Snapshot') == '1'):
        return None
    if group == 'proxy' and request.args.get('segment') and request.args.get('hls'):
        group = 'cached_audio'
    if group == 'audio':
        group = _audio_delivery_rate_group(request.args.get('video_id'), request.headers.get('X-MusicBox-Download') == '1')
    max_req, window = _RATE_LIMITS.get(group, _RATE_LIMITS['default'])
    if max_req <= 0:
        return None
    # Not remote_addr: behind Caddy that is one container address shared by every
    # visitor, which would make this a per-service budget instead of per-client.
    ip = _client_ip() or 'unknown'
    if group == 'jam_sync':
        ip = ip + ':' + str(session.get('jam_member') or _jam_identity_id() or 'owner')
    elif _logged_in() and isinstance(session.get('sid'), str):
        ip = 'session:' + session['sid']
    allowed, retry_after = _rate_limiter.check(ip, group, max_req, window)
    if not allowed:
        resp, _ = error_response(f'Rate limit exceeded. Try again in {retry_after}s.',
                                 429, retryable=True)
        resp.status_code = 429
        resp.headers['Retry-After'] = str(retry_after)
        logger.warning('[rate-limit] %s %s from %s exceeded (%s, retry-after=%s)',
                       request.method, path, ip, group, retry_after)
        return resp
    return None

# ---- v3.1: Rate limiter (sliding window, per-IP/endpoint) ----
import collections
import time as _time_mod


# ---- v3.1: Retry helper for transient ytmusicapi / external failures ----
def _with_retry(fn, max_retries=2, delay=1.0, backoff=2.0, exceptions=(Exception,)):
    """Call fn with retry on transient failures. Returns (result, error)."""
    last_error = None
    for attempt in range(max_retries + 1):
        try:
            return fn(), None
        except exceptions as e:
            last_error = e
            if attempt < max_retries:
                _time_mod.sleep(delay * (backoff ** attempt))
    return None, str(last_error) if last_error else 'unknown error'


from catalog_clients import CatalogClients, credential_stamp as _credential_stamp

_catalog_clients = CatalogClients(_operational)


def _get_ytmusic():
    return _catalog_clients.public(YTMusic)


from feed_cache import FeedCache

_home_cache = FeedCache(force_after=30, wait=8)
_recs_cache = FeedCache(force_after=60)

_youtube_credentials = YouTubeCredentialStore(
    os.path.join(os.path.dirname(os.path.abspath(DB_FILE)), 'youtube_auth'),
    lambda: os.environ.get("YTMUSIC_AUTH_FILE") or "headers_auth.json",
)


def _current_identity():
    """Whose playback state and provider credentials this call belongs to."""
    return _PLAYER_IDENTITY.get() or _OWNER_IDENTITY


def _bg_thread(target, args=(), name=None):
    """Run a background job as the account that asked for it.

    `threading.Thread` does not copy the identity contextvar, so an unbound
    worker reads and writes the *owner's* now-playing and the owner's YouTube
    session. Every job that touches playback has to carry its caller instead."""
    return _spawn_for_identity(_current_identity(), target, args=args, name=name)


def _delayed(seconds, target, args=(), start=True):
    """Run `target` after a delay under the identity that scheduled it.

    A plain `threading.Timer` starts with no identity bound, so a deferred
    browser-close or retry would release the *owner's* output instead of the
    account that closed the tab."""
    identity = _current_identity()

    def run():
        _PLAYER_IDENTITY.set(identity)
        target(*args)

    timer = threading.Timer(seconds, run)
    timer.daemon = True
    if start:
        timer.start()
    return timer


def _mu_provider_secret(user_id, provider):
    """Decrypted provider payload for one account, or {} if there is none."""
    if _multiuser_layer is None or not user_id:
        return {}
    try:
        return _multiuser_layer.accounts.get_provider_secret(user_id, provider)
    except Exception:
        logger.exception('Provider credential lookup failed')
        return {}


def _write_browser_auth_file(headers_raw, dest):
    """Turn raw browser headers into a ytmusicapi auth JSON, atomically."""
    from ytmusicapi.auth.browser import setup_browser
    parent = os.path.dirname(os.path.abspath(dest))
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix='ytmusic-browser-', suffix='.json', dir=parent)
    os.close(fd)
    try:
        setup_browser(filepath=temp_path, headers_raw=normalize_browser_headers(headers_raw))
        os.replace(temp_path, dest)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


from local_library import LocalLibrary
_local_library_sync_lock = threading.Lock()


def _local_library():
    return LocalLibrary(get_db, _current_identity())


def _sync_local_library(identity):
    # A single bounded worker avoids one background thread per read/request.
    if identity == _SERVER_IDENTITY or not LocalLibrary(get_db, identity).pending():
        return
    if not _local_library_sync_lock.acquire(blocking=False):
        return
    def run():
        try:
            if _has_own_youtube_session(identity):
                LocalLibrary(get_db, identity).sync(_get_ytmusic_home(identity))
        except Exception:
            logger.exception('Staged Google library sync incomplete; retained for retry')
        finally:
            _local_library_sync_lock.release()
    _spawn_for_identity(identity, run, name='local-library-sync')


def _server_session_enabled():
    """Whether server download credentials and their keepalive are enabled.

    This switch controls the server download credential only. Personalized
    requests always require the requesting identity's own Google credential.
    """
    return os.environ.get('YOUTUBE_SERVER_SESSION', '1').strip().lower() not in {
        '0', 'false', 'no', 'off'}


def _server_session_auth_file(identity):
    """Download credentials must never authorize personalized API calls."""
    return None


def _has_server_session():
    """Whether the deployment's own Google session is saved on disk.

    ``_server_session_auth_file`` deliberately answers None for the server
    identity itself -- it exists to say what *other* identities may borrow. The
    admin card asks the narrower question, so it checks the file directly."""
    path = _youtube_credentials.path_for(_SERVER_IDENTITY)
    return bool(path and os.path.isfile(path))


def _yt_auth_file(identity):
    """This identity's auth JSON, rebuilt from its encrypted row if the file is gone.

    None means public catalog only. Server download credentials are never
    used for account data, even when YOUTUBE_SERVER_SESSION is enabled.

    The encrypted `user_provider_credentials` row is the source of truth for
    accounts; this file is a derived cache, so a restarted container or a restored
    backup needs no re-login."""
    path = _youtube_credentials.path_for(identity)
    if path and os.path.isfile(path):
        return path
    if path and identity != _OWNER_IDENTITY:
        headers_raw = _mu_provider_secret(account_user_id(identity), 'youtube').get('headers_raw')
        if headers_raw:
            try:
                _write_browser_auth_file(headers_raw, path)
                return path
            except Exception as exc:
                logger.warning('Could not rebuild the YouTube session for %s: %s', identity, exc)
    return None


def _download_cookie_path(identity=None):
    """Where *this* identity's download-cookie jar lives, whether or not it exists yet.

    The owner keeps the one file every existing install already used; accounts get a
    sibling per user, so an uploaded export is never shared with anyone else."""
    saved = download_cookies.saved_path()
    user_id = account_user_id(identity or _current_identity())
    if not user_id:
        return str(saved)
    return str(saved.with_name(f'download_cookies_{user_id}.txt'))


def _server_download_cookie_path():
    """The jar the keepalive writes for the deployment's own Google account."""
    return str(download_cookies.saved_path().with_name('download_cookies_server.txt'))


def _server_cookie_fallback():
    """The server's jar: the primary download credential for every other identity.

    None when the server-session switch is off or the jar is missing/unusable, in
    which case the caller may still have a jar of its own."""
    if not _server_session_enabled():
        return None
    path = _server_download_cookie_path()
    return path if download_cookies.is_usable(path) else None


def _discard_account_resolver(identity):
    """Close a resolver built on this account's own fallback jar.

    The shared server jar's worker is deliberately untouched: every other account
    plays through it, and stopping it would cold-start them all for one deletion.
    A worker keyed by the account's private jar has no other user."""
    _youtube_resolvers.discard(_download_cookie_path(identity))


def _has_own_youtube_session(identity):
    """Whether this identity has a YouTube session of its own on disk."""
    path = _youtube_credentials.path_for(identity)
    return bool(path and os.path.isfile(path))


def _youtube_renewal_identity(identity):
    """Personalized operations may renew only the requesting identity."""
    return identity


def _ytmusic_client_from_auth(auth_file):
    """Build a client for one auth file, degrading to anonymous when unusable."""
    if not auth_file:
        return YTMusic()
    try:
        with open(auth_file, 'r') as _f:
            _raw = _f.read(512)
        if _raw.strip().startswith('{') and '"access_token"' in _raw:
            logger.warning("Stale OAuth token detected in %s — OAuth support removed, "
                           "only browser headers work. Renaming to %s.deprecated",
                           auth_file, auth_file)
            shutil.move(auth_file, auth_file + '.deprecated')
            return YTMusic()
        return YTMusic(auth=auth_file)
    except Exception as e:
        logger.warning(f"Failed to initialize authenticated YTMusic: {e}. Falling back to anonymous.")
        return YTMusic()


_liked_songs_registry = _PlayerStateRegistry(lambda identity: LikedSongsCache())


def _liked_cache(identity=None):
    return _liked_songs_registry.state_for(identity or _current_identity())


def _get_ytmusic_home(identity=None):
    """Get only this account's provider session, on this worker thread."""
    return _catalog_clients.account(
        identity or _current_identity(), _yt_auth_file, _ytmusic_client_from_auth,
        lambda account: _liked_cache(account).clear(),
    )


def _get_ytmusic_radio():
    """Seeded recommendations use the listener's session, then download auth.

    The shared session is allowed only for this recommendation request; account
    library, likes, history and home APIs continue to use their own credentials.
    """
    identity = _current_identity()
    if _yt_auth_file(identity):
        return _get_ytmusic_home(identity)
    # Use the same cookie export as audio downloading. It can be replaced
    # independently of the server's saved browser headers.
    path = Supporting.get_ytdlp_cookies_file()
    if path:
        try:
            from radio_auth import cookie_headers
            return YTMusic(auth=cookie_headers(path))
        except Exception:
            logger.warning('Recommendation download credentials are unavailable')
    if _server_session_enabled() and _has_server_session():
        return _get_ytmusic_home(_SERVER_IDENTITY)
    return _get_ytmusic()


def _ytmusic_client_is_authenticated(yt_home):
    """Verify browser auth using YouTube Music's active-account marker."""
    auth_type = str(getattr(yt_home, 'auth_type', 'UNAUTHORIZED'))
    if "UNAUTHORIZED" in auth_type:
        return False
    if "BROWSER" in auth_type:
        return browser_client_is_signed_in(yt_home)
    return True


def _ytmusic_is_authenticated(identity=None):
    """Return whether *this* identity's YouTube Music account is currently usable."""
    return _ytmusic_client_is_authenticated(_get_ytmusic_home(identity))


def _catalog_client():
    """The client to browse the catalog with for whoever is asking.

    Jam guests stay anonymous; a signed-in account gets its own YouTube Music session,
    or the anonymous client when it has not connected one yet."""
    if _jam_guest():
        return _get_ytmusic()
    return _get_ytmusic_home()


def _signed_in_catalog_client():
    """Like _catalog_client, but insists on a usable session.

    Reads that only make sense for a logged-in account (history, "liked", the account
    menu) use this: an expired credential falls back to the anonymous client instead of
    issuing a call YouTube will reject."""
    if _jam_guest() or not _ytmusic_is_authenticated():
        return _get_ytmusic()
    return _get_ytmusic_home()


def _invalidate_youtube_auth_caches(identity=None):
    """Drop one identity's authenticated clients and personalized feeds."""
    identity = identity or _current_identity()
    _liked_cache(identity).clear()
    _catalog_clients.invalidate(identity)
    _home_cache.drop(identity)
    _recs_cache.drop(identity)


def _remember_youtube_session(identity, headers_raw):
    """Keep an account's own session encrypted at rest, as the source of truth."""
    user_id = account_user_id(identity)
    if _multiuser_layer is None or not user_id:
        return
    try:
        _multiuser_layer.accounts.set_provider_credentials(
            None, user_id, 'youtube',
            {'headers_raw': normalize_browser_headers(headers_raw)},
            {'kind': 'browser_headers'})
    except Exception:
        logger.exception('Could not store the YouTube session for %s', identity)


def _promote_youtube_browser_headers(headers, identity=None):
    identity = identity or _current_identity()
    from ytmusicapi.auth.browser import setup_browser
    auth_file = _youtube_credentials.path_for(identity)
    if not auth_file:
        raise ValueError("This identity has no YouTube Music credential store.")
    promote_browser_headers(headers, auth_file, setup_browser,
                            lambda path: YTMusic(auth=path))
    # The owner's credential stays the plain file it has always used; accounts are
    # encrypted in the database and the file is only a cache of that row.
    _remember_youtube_session(identity, headers)
    _invalidate_youtube_auth_caches(identity)
    _sync_local_library(identity)


_youtube_browser_controller = BrowserController(
    os.environ.get("YT_BROWSER_SERVICE_URL", "http://youtube-browser:8765"),
    os.environ.get("YT_BROWSER_CONTROL_TOKEN", ""),
    timeout=float(os.environ.get("YT_BROWSER_CONTROL_TIMEOUT", "10")),
)
_youtube_browser_sessions = YouTubeBrowserSessionManager(
    _youtube_browser_controller, _promote_youtube_browser_headers,
    _invalidate_youtube_auth_caches,
    lease_ttl=float(os.environ.get("YT_BROWSER_LEASE_TTL", "300")),
    refresh_timeout=float(os.environ.get("YT_BROWSER_REFRESH_TIMEOUT", "45")),
    refresh_cooldown=float(os.environ.get("YT_BROWSER_REFRESH_COOLDOWN", "300")),
)


def _mail_outbox_dir():
    """Where the optional multiuser layer writes unsent mail; used when it is off."""
    return os.path.join(os.path.dirname(os.path.abspath(DB_FILE)), 'mail-outbox')


def _alert_time(timestamp):
    return time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(timestamp)) if timestamp else ''


def _send_youtube_login_alert(outcome, detail, reason, snapshot):
    """Mail the operator once per distinct problem; the caller throttles repeats.

    Sent through the same Mailer the account emails use, so a deployment that can
    sign people up can also tell its operator that the shared session died. The
    message carries a description of the page Google stopped on, never a
    password, a code or a cookie.
    """
    recipient = (os.environ.get(youtube_auto_login.ENV_ALERT_TO) or '').strip()
    if not recipient:
        logger.warning('YouTube sign-in failed and no alert recipient is configured.')
        return
    from multiuser.mailer import Mailer, render_alert_email
    app_name = (getattr(getattr(_multiuser_layer, 'config', None), 'app_name', '')
                or os.environ.get('MULTIUSER_APP_NAME') or 'Music Box')
    failures = int(snapshot.get('consecutive_failures') or 0)
    for_user = reason.split(':', 1)[1] if reason.startswith('admin:') else ''
    if for_user:
        heading = 'YouTube Music sign-in for an account failed'
        intro = ('An administrator started an automatic sign-in for %s, and it stopped '
                 'before a session was created. Nothing was linked for that account.'
                 % for_user)
    else:
        heading = 'Automatic YouTube Music sign-in failed'
        intro = ('The server could not renew the YouTube Music session that every account '
                 'without its own connection borrows. Those accounts stay on the public '
                 'catalogue until a sign-in succeeds.')
    text, html = render_alert_email(
        app_name=app_name,
        heading=heading,
        intro=intro,
        rows=(
            ('What happened', youtube_auto_login.describe_outcome(outcome)),
            ('Detail', detail),
            ('Google account', _youtube_server_login.account.email),
            ('Started for', for_user),
            ('Consecutive failures', ('%d in a row' % failures) if failures else ''),
            ('Next automatic attempt', _alert_time(snapshot.get('next_attempt_at'))),
        ),
        note=('A password, code, captcha or phone prompt can only be finished by a person: '
              'open the admin panel and run the desktop sign-in for the account that needs it.'),
        footer=('Triggered by %s.' % reason) if reason else '',
    )
    result = Mailer.from_env(default_outbox_dir=_mail_outbox_dir()).send(
        recipient, f'{app_name}: YouTube Music sign-in needs attention', text, html)
    if not result.ok:
        logger.warning('YouTube sign-in alert was not delivered: %s', result.detail)


def _write_cookie_jar(raw, destination):
    """Atomically replace a download-cookie jar with a captured browser export."""
    destination = str(destination)
    parent = os.path.dirname(os.path.abspath(destination))
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix='.captured-cookies-', dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(raw.strip() + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_path, 0o600)
        # No network probe here: this runs after a sign-in the sidecar has already
        # validated, and a yt-dlp sample download would fight the manual upload flow
        # for the probe lock. A jar with no live YouTube cookie is still refused.
        if not download_cookies.inspection(temp_path).get('youtube_active'):
            raise ValueError('The captured browser export had no live YouTube cookies')
        os.replace(temp_path, destination)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _write_server_cookie_jar(raw):
    """The jar that stands in for accounts with no download cookies of their own."""
    _write_cookie_jar(raw, download_cookies.saved_path().with_name('download_cookies_server.txt'))


def _save_server_session(headers, cookies):
    """Promote an automated login into the session every unlinked player reads.

    Deliberately not `_promote_youtube_browser_headers`: that one records an
    encrypted account row, and the server's own login must never become somebody's
    linked account. `server.json` and `download_cookies_server.txt` are the only
    files this writes, so a renewal cannot overwrite a person's session.
    """
    path = _youtube_credentials.path_for(_SERVER_IDENTITY)
    if not path:
        raise ValueError('The server identity has no credential path')
    from ytmusicapi.auth.browser import setup_browser
    promote_browser_headers(headers, path, setup_browser, lambda candidate: YTMusic(auth=candidate))
    if cookies:
        _write_server_cookie_jar(cookies)
    else:
        logger.warning('Signed in, but the automated capture carried no download cookies')
    _invalidate_youtube_auth_caches(_SERVER_IDENTITY)
    logger.info('The server YouTube Music session was renewed automatically')


# The automated ladder waits on Google's own pacing (a challenge page can take a
# while to paint), so it needs a longer control timeout than a human-driven call.
_youtube_auto_login_controller = BrowserController(
    os.environ.get("YT_BROWSER_SERVICE_URL", "http://youtube-browser:8765"),
    os.environ.get("YT_BROWSER_CONTROL_TOKEN", ""),
    timeout=float(os.environ.get("YT_BROWSER_AUTO_LOGIN_TIMEOUT", "120")),
)

_youtube_server_login = youtube_auto_login.GoogleAutoLogin.from_env(
    _youtube_auto_login_controller,
    on_session=_save_server_session,
    alert=_send_youtube_login_alert,
)

_BROWSER_AS_SALT = 'musicbox.browser-signin-as'
_BROWSER_AS_MAX_AGE = 1800


def _browser_as_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(app.secret_key, salt=_BROWSER_AS_SALT)


def issue_browser_as_token(admin_identity, target_identity):
    """A short-lived, signed permission to drive one account's sign-in profile."""
    return _browser_as_serializer().dumps({'admin': admin_identity,
                                           'target': target_identity})


def _identity_account_id(identity):
    """The users-table id behind a player identity, including the owner slot."""
    if identity == _OWNER_IDENTITY:
        return _owner_row_id()
    return account_user_id(identity)


def _browser_as_target():
    """The account whose sign-in profile this request may drive, if a token says so.

    Narrow on purpose: only `_browser_owner_id` consults this, so nothing outside
    the sign-in browser ever runs as the other account. The token cannot be
    replayed by anyone else (it names the admin it was minted for), cannot point
    at the owner slot, and stops working when the admin no longer manages the
    account.
    """
    token = request.args.get('as') or ''
    if not token or _multiuser_layer is None:
        return None
    try:
        data = _browser_as_serializer().loads(token, max_age=_BROWSER_AS_MAX_AGE)
    except Exception:
        return None
    admin = str(data.get('admin') or '')
    target = str(data.get('target') or '')
    if not admin or admin != _current_identity() or not target.startswith('user:'):
        return None
    actor = _mu_web_identity()
    user_id = account_user_id(target)
    if not actor or not user_id or actor.get('id') != _identity_account_id(admin):
        return None
    try:
        from multiuser.accounts import AccountService
        target_user = _multiuser_layer.accounts.get_user(user_id)
    except Exception:
        logger.exception('Could not validate an admin sign-in target')
        return None
    if not target_user or not AccountService.can_manage_user(actor, target_user):
        return None
    if _player_identity_for_user_id(target_user['id'], target_user.get('role')) != target:
        return None
    return target


class _YouTubeAdminHooks:
    """The only YouTube surface the admin blueprint is allowed to call."""

    @staticmethod
    def server_status():
        state = dict(_youtube_server_login.status())
        state['last_success_at'] = _alert_time(state.get('last_success'))
        state['last_attempt_at'] = _alert_time(state.get('last_attempt'))
        state['next_attempt_at_text'] = _alert_time(state.get('next_attempt_at'))
        state['alerted_at_text'] = _alert_time(state.get('alerted_at'))
        state['outcome_text'] = (
            youtube_auto_login.describe_outcome(state['last_outcome'])
            if state.get('last_outcome') else '')
        state['server_session'] = _has_server_session()
        state['fallback_enabled'] = _server_session_enabled()
        state['alert_configured'] = bool(
            (os.environ.get(youtube_auto_login.ENV_ALERT_TO) or '').strip())
        return state

    @staticmethod
    def start_server_signin():
        if not _youtube_server_login.enabled or not _youtube_server_login.account.configured:
            return 'unavailable'
        threading.Thread(
            target=_youtube_server_login.sign_in,
            kwargs={'profile_key': _SERVER_IDENTITY, 'reason': 'on_demand'},
            daemon=True, name='youtube-server-signin').start()
        return 'started'

_server_renewal_pending = threading.Event()


def _request_server_session_renewal():
    """Queue one automated renewal after a request found the shared session dead."""
    if _server_renewal_pending.is_set():
        return
    _server_renewal_pending.set()

    def run():
        try:
            _youtube_server_session_tick()
        except Exception:
            logger.exception('On-demand YouTube session renewal failed')
        finally:
            _server_renewal_pending.clear()

    threading.Thread(target=run, daemon=True, name='youtube-server-renewal').start()


def _youtube_server_session_tick():
    """One keepalive decision: renew only a shared session that is actually unusable.

    Checking the live session -- not a stored expiry -- is what catches the deaths
    a clock cannot predict: a password change, Google's risk challenge, a cookie
    reset. An unconfigured account or a switched-off deployment costs one cheap
    check and no mail.
    """
    if not _server_session_enabled():
        logger.info('YouTube server keepalive: automatic fallback session is switched off')
        return None
    if not _youtube_server_login.account.configured or not _youtube_server_login.enabled:
        logger.info('YouTube server keepalive: no server Google account configured '
                    'or automatic sign-in is off')
        return None
    if _ytmusic_is_authenticated(_SERVER_IDENTITY):
        logger.info('YouTube server keepalive: the saved server session still works')
        return None
    if not _youtube_server_login.log.due():
        # The backoff after a failure is a promise to Google as much as to us: a
        # locked or captcha'd account must not be knocked on every interval.
        logger.info('YouTube server keepalive: waiting out the retry backoff')
        return None
    logger.info('YouTube server keepalive: renewing the server session now')
    _PLAYER_IDENTITY.set(_SERVER_IDENTITY)
    return _youtube_server_login.sign_in(_SERVER_IDENTITY, reason='scheduled')


def _youtube_server_session_loop():
    """Keep the deployment's own YouTube Music session alive without a human."""
    start = max(0.0, float(os.environ.get('YOUTUBE_SERVER_KEEPALIVE_START', '120')))
    interval = max(600.0, float(os.environ.get('YOUTUBE_SERVER_KEEPALIVE_SECONDS', '21600')))
    logger.info('YouTube server keepalive started (first check in %ds, then every %ds)',
                int(start), int(interval))
    if start:
        time.sleep(start)
    while True:
        try:
            _youtube_server_session_tick()
        except Exception:
            # The tick has already recorded and reported its own failure; anything
            # reaching here is a bug in the check itself and must not kill the loop.
            logger.exception('YouTube server keepalive pass failed')
        time.sleep(interval)


def start_youtube_server_keepalive():
    """Start the keepalive once, from the real server entry point.

    Started by `serve.py` rather than on import: a test process imports this module
    dozens of times and must never sign into Google as a side effect, and the
    sidecar's single Chromium is a shared resource worth not touching by accident.
    """
    global _youtube_keepalive_thread
    with _youtube_keepalive_guard:
        if _youtube_keepalive_thread is not None and _youtube_keepalive_thread.is_alive():
            return _youtube_keepalive_thread
        _youtube_keepalive_thread = threading.Thread(
            target=_youtube_server_session_loop, daemon=True,
            name='youtube-server-keepalive')
        _youtube_keepalive_thread.start()
        return _youtube_keepalive_thread


_youtube_keepalive_guard = threading.Lock()
_youtube_keepalive_thread = None


def _forget_player_identity(identity):
    """Drop every in-process holder that belongs to one identity.

    Deleting the database row cannot reach these: a queue, an output lease, a
    volume cache, a resolver worker and an Amazon session all live in dicts keyed
    by the identity string, and an identity is a uuid that could be issued to a
    different person one day.

    The queue-sync timer is cancelled *before* its slot is discarded -- a Timer
    left armed would fire seconds later under a rebound identity and drive some
    other account's Echo. That half lives in ``_drop_alexa_state`` so a provider
    disconnect can reuse it without touching playback.
    """
    _drop_alexa_state(identity)
    with _playlist_tracks_cache_lock:
        for key in list(_playlist_tracks_cache):
            if isinstance(key, tuple) and key[0] == identity:
                _playlist_tracks_cache.pop(key, None)
    for registry in (_player_registry, _playback_revisions, _playback_output_registry, _volume_registry,
                     _playback_failover_registry, _mobile_devices_registry):
        registry.discard(identity)
    # The browser manager's own record, dropped rather than revoked: revoking
    # would re-create the entry it is meant to clear and fire a network close.
    _youtube_browser_sessions.forget(identity)
    _youtube_streams.discard(identity)
    _discard_account_resolver(identity)
    _invalidate_youtube_auth_caches(identity)


def _forget_account_artifacts(user_id, scopes=('all',)):
    """Erase the artifacts one or more providers left outside the database.

    Runs after the row is gone, so it works from the id alone -- which is exactly
    why the playback identity is the literal ``'user:' + id`` and not
    ``_player_identity_for_user_id``: that helper maps the *bootstrap owner's* row
    onto ``'owner'``, and after the row is deleted it could hand the human's own
    artifacts to a purge.

    ``scopes`` is any of ``youtube``, ``amazon`` and ``all``. A disconnect passes
    the one provider it removed; only ``all`` touches the playback tombstone and
    the shared player registries, because disconnecting a provider must not freeze
    a live account's queue or release the output it is playing on.

    Returns the steps that failed. Removing secrets at rest has to succeed or be
    retried; the in-process drops are best effort because a restart clears them.
    """
    user_id = str(user_id or '')
    identity = 'user:' + user_id
    if not user_id or account_user_id(identity) != user_id:
        logger.error('Refusing to purge artifacts for %r: not an account id', user_id)
        return ['identity']
    wanted = {scope for scope in scopes if scope in _ARTIFACT_SCOPES}
    if not wanted:
        return []
    purge_all = 'all' in wanted
    purge_youtube = purge_all or 'youtube' in wanted
    purge_amazon = purge_all or 'amazon' in wanted
    failures = []

    if purge_all:
        try:
            LocalLibrary(get_db, identity).purge()
        except Exception as exc:
            failures.append('staged library: %s' % exc)
        # First, and before anything that could still write: the tombstone makes
        # this identity unreadable and unwritable, so a heartbeat already in flight
        # cannot re-create the snapshot row a moment after it was deleted.
        try:
            _playback_store.tombstone(identity, account_purge.TOMBSTONE_SECONDS)
        except (sqlite3.Error, OSError, ValueError) as exc:
            failures.append('playback: %s' % exc)

        try:
            _forget_player_identity(identity)
        except Exception:
            logger.exception('Could not drop in-process state for account %s', user_id)

    if purge_youtube:
        for label, remove, path in (
            ('youtube auth', lambda: _youtube_credentials.remove(identity),
             _youtube_credentials.path_for(identity)),
            ('download cookies', lambda: account_purge.remove_file(_download_cookie_path(identity)),
             _download_cookie_path(identity)),
        ):
            try:
                remove()
            except Exception as exc:
                failures.append('%s: %s' % (label, exc))
                continue
            if path and os.path.exists(path):
                # The helpers report "nothing was there", so existence is the only
                # honest answer to "is the secret gone".
                failures.append('%s: still present' % label)

        # The live session and the Home cache are per identity; leaving them behind
        # would let the next request keep browsing with a credential we just deleted.
        _youtube_streams.discard(identity)
        _discard_account_resolver(identity)
        _invalidate_youtube_auth_caches(identity)

        try:
            result = _youtube_browser_sessions.controller.call(
                '/profile/delete', 'POST', {'profile': user_id})
        except Exception as exc:
            failures.append('browser profile: %s' % exc)
        else:
            if not isinstance(result, dict) or 'deleted' not in result:
                # A browser still holding the profile answers 409; the sweeper will
                # come back for it once Chromium has let go.
                failures.append('browser profile: %s' % (result or 'no answer'))

    if purge_amazon:
        try:
            alexa_remote.purge_cookie_dir(identity)
        except Exception as exc:
            failures.append('alexa cookies: %s' % exc)
        else:
            if os.path.exists(alexa_remote.cookie_dir_for(identity)):
                failures.append('alexa cookies: still present')

        try:
            _jam_close_all(user_id)
        except Exception as exc:
            # A jam token outliving its account would let a stranger keep conducting
            # a listening session, so this is retried like the files.
            failures.append('jam: %s' % exc)

        _drop_alexa_state(identity)

    if failures:
        logger.error('Purge of account %s (%s) incomplete: %s',
                     user_id, ','.join(sorted(wanted)), '; '.join(failures))
    return failures


_ARTIFACT_SCOPES = ('youtube', 'amazon', 'all')


def _drop_alexa_state(identity):
    """Drop the Alexa-side holders for one identity without touching playback.

    The queue-sync timer is cancelled before its slot is discarded: a Timer left
    armed would fire seconds later and drive an Echo for a provider that is gone.
    """
    # Cancel dispatch timers before discarding their account slots. A timer
    # already running is also fenced by the retired account's play intent.
    with _pending_dispatch_registry.lock_for(identity):
        pending = _pending_dispatch_registry.peek(identity) or {}
        for entry in pending.values():
            entry['timer'].cancel()
        pending.clear()
    for registry in (_armed_plays_registry, _play_intent_registry,
                     _pending_dispatch_registry, _trigger_inflight_registry):
        registry.discard(identity)
    timer = None
    with _player_registry.lock_for(identity):
        slot = _alexa_queue_sync_slot_registry.peek(identity)
        timer = slot.get('timer') if slot else None
        if timer is not None:
            slot['timer'] = None
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            logger.exception('Could not cancel a queued Alexa sync for a deleted account')
    _alexa_volume_dispatch.cancel_identity(identity)
    for registry in (_alexa_volume_grace_registry, _alexa_queue_decisions_registry,
                     _alexa_queue_sync_slot_registry, alexa_remote._remote_registry):
        registry.discard(identity)


def _purge_account_artifacts(user_id):
    """Everything a deleted account held: the full purge, both providers."""
    return _forget_account_artifacts(user_id, ('all',))


_pending_purges = account_purge.PendingPurges(get_db)


def _purge_account_artifacts_hook(user_id):
    """What the account layer calls after deleting a row: purge, or queue it."""
    failures = _purge_account_artifacts(user_id)
    if failures and not _pending_purges.record(user_id, '; '.join(failures)):
        logger.error('Account %s artifacts could not be removed and will not be retried', user_id)


def _provider_artifact_hook(user_id, provider):
    """What the account layer calls after a disconnect: erase that provider's secrets.

    Returns the steps that could not be finished. A failure here is not queued for
    the delete sweeper: the account still exists, so the next disconnect (or the
    next delete) is the natural retry, and the caller tells the person what is
    still there instead of claiming success.
    """
    return _forget_account_artifacts(user_id, (provider,))


def _account_purge_sweep():
    """One pass over the retry queue. Returns the accounts whose purge finished."""
    settled = []
    for user_id in _pending_purges.due():
        try:
            failures = _forget_account_artifacts(
                user_id, _pending_purges.scopes_of(user_id))
        except Exception as exc:
            failures = [str(exc)]
            logger.exception('Purge sweep failed for account %s', user_id)
        if not failures:
            _pending_purges.done(user_id)
            settled.append(user_id)
            continue
        if not _pending_purges.record(
                user_id, '; '.join(failures),
                scope=','.join(_pending_purges.scopes_of(user_id))):
            logger.error('Stopped retrying the purge of account %s', user_id)
    return settled


_account_purge_stop = threading.Event()


def _account_purge_sweeper():
    """Finish the purges a delete request could not complete.

    Sits next to the YouTube auth keepalive for the same reason: the work outlives
    the request that caused it, and an unfinished purge is a privacy failure rather
    than a cosmetic one.
    """
    interval = max(15.0, float(os.environ.get('ACCOUNT_PURGE_SWEEP_SECONDS', '60')))
    while not _account_purge_stop.wait(interval):
        _account_purge_sweep()
        try:
            if _multiuser_layer is not None:
                _multiuser_layer.db.maintain()
        except Exception:
            logger.exception('Account database expiry maintenance failed; will retry')


def _youtube_auth_proactive_loop():
    """Occasionally validate each saved browser auth before its user needs it."""
    interval = max(900.0, float(os.environ.get("YT_BROWSER_PROACTIVE_INTERVAL", "21600")))
    while True:
        time.sleep(interval)
        # Threads do not inherit a request identity, so this loop names the
        # identity explicitly for every credential it touches.
        for identity in _youtube_credentials.identities():
            _PLAYER_IDENTITY.set(identity)
            try:
                if not _ytmusic_is_authenticated(identity):
                    _youtube_browser_sessions.refresh(identity, wait=False)
            except Exception:
                # Probe failures are intentionally quiet and bounded by the
                # manager cooldown; the normal status endpoint remains authoritative.
                logger.debug("Proactive YouTube auth check could not complete for %s", identity)


threading.Thread(target=_youtube_auth_proactive_loop, daemon=True,
                 name="youtube-auth-proactive").start()


def _with_youtube_auth_renewal(operation, identity=None):
    """Run a personalized operation with at most one renewal of the session it reads."""
    identity = identity or _current_identity()
    target = _youtube_renewal_identity(identity)
    try:
        return _youtube_browser_sessions.call_with_one_refresh(operation, target)
    except Exception:
        if target == _SERVER_IDENTITY and identity != _SERVER_IDENTITY:
            # The borrowed session could not be reloaded from the saved profile; the
            # automated sign-in is the only thing that can put a fresh one there.
            _request_server_session_renewal()
        raise


def _yt_call(method, *args, timeout=15, **kwargs):
    """Call a YTMusic method with retry. Returns (result, error)."""
    yt = _get_ytmusic()
    fn = getattr(yt, method, None)
    if fn is None:
        return None, f'unknown method: {method}'
    return _with_retry(
        lambda: fn(*args, **kwargs),
        max_retries=1,
        delay=0.5,
        exceptions=(Exception,),
    )


class _RateLimiter:
    """Sliding-window rate limiter. Limits requests per (ip, endpoint_group)
    within a window of `window_seconds`. Returns (allowed, retry_after_seconds)."""
    def __init__(self):
        self._buckets = collections.defaultdict(list)
        self._lock = threading.Lock()

    def check(self, ip: str, group: str, max_requests: int, window_seconds: int = 60):
        now = _time_mod.time()
        key = (ip, group)
        with self._lock:
            bucket = self._buckets[key]
            # Prune expired entries
            cutoff = now - window_seconds
            while bucket and bucket[0] < cutoff:
                bucket.pop(0)
            if len(bucket) >= max_requests:
                retry_after = int(bucket[0] + window_seconds - now) + 1
                return False, retry_after
            bucket.append(now)
            return True, 0

_rate_limiter = _RateLimiter()

# Rate limit config: (max_requests, window_seconds) per endpoint group
_RATE_LIMITS = {
    'api':      (120, 60),    # /alexa/*, /api/* - general API
    'proxy':    (30, 60),     # /proxy/ - expensive audio downloads
    'cached_download': (600, 60), # Bulk offline copies cannot consume foreground stream range reads.
    'cached_audio': (600, 60), # Disk-only range reads and album downloads are inexpensive.
    'audio':    (60, 60),     # /audio/ - app audio (searches, info and downloads)
    'jam_sync': (240, 60), # Room reads and presence have a separate per-participant budget.
    'shared_playback': (600, 60), # Bounded browser watchers and phone leases can share one NAT.
    'poll':     (600, 60),   # 500ms foreground feedback, including controllers sharing a NAT.
    'static':   (0, 0),       # No limit for static assets
    'browser_session': (0, 0), # Owner-only noVNC/session polling is frequent
    'default':  (300, 60),    # Catch-all
}

def _audio_delivery_rate_group(video_id, download=False):
    # Only complete server-cached files get the burst budget. Cold downloads keep their limit.
    if _valid_video_id(video_id) and _youtube_stream_for().current.has(video_id):
        return 'cached_download' if download else 'cached_audio'
    return 'audio'


def _rate_limit_group(path: str) -> str:
    if path.startswith('/static/') or path in ('/manifest.webmanifest', '/service-worker.js'):
        return 'static'
    if path == '/proxy' or path.startswith('/proxy'):
        return 'proxy'
    if path == '/audio' or path.startswith('/audio/'):
        return 'audio'
    if path in ('/api/jam/state', '/api/jam/presence'):
        return 'jam_sync'
    if path in ('/api/app/output', '/api/app/queue', '/api/app/devices', '/api/app/events/snapshot'):
        return 'shared_playback'
    if path.startswith('/api/youtube/browser-session/'):
        return 'browser_session'
    # `path` arrives with its trailing slash already stripped, so match the
    # bare endpoint (the SSE stream keeps its own suffix and stays in 'api').
    if path.startswith('/alexa/now_playing') and 'stream' not in path:
        return 'poll'
    if path.startswith('/alexa/') or path.startswith('/api/'):
        return 'api'
    return 'default'



_echo_hls = EchoHLS()
_hls_jobs = AudioJobs(workers=2, prefetch_workers=1, prefetch_capacity=3)
_RESOLVE_CONCURRENCY = 4
_PREFETCH_CONCURRENCY = 2
_audio_jobs = AudioJobs(workers=_RESOLVE_CONCURRENCY, prefetch_workers=_PREFETCH_CONCURRENCY)

# Permanently-unavailable video ids (deleted, privated, etc.). Keyed by
# video_id -> timestamp so they expire after a TTL (in case a video is
# restored or the original yt-dlp error was transient after all).
_dead_video_ids = {}
_dead_video_ids_lock = threading.Lock()
_DEAD_VIDEO_TTL = 3600  # 1 hour

# Videos that failed every client profile without any client reporting a
# recognized permanent-unavailable string (e.g. SSL/TLS resets, SABR-only
# format errors, "only images available"). These are usually transient
# server-/extractor-side issues (VPN blip, YouTube edge reset, yt-dlp not yet
# patched for a new streaming rollout) rather than proof the video is gone,
# so they get a much shorter TTL than `_dead_video_ids` and the playback
# watchdog treats a hit the same as a dead video: skip and auto-advance
# instead of leaving the Echo on dead air for minutes on every retry.
_flaky_video_ids = {}
_flaky_video_ids_lock = threading.Lock()
_FLAKY_VIDEO_TTL = 300  # 5 minutes

# yt-dlp stderr strings that mean the video does not exist and can never be
# downloaded (as opposed to transient auth, bot-challenge, age-verification,
# or network/rate-limit issues — those must fall through to the next client).
#
# IMPORTANT: "Sign in to confirm you're not a bot" is YouTube's bot-detection
# challenge on datacenter IPs and happens for *fully available* videos. It is
# NOT a permanent-failure signal. Marking those videos as dead caches them for
# `_DEAD_VIDEO_TTL` and every subsequent play returns 200 in ~2ms without
# actually streaming audio. Do not add it back to this list. The client-profile
# fallback loop (default -> android_vr -> web -> tv) is the right place to
# recover from it.
_VIDEO_UNAVAILABLE_ERRORS = [
    'Video unavailable',
    'This video is not available',
    'Private video',
    'This video is private',
    'This video has been removed',
]


# yt-dlp stderr strings that mean YouTube is throttling *this server* rather
# than saying anything about the video. Under an HTTP 429 the extractor cannot
# fetch the watch page at all, so it reports downstream symptoms that look
# byte-identical to a deleted video ("Video unavailable", "This video is not
# available"). Classifying those as permanent poisons `_dead_video_ids` for
# `_DEAD_VIDEO_TTL`, after which a perfectly fine song is skipped with
# "known-dead, skipping download" for an hour. This check therefore always
# takes precedence over `_VIDEO_UNAVAILABLE_ERRORS`.
_RATE_LIMIT_ERRORS = [
    'HTTP Error 429',
    'Too Many Requests',
]


def _rate_limit_warning_present(stderr: str) -> bool:
    """True when a 429 appears anywhere in yt-dlp's output.

    Includes the common recoverable case, e.g.
    ``WARNING: [youtube] X: Unable to download webpage: HTTP Error 429``
    followed by a successful innertube extraction. Enough to distrust any
    "unavailable" wording in the same output and to pause best-effort prefetch,
    but NOT enough to stop trying the other client profiles.
    """
    if not stderr:
        return False
    return any(err in stderr for err in _RATE_LIMIT_ERRORS)


def _is_rate_limited_error(stderr: str) -> bool:
    """True when a 429 is the *fatal* cause of this client's failure.

    Only counts a 429 reported on an ``ERROR:`` line. yt-dlp routinely emits a
    429 as a WARNING for the watch-page fetch and then succeeds via the
    innertube API, so treating any 429 as fatal cut the client-profile fallback
    chain short — in the incident logs the run that warned about a 429 actually
    failed with "Sign in to confirm you're not a bot", which the *next* client
    is exactly what recovers from.
    """
    if not stderr:
        return False
    for line in stderr.splitlines():
        stripped = line.strip()
        if not stripped.startswith('ERROR'):
            continue
        if any(err in stripped for err in _RATE_LIMIT_ERRORS):
            return True
    return False


def _is_video_permanently_unavailable(stderr: str) -> bool:
    """True when the yt-dlp error indicates the video itself is dead (deleted,
    privated, etc.), as opposed to a transient network or rate-limit issue."""
    if not stderr:
        return False
    # A run that hit a 429 never reliably learned anything about the video, so
    # its "unavailable" wording is not evidence of a permanent failure.
    if _rate_limit_warning_present(stderr):
        return False
    return any(err in stderr for err in _VIDEO_UNAVAILABLE_ERRORS)


def _mark_video_dead(video_id: str):
    with _dead_video_ids_lock:
        _dead_video_ids[video_id] = time.time()
        # Bound memory: drop oldest entries when the set grows large.
        if len(_dead_video_ids) > 500:
            oldest = min(_dead_video_ids, key=_dead_video_ids.get)
            del _dead_video_ids[oldest]


def _evict_bad_cache_entry(video_id):
    """Discard only this track's temporary bytes; never another current song."""
    # Only the caller's worker forgets the track: another account may be playing
    # the same video, and dropping its protection would let the file be pruned
    # while that user is still streaming it.
    _youtube_stream_for().current.discard(video_id)


















_audio_prune_lock = threading.Lock()




def _is_dead_video(video_id: str) -> bool:
    with _dead_video_ids_lock:
        ts = _dead_video_ids.get(video_id)
        if ts is None:
            return False
        if time.time() - ts > _DEAD_VIDEO_TTL:
            del _dead_video_ids[video_id]
            return False
        return True


def _mark_video_flaky(video_id: str):
    with _flaky_video_ids_lock:
        _flaky_video_ids[video_id] = time.time()
        if len(_flaky_video_ids) > 500:
            oldest = min(_flaky_video_ids, key=_flaky_video_ids.get)
            del _flaky_video_ids[oldest]


def _is_flaky_video(video_id: str) -> bool:
    with _flaky_video_ids_lock:
        ts = _flaky_video_ids.get(video_id)
        if ts is None:
            return False
        if time.time() - ts > _FLAKY_VIDEO_TTL:
            del _flaky_video_ids[video_id]
            return False
        return True


def _is_dead_or_flaky_video(video_id: str) -> bool:
    return _is_dead_video(video_id) or _is_flaky_video(video_id)
# v3.1: Download queue depth tracking









# ---------- yt-dlp rate-limit cooldown ----------
# A burst of downloads (several rapid song clicks, each fanning out into a
# foreground download plus up to 8 queue prewarms) gets the server's IP a 429
# from YouTube. Once that happens every client profile fails, including for the
# song the user is actually waiting on, and hammering it further deepens the
# block. After a 429 we therefore stop issuing *best-effort* work (queue
# prewarm) for a cooldown window; user-initiated downloads still go through.
_YTDLP_COOLDOWN_SECONDS = 90.0
_ytdlp_cooldown_until = 0.0
_ytdlp_cooldown_lock = threading.Lock()


def _note_rate_limited(video_id: str = ''):
    """Record that YouTube just rate-limited us and open a cooldown window."""
    global _ytdlp_cooldown_until
    with _ytdlp_cooldown_lock:
        until = time.time() + _YTDLP_COOLDOWN_SECONDS
        # Never shorten an existing window (a later 429 during an active
        # cooldown means we are still being throttled).
        if until > _ytdlp_cooldown_until:
            _ytdlp_cooldown_until = until
    logger.warning("yt-dlp: rate-limited by YouTube%s; pausing prefetch for %.0fs",
                   f" on {video_id}" if video_id else "", _YTDLP_COOLDOWN_SECONDS)


def _ytdlp_cooldown_remaining() -> float:
    with _ytdlp_cooldown_lock:
        return max(0.0, _ytdlp_cooldown_until - time.time())


def _ytdlp_rate_limited() -> bool:
    """True while inside the post-429 cooldown window."""
    return _ytdlp_cooldown_remaining() > 0


def _reset_rate_limit_cooldown():
    """Clear the cooldown (a download just succeeded, or tests want a clean slate)."""
    global _ytdlp_cooldown_until
    with _ytdlp_cooldown_lock:
        _ytdlp_cooldown_until = 0.0


# ---------- playback generation ----------
# Monotonic counter bumped every time the current track changes. Background
# work (queue prewarm, cold-cache proxy streams) captures the generation it was
# started for and abandons itself once the counter moves on, so clicking three
# songs in a row costs one track's worth of downloads instead of three -- which
# is what triggered the 429 above.
def _current_playback_generation() -> int:
    return _playback_revisions.state().generation()


def _bump_playback_generation() -> int:
    return _playback_revisions.state().advance()


def _generation_superseded(generation) -> bool:
    """True when `generation` is stale, i.e. the user has moved to another track.

    `generation=None` means "not cancellable" (a foreground download for the
    track the user is waiting on) and is never considered superseded.
    """
    if generation is None:
        return False
    return _current_playback_generation() != generation


_stream_list_cache = {}
_stream_list_pending = {}
_stream_list_cache_lock = threading.Lock()
_STREAM_LIST_CACHE_TTL = 120

# Playlist expansion is one of the slowest YT Music calls and Alexa can retry a
# request while the first invocation is still running. Coalesce those retries
# and retain the normalized result briefly; otherwise a large playlist causes
# several identical full-list fetches and competing queue installs.
_playlist_tracks_cache = {}
_playlist_tracks_pending = {}
_playlist_tracks_cache_lock = threading.Lock()
_PLAYLIST_TRACKS_CACHE_TTL = 300

# ---------- server-side now-playing state ----------
# Amazon's /api/np/player returns empty data for custom-skill audio, so we
# track the state ourselves. Every stream goes through /proxy/, so we capture
# the video_id there and look up metadata.
_default_playback_state = {
    'playing': False,
    'title': '',
    'artist': '',
    # Structured credits are carried alongside the display string whenever a
    # web/catalog request knows them. The playback page can then link the exact
    # artist channel instead of resolving the name through an ambiguous search.
    'artists': [],       # [{name, id}, ...]
    'thumbnail': '',
    'video_id': '',
    'queue': [],        # [{title, artist, artists, thumbnail, video_id}, ...]
    'queue_index': -1,  # current position in queue (-1 = unknown)
    # True while a web-remote queue mutation (reorder/add/remove/shuffle/play)
    # has changed the live queue after the Alexa skill last reported an order
    # that matched it. The skill only learns of web changes when it enqueues
    # its next stream through /next_track/; until its 'started' snapshot
    # agrees with the live order again, a stale skill window must never
    # overwrite the user's chosen order (see alexa_state_event).
    'queue_web_dirty': False,
    'updated_at': 0,
    # Monotonic playback-state revision. Unlike updated_at, this changes only
    # when playback state/identity changes, so clients can reject stale polls
    # and use it to confirm a specific pause or resume command.
    'playback_revision': 0,
    # Progress-bar anchor. The web remote runs a local timer for a smooth bar;
    # the server only supplies the anchor: when the current track's playback
    # position was last known (started_at, epoch seconds) and what position it
    # was at then (position_ms). An app opened partway through, or after a seek,
    # computes position = position_ms + (now - started_at)*1000 and ticks from
    # there. duration_ms is the track length (0 = unknown → bar shows elapsed
    # time counting up with no fill target).
    'duration_ms': 0,
    'position_ms': 0,    # known playback position at started_at
    'started_at': 0.0,   # epoch seconds when position_ms was captured
    'playback_confirmed': False,
    'playback_processing': False,
    'volume': None,
    # One-shot: set when the playback watchdog gives up on a dispatch (see
    # _watch_playback_confirmation). Cleared once read via _np_snapshot so it
    # surfaces to the client exactly once instead of re-toasting forever.
    'playback_error': None,
}
from queue_commands import QueueCommands
_queue_commands = QueueCommands()
from playback_store import PlaybackStore, PlaybackPersistence, PlaybackRevisions
from playback_output import PlaybackOutput, OutputConflict
_playback_store = PlaybackStore(DB_FILE)


def _new_player_state(identity):
    """A fresh playback state for one identity, restored from its own snapshot.

    Keying the durable store by the same identity as the in-memory state is what
    lets an account's queue survive a restart without ever overwriting the
    owner's."""
    state = copy.deepcopy(_default_playback_state)
    try:
        state.update(_playback_store.load(identity))
    except (sqlite3.Error, ValueError, OSError):
        logger.exception('Could not restore playback metadata for %s', identity)
    return state


def _new_playback_output(identity):
    """One output lease per identity, remembering only the device it last used."""
    output = PlaybackOutput()
    output.serial = _player_registry.state_for(identity).get('output_serial') or ''
    return output


_player_registry = _PlayerStateRegistry(factory=_new_player_state)
_playback_revisions = _PlayerStateRegistry(factory=lambda identity: PlaybackRevisions())
_playback_revision_state = _PlayerStateProxy(_playback_revisions)
_now_playing = _PlayerStateView(_player_registry)
_np_lock = _IdentityLock(_player_registry)
_playback_output_registry = _PlayerStateRegistry(factory=_new_playback_output)
_playback_output = _PlayerStateProxy(_playback_output_registry)
# Device volume and the read-after-command grace window belong to whoever owns
# the device, so they follow the identity: an account's Echo volume is never
# read or written through another account's session.
#
# Every per-identity holder below is bound to a *named* registry, not an inline
# anonymous one: deleting an account has to reach the state and its lock to drop
# them, and a purge cannot hold on to an object nothing else can name.
_volume_registry = _PlayerStateRegistry(factory=lambda identity: {})
_volume_by_serial = _PlayerStateView(_volume_registry)
_alexa_volume_grace_registry = _PlayerStateRegistry(factory=lambda identity: {})
_alexa_volume_grace = _PlayerStateView(_alexa_volume_grace_registry)
_alexa_volume_lock = threading.RLock()
from volume_dispatch import VolumeDispatch
_alexa_volume_dispatch = VolumeDispatch()
_playback_persistence = PlaybackPersistence(_playback_store, lambda: logger.error('Could not persist playback metadata'))
# Warm the owner's entries at import: a snapshot that cannot be read is then a
# boot-time log line rather than something that lands on whoever asks first.
_now_playing.get('video_id')
_playback_output.snapshot()

# Version counter for the local Liked Songs playlist, included in SSE
# snapshots. Open remotes re-fetch /api/playlists/ when it changes so a like
# made elsewhere (voice command, another device) updates their heart icons
# live instead of waiting for the next page load.
def _bump_liked_version():
    with _np_lock:
        _now_playing['_liked_version'] = _now_playing.get('_liked_version', 0) + 1
    _notify_sse()

# Seek/resume-with-offset dispatch arms position_ms just before triggering
# playback (see alexa_seek and the 'play' action in alexa_command). The skill
# then reports a PlaybackStarted for the same track at a low offset, which
# looks identical in shape to a genuine replay-from-the-top -- this window
# lets alexa_state_event tell them apart and not miscount a reposition as a
# fresh listen.
_REPOSITION_SUPPRESS_WINDOW = 5

# Superseded-queue-start evidence, one ledger per identity: a queued-start token
# recorded while one account edited its queue must never be read, evicted or
# acted on by another account's webhook.
_alexa_queue_decisions_registry = _PlayerStateRegistry(
    factory=lambda identity: collections.OrderedDict())
_alexa_queue_decisions = _PlayerStateView(_alexa_queue_decisions_registry)

def _queue_version_locked():
    """Current queue version, bumping it if the queue list was replaced.
    Caller must hold _np_lock."""
    return _playback_revisions.state().queue_version(_now_playing.get('queue'))


def _alexa_queue_signature_locked():
    # Metadata refreshes also bump the public queue version. Only a changed
    # occurrence/order should send another skill invocation to the Echo.
    return tuple((item.get('entry_id'), item.get('video_id')) for item in (_now_playing.get('queue') or []))


def _np_snapshot(serial=None, retain_errors=False):
    """Return the public-facing now-playing dict.

    The progress anchor is normalised to *now*: position_ms is the live computed
    position and started_at is set to the current server time. This keeps the
    client's local tick accurate even if its clock differs from the server's, and
    means an app opened partway through a song lands on the right spot."""
    s = _now_playing  # caller holds _np_lock
    now = time.time()
    volume = _volume_by_serial.get(serial) if serial else None
    if volume is None:
        volume = s.get('volume')
    playback_error = s.get('playback_error')
    output = _playback_output.snapshot()
    if output['playback_output'] == 'alexa' and '_alexa_volume_dispatch' in globals():
        pending_volume = _alexa_volume_dispatch.status((_current_identity(), serial or output.get('output_serial')))
        if pending_volume and pending_volume['pending']:
            volume = pending_volume['value']
    # Status reads are shared by independent controllers. Retain each event
    # briefly instead of allowing the first reader to consume everyone else's error.
    error_event = s.get('_playback_error_event')
    if playback_error and (not error_event or error_event['source'] is not playback_error):
        error_event = s['_playback_error_event'] = {
            'source': playback_error, 'id': secrets.token_hex(12), 'until': now + 30,
            'token': output['output_token'], 'video_id': s.get('video_id')}
    if not playback_error and retain_errors and error_event:
        playback_error = error_event['source']
    if not retain_errors:
        s['playback_error'] = None  # Preserve legacy app one-shot delivery.
    if error_event and (error_event['until'] <= now or error_event['token'] != output['output_token']
                        or error_event['video_id'] != s.get('video_id')):
        playback_error = None
    error_id = error_event['id'] if playback_error and error_event else None
    if isinstance(playback_error, dict) and isinstance(playback_error.get('message'), str):
        playback_error = dict(playback_error, message=playback_error['message'].replace('MUSICBOX_EMAIL', 'MUSICBOX_ACCOUNT_ID').replace('Alexa access was denied', 'Music Box access was denied'))
    if output['playback_output'] == 'phone' and '_mobile_devices' in globals():
        volume = next((d.get('volume') for d in _mobile_devices.list() if d['id'] == output['output_owner']), None)
    if output['playback_output'] == 'phone' and output.get('output_controller') and output['phone_lease_ms'] <= 4000 and '_offline_phone_playing' not in s:
        s['_offline_phone_playing'] = (output['output_token'], bool(s.get('playing')))
        _reset_progress(_computed_position_ms())
        s.update(playing=False, playback_confirmed=True, playback_processing=False)
    if output['playback_output'] == 'phone' and not output['phone_lease_ms']:
        _reset_progress(_computed_position_ms())
        s.update(playing=False, playback_confirmed=True, playback_processing=False)
    event_epoch, event_revision = playback_events.version() if 'playback_events' in globals() else ('', 0)
    adjustment, remaining = _alexa_clock_adjustment(now) if output['playback_output'] == 'alexa' else (0, 0)
    clock = _alexa_clock_update() if output['playback_output'] == 'alexa' else None
    alexa_enabled = _alexa_access_enabled()
    return {
        **output,
        'event_epoch': event_epoch, 'event_revision': event_revision,
        'presence_revision': _mobile_devices.revision if '_mobile_devices' in globals() else -1,
        'alexa_access_enabled': alexa_enabled,
        **({'amazon_connected': getattr(alexa_remote.remote, 'connection_state', None)} if alexa_enabled else {}),
        'remote_control_available': not (output['playback_output'] == 'alexa' and getattr(alexa_remote.remote, 'connection_state', None) is False),
        'playing': s['playing'], 'title': s['title'],
        'artist': s['artist'], 'artists': s.get('artists', []),
        'thumbnail': s['thumbnail'],
        'video_id': s.get('video_id', ''),
        'queue': s.get('queue', []), 'queue_index': s.get('queue_index', -1),
        'queue_version': _queue_version_locked(),
        'queue_session_id': s.get('queue_session_id', ''),
        'duration_ms': s.get('duration_ms', 0),
        'position_ms': _computed_position_ms(now),
        **({'clock_adjustment_ms': adjustment, 'clock_adjustment_duration_ms': remaining} if adjustment else {}),
        'started_at': now,
        # Raw stored anchor timestamp (set by _reset_progress on each new play/seek).
        # Unlike started_at (normalised to now), this only changes when a new play
        # starts or a seek happens, so the client can use it to detect whether a
        # playback_confirmed snapshot is actually for the current play request.
        'confirmed_at': clock[3] if clock else s.get('started_at', 0),
        # Monotonic-per-process state marker used by web clients to reject
        # delayed responses that were already in flight before a new command.
        'state_updated_at': s.get('updated_at', 0),
        'playback_revision': s.get('playback_revision', 0),
        'playback_instance': s.get('playback_instance'),
        'playback_confirmed': bool(s.get('playback_confirmed')),
        'playback_processing': bool(s.get('playback_processing')),
        'volume': volume,
        'playback_error': playback_error,
        'playback_error_id': error_id,
        'liked_version': _now_playing.get('_liked_version', 0),
    }


def _reset_progress(position_ms=0):
    """Re-anchor the progress bar to position_ms as of now. Call on any track
    change or seek. Caller must hold _np_lock (or use _update_now_playing, which
    goes through the same lock)."""
    _now_playing['position_ms'] = max(0, int(position_ms or 0))
    _now_playing['started_at'] = time.time()
    _now_playing.pop('_alexa_clock_adjustment', None)


def _alexa_clock_update():
    correction = _now_playing.get('_alexa_clock_adjustment')
    if (correction and correction[0] == _now_playing.get('started_at')
            and correction[1] == _now_playing.get('alexa_token')):
        return correction
    return None


def _alexa_clock_adjustment(now):
    correction = _alexa_clock_update()
    if not correction or not _now_playing.get('playing') or not _now_playing.get('playback_confirmed'):
        return 0, 0
    remaining = max(0, 4000 - int(max(0, now - correction[0]) * 1000))
    return int(correction[2] * remaining / 4000), remaining


def _computed_position_ms(now=None):
    """Current playback position in ms, derived from the anchor. While playing,
    it advances with wall-clock; frozen otherwise. Clamped to duration when
    known. Caller must hold _np_lock."""
    pos = int(_now_playing.get('position_ms', 0) or 0)
    now = time.time() if now is None else now
    if (_now_playing.get('playing') and _now_playing.get('playback_confirmed')
            and _now_playing.get('started_at')):
        pos += int((now - _now_playing['started_at']) * 1000) - _alexa_clock_adjustment(now)[0]
    duration = int(_now_playing.get('duration_ms', 0) or 0)
    if duration:
        pos = min(pos, duration)
    return max(0, pos)


def _alexa_sample_position(offset, event_at, now, advancing=True):
    """Project a fresh receiver sample to this server's snapshot time."""
    if event_at is None or not -1 <= now - event_at <= 8:
        return None
    try:
        position = int(offset)
    except (TypeError, ValueError, OverflowError):
        return None
    if position < 0:
        return None
    return position + (int(max(0, now - event_at) * 1000) if advancing else 0)


def _correct_alexa_clock_locked(output, token, serial, offset, event_at, force=False):
    if (output['playback_output'] != 'alexa' or not token or token != _now_playing.get('alexa_token')
            or (serial and output.get('output_serial') and serial != output['output_serial'])
            or not _now_playing.get('playing') or not _now_playing.get('playback_confirmed')
            or _now_playing.get('playback_processing')):
        return False
    now = time.time()
    position = _alexa_sample_position(offset, event_at, now)
    if position is None:
        return False
    intent = float(_now_playing.get('alexa_intent_at') or 0)
    if event_at < int(intent) or event_at < float(_now_playing.get('alexa_event_at') or 0):
        return False
    scope = (output.get('output_epoch'), output.get('output_token'), token, intent)
    previous = _now_playing.get('_alexa_clock_sample')
    if not force and (not previous or previous[0] != scope):
        parts = token.split('|')
        if len(parts) < 3 or parts[2] != 'i' + format(int(intent * 1000000), 'x'):
            return False
    if previous and previous[0] == scope and event_at <= previous[1]:
        return False
    duration = int(_now_playing.get('duration_ms') or 0)
    if duration and position > duration + 1500:
        return False
    _now_playing['_alexa_clock_sample'] = (scope, event_at)
    delta = position - _computed_position_ms(now)
    if not force and abs(delta) < 350:
        return False
    if not force:
        previous_clock = _alexa_clock_update()
        confirmed_at = previous_clock[3] if previous_clock else _now_playing.get('started_at', 0)
        _now_playing['_alexa_clock_adjustment'] = (now, token, delta if abs(delta) <= 1200 else 0, confirmed_at)
    else:
        _now_playing.pop('_alexa_clock_adjustment', None)
    _now_playing.update(position_ms=min(position, duration) if duration else position,
                        started_at=now, updated_at=now)
    return True

_alexa_queue_sync_lock = _IdentityLock(_player_registry)
# One pending timer per identity: a shared timer would let one account's queue
# edit cancel the sync another account had just scheduled.
_alexa_queue_sync_slot_registry = _PlayerStateRegistry(factory=lambda identity: {'timer': None})
_alexa_queue_sync_slot = _PlayerStateView(_alexa_queue_sync_slot_registry)


def _echo_successor_locked():
    queue = _now_playing.get('queue') or []
    current = _now_playing.get('video_id')
    index = _now_playing.get('queue_index')
    pending = _now_playing.get('_alexa_pending') or {}
    target = _resolve_next_track(queue, current, index)
    if (target is None and queue and index == len(queue) - 1
            and pending.get('current_video') == current and pending.get('loop')):
        target = queue[0]
    return target


def _echo_opening_locked(video_id):
    key = (video_id, _now_playing.get('alexa_intent_at'), _playback_output.snapshot()['output_token'])
    return bool(_now_playing.get('_echo_opening', {}).get(key))


def _schedule_alexa_queue_sync():
    """Coalesce queue edits only after a protocol-2 skill buffered a successor."""
    with _np_lock:
        pending = _now_playing.get('_alexa_pending')
        output = _playback_output.snapshot()
        _queue_version_locked()
        if (not pending or pending.get('queue_signature') == _alexa_queue_signature_locked() or
                not _now_playing.get('playing') or not _now_playing.get('playback_confirmed') or
                output['playback_output'] != 'alexa' or
                pending['output_token'] != output['output_token'] or
                pending['token'] != _now_playing.get('alexa_token') or
                pending['current_video'] != _now_playing.get('video_id') or
                pending['intent_at'] != _now_playing.get('alexa_intent_at')):
            return
        # Invoking the skill can briefly duck Echo audio. Editing the tail
        # behind an already validated successor needs no device command.
        if pending.get('queued_token') and (_echo_successor_locked() or {}).get('video_id') == pending['next_video']:
            pending['queue_signature'] = _alexa_queue_signature_locked()
            return
        expected = dict(pending)
        serial = output.get('output_serial') or _now_playing.get('serial')
        if not serial:
            return
    identity = _PLAYER_IDENTITY.get()

    def fire():
        # A Timer thread does not inherit the requester's context, so without
        # this an account's queue sync would read and dispatch to the owner's.
        _PLAYER_IDENTITY.set(identity)
        with _np_lock:
            live = _now_playing.get('_alexa_pending')
            out = _playback_output.snapshot()
            if (live != expected or not _now_playing.get('playing') or
                    not _now_playing.get('playback_confirmed') or out['playback_output'] != 'alexa' or
                    out['output_token'] != expected['output_token'] or
                    _now_playing.get('alexa_token') != expected['token'] or
                    _now_playing.get('alexa_intent_at') != expected['intent_at']):
                return
            # Never steal a new song/seek/resume arm. The token in the kind is
            # checked against actual Echo context before any directive is sent.
            with _ARMED_PLAYS_LOCK:
                existing = _ARMED_PLAYS.get(serial)
                if existing and time.time() - existing['armed_at'] < ARMED_PLAY_TTL and not existing.get('kind', '').startswith('queue_sync:'):
                    return
                _ARMED_PLAYS[serial] = {'video_id': expected['current_video'], 'offset_ms': 0,
                    'armed_at': time.time(), 'kind': 'queue_sync:' + expected['token']}
            live['queue_version'] = _queue_version_locked()
            live['queue_signature'] = _alexa_queue_signature_locked()
        try:
            error = alexa_remote.remote.play_video_id(serial, expected['current_video'], 0, force_voice=True)
            if error:
                logger.warning('[queue-sync] Echo queue replacement dispatch failed')
        except Exception:
            logger.exception('[queue-sync] Echo queue replacement dispatch failed')
    with _alexa_queue_sync_lock:
        timer = _alexa_queue_sync_slot['timer']
        if timer:
            timer.cancel()
        timer = _delayed(0.15, fire, start=False)
        _alexa_queue_sync_slot['timer'] = timer
        timer.start()


def _notify_sse():
    """Publish a playback change and schedule persistence and Echo sync."""
    if "_mobile_devices" in globals():
        _mobile_devices.wake()
    # Each identity writes its own snapshot row and drives the queue sync of
    # its own Echo session.
    with _np_lock:
        _queue_version_locked()
        video = _now_playing.get('video_id') or ''
        if not video or (_now_playing.get('playing') and _now_playing.get('playback_confirmed')):
            _youtube_stream_for().current.activate(video)
        _playback_persistence.submit(_now_playing, _playback_output.snapshot(), _computed_position_ms())
    if "playback_events" in globals():
        playback_events.publish()
    _schedule_alexa_queue_sync()


def _set_volume_state(serial, volume):
    try:
        volume = int(volume)
    except (TypeError, ValueError):
        return False
    volume = min(100, max(0, volume))
    with _np_lock:
        if serial:
            _volume_by_serial[serial] = volume
        _now_playing['volume'] = volume
        _now_playing['updated_at'] = time.time()
    return True


def _get_volume_state(serial=None):
    with _np_lock:
        volume = _volume_by_serial.get(serial) if serial else None
        if volume is None:
            volume = _now_playing.get('volume')
    return volume


def _record_volume_state(serial, volume, notify=False):
    with _np_lock:
        changed = _volume_by_serial.get(serial) != volume
    if _set_volume_state(serial, volume) and (notify or changed):
        _notify_sse()
    return volume


def _command_alexa_volume(serial, value):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
        return error_response('invalid device volume', 400)
    identity = _current_identity()
    output = _playback_output.snapshot()
    def valid():
        latest = _playback_output.snapshot()
        return all(latest.get(key) == output.get(key) for key in
                   ('playback_output', 'output_owner', 'output_serial'))
    def applied(volume):
        with _alexa_volume_lock:
            _alexa_volume_grace[serial] = time.monotonic() + 4
            _record_volume_state(serial, volume, notify=True)
    state = _alexa_volume_dispatch.submit((identity, serial), value,
        send=lambda volume: alexa_remote.remote.command(serial, 'volume', volume),
        spawn=lambda run: _bg_thread(run, name='alexa-volume'), applied=applied, valid=valid)
    if state['error']:
        return error_response(state['error'], 502)
    return jsonify(ok=True, pending=state['pending']), 202 if state['pending'] else 200


def _read_alexa_volume(serial):
    pending = _alexa_volume_dispatch.status((_current_identity(), serial))
    if pending and pending['pending']:
        return pending['value'], None
    with _alexa_volume_lock:
        if time.monotonic() < _alexa_volume_grace.get(serial, 0):
            return _get_volume_state(serial), None
    # Amazon reads can take seconds. Do not hold the command/cache lock during
    # that network request, or publish its old result over a subsequent change.
    before = (pending['revision'], pending['sent_at']) if pending else None
    volume, error = alexa_remote.remote.volume(serial)
    pending = _alexa_volume_dispatch.status((_current_identity(), serial))
    if pending and (pending['revision'], pending['sent_at']) != before and not pending['pending']:
        return _get_volume_state(serial), None
    if pending and pending['pending']:
        return pending['value'], None
    with _alexa_volume_lock:
        if time.monotonic() < _alexa_volume_grace.get(serial, 0):
            return _get_volume_state(serial), None
        if not error:
            _record_volume_state(serial, volume, notify=True)
    return volume, error


def _refresh_volume(serial, notify=False):
    if not serial:
        return None
    volume, error = _read_alexa_volume(serial)
    if error:
        return None
    return volume


def _update_now_playing(_require_alexa_access=False, **kwargs):
    with _np_lock:
        if _require_alexa_access and _now_playing.get('_alexa_auth_blocked'):
            return False
        # A change of video_id means a new track: re-anchor the progress bar to
        # the start (or to an explicit position_ms if the caller passed one, e.g.
        # a seek) and drop the previous track's duration until it's looked up
        # again. Callers that already pass position_ms/started_at/duration_ms
        # explicitly win over this default.
        new_video_id = kwargs.get('video_id')
        track_changed = (new_video_id is not None
                         and new_video_id != _now_playing.get('video_id'))
        if kwargs.get('playing') or _now_playing.get('playing') or kwargs.get('playback_processing'):
            _now_playing['_last_playback_activity_at'] = time.time()
        if 'playback_error' not in kwargs and (track_changed or kwargs.get('playback_confirmed') is True or kwargs.get('playback_processing') is True):
            _now_playing.pop('playback_error', None)
            _now_playing.pop('_playback_error_event', None)
        _now_playing.update(kwargs)
        if kwargs.get('playback_confirmed') is True:
            _now_playing['playback_processing'] = False
        playback_error = kwargs.get('playback_error')
        if playback_error and (
            not isinstance(playback_error, dict) or playback_error.get('terminal', True)
        ):
            _now_playing['playback_processing'] = False
        if track_changed or 'playing' in kwargs or 'playback_confirmed' in kwargs:
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
        if track_changed:
            _now_playing['playback_processing'] = not bool(
                kwargs.get('playback_confirmed', False)
            )
            if 'artists' not in kwargs:
                _now_playing['artists'] = []
            if 'started_at' not in kwargs:
                _now_playing['position_ms'] = int(kwargs.get('position_ms', 0) or 0)
                _now_playing['started_at'] = time.time()
                if 'duration_ms' not in kwargs:
                    _now_playing['duration_ms'] = 0
                if 'playback_confirmed' not in kwargs:
                    _now_playing['playback_confirmed'] = False
        _now_playing['updated_at'] = time.time()
    if track_changed:
        # Invalidate URL preparation and superseded streams for the old track.
        _bump_playback_generation()
    _notify_sse()

def _get_now_playing():
    with _np_lock:
        return dict(_now_playing)


from output_routes import register_output_routes

(
    _claim_alexa_output,
    _HANDOFF_PAUSE_TIMEOUT,
    _pause_echo_for_handoff,
) = register_output_routes(app, _runtime)


from mobile_devices import MobileDevices
_mobile_devices_registry = _PlayerStateRegistry(lambda identity: MobileDevices())
_mobile_devices = _PlayerStateProxy(_mobile_devices_registry)


from mobile_routes import register_mobile_routes

(
    _pause_echo_for_mobile,
    _finish_browser_close,
    _reconcile_mobile_output,
    _mobile_handoff_snapshot,
) = register_mobile_routes(app, _runtime)


@app.errorhandler(alexa_remote.AlexaUnreachable)
def handle_alexa_unreachable(error):
    # Device offline / Amazon not responding: a clear 503 so the web remote can
    # show a useful message instead of a generic 500.
    return jsonify({'error': {'code': 'device_unreachable', 'message': str(error)}}), 503


def _browser_not_found_response():
    """Render a browser-facing 404 without changing its HTTP status."""
    response = app.make_response(render_template(
        '404.html', invalid_path=request.path))
    response.status_code = 404
    response.headers['Cache-Control'] = 'no-store'
    return response


def _wants_json_not_found():
    """Use JSON for API/device paths or an explicit JSON Accept header.

    A bare `*/*` (and the test client's missing Accept header) should retain
    browser-friendly HTML. If a caller explicitly asks for JSON, including
    `application/json, */*`, honor that even for a malformed SPA document.
    """
    if _is_api_path(request.path):
        return True
    accept = (request.headers.get('Accept') or '').lower()
    if not accept:
        return False
    has_json = 'application/json' in accept
    has_html = 'text/html' in accept
    if not has_json:
        return False
    if not has_html:
        return True
    return request.accept_mimetypes['application/json'] >= request.accept_mimetypes['text/html']


def _not_found_response():
    if _wants_json_not_found():
        return jsonify({'error': {'code': 'not_found', 'message': 'not found'}}), 404
    return _browser_not_found_response()


@app.route('/__not_found__', methods=['GET', 'HEAD'])
def not_found_page():
    """Render the browser 404 page after a detail API reports a missing item."""
    return _browser_not_found_response()


@app.errorhandler(404)
def handle_not_found(error):
    """Keep API/device misses JSON while giving browser misses a useful page."""
    return _not_found_response()


@app.errorhandler(Exception)
def handle_uncaught(error):
    if isinstance(error, HTTPException):
        return error
    logger.exception("")
    return jsonify({'error': {'code': 'internal_error', 'message': 'internal server error'}}), 500


def error_response(message: str, status: int, code: str = '', retryable: bool = False):
    return jsonify({'error': {'code': code or _error_code_for_status(status),
                              'message': message, 'retryable': retryable}}), status


def pending_response(message: str = 'download in progress; retry shortly',
                     retry_after: int = 5):
    """503 + Retry-After for work that is still running (admission-full or the
    bounded /audio/ wait expired while the background download continues).
    The app should wait out Retry-After and retry, then fall back to its next
    source only on a terminal (non-retryable) error."""
    response, status = error_response(message, 503, code='pending', retryable=True)
    response.status_code = status
    response.headers['Retry-After'] = str(int(retry_after))
    return response


def _error_code_for_status(status: int) -> str:
    if status == 400: return 'bad_request'
    if status == 401: return 'unauthorized'
    if status == 403: return 'forbidden'
    if status == 404: return 'not_found'
    if status == 429: return 'rate_limited'
    if status == 502: return 'bad_gateway'
    if status == 503: return 'service_unavailable'
    return 'error'


# Phase 12: Request logging middleware -- logs method, path, status, duration for every request.
@app.after_request
def _log_request(response):
    # Route templates cannot contain credentials embedded in path parameters.
    path = request.url_rule.rule if request.url_rule else '/unmatched'
    # Skip static files and SSE streams to keep logs readable
    if path.startswith('/static/') or path == '/alexa/now_playing/stream':
        return response
    # _mark_start_time is skipped when an earlier before_request hook (auth,
    # rate limit) short-circuits the request, so fall back gracefully.
    duration = time.monotonic() - request.environ.get('musicbox.request_started_at', time.monotonic())
    extra = ''
    ct = response.content_type or ''
    if ct.startswith('application/json') and response.status_code >= 400 and response.data:
        try:
            body = json.loads(response.data)
            if isinstance(body.get('error'), dict):
                code = body['error'].get('code', '')
                if code:
                    extra = f' code={code}'
        except Exception:
            pass
    # An allowlist also covers new/unknown credential query names. Never print
    # search text, URLs, account identifiers or sign-in proofs to stdout.
    args = {key: (value if (key == 'video_id' and _valid_video_id(value)) or
                   (key in {'wait', 'info', 'prefetch', 'audio_check', 'limit', 'offset', 'queue_version'}
                    and re.fullmatch(r'[0-9]{1,12}', value)) else '***')
            for key, value in request.args.items()}
    logger.info('[%s] %s %s -> %s%s (%.1fms)', request.method, path,
                args or '', response.status_code, extra,
                duration * 1000)
    return response


# Phase 12: Set start_time on every request (consumed by _log_request).
@app.before_request
def _mark_start_time():
    request._start_time = time.time()


def _stream_list_cache_key(query: str, filter_name: str):
    return ((filter_name or 'songs').strip().lower(), (query or '').strip().lower())


def _get_cached_stream_list(query: str, filter_name: str):
    key = _stream_list_cache_key(query, filter_name)
    with _stream_list_cache_lock:
        item = _stream_list_cache.get(key)
        _operational.cache('stream_search', bool(item and item[0] >= time.time()), item=key,
                           reason='expired' if item and item[0] < time.time() else 'lookup')
        if not item:
            return None
        expires_at, response = item
        if expires_at < time.time():
            _stream_list_cache.pop(key, None)
            return None
        return response


def _set_cached_stream_list(query: str, filter_name: str, response):
    if not response:
        return
    key = _stream_list_cache_key(query, filter_name)
    with _stream_list_cache_lock:
        _stream_list_cache[key] = (time.time() + _STREAM_LIST_CACHE_TTL, response)


def _pending_stream_list_event(query: str, filter_name: str):
    key = _stream_list_cache_key(query, filter_name)
    with _stream_list_cache_lock:
        return _stream_list_pending.get(key)


def _prepare_stream_list_cache(query: str, filter_name: str = 'songs'):
    key = _stream_list_cache_key(query, filter_name)
    with _stream_list_cache_lock:
        cached = _stream_list_cache.get(key)
        _operational.cache('stream_search', bool(cached and cached[0] >= time.time()), item=key,
                           reason='expired' if cached and cached[0] < time.time() else 'lookup')
        if cached and cached[0] >= time.time():
            return cached[1]
        event = _stream_list_pending.get(key)
        if event:
            owner = False
        else:
            event = threading.Event()
            _stream_list_pending[key] = event
            owner = True
    if not owner:
        event.wait(3)
        return _get_cached_stream_list(query, filter_name)
    try:
        response = asyncio.run(Supporting.find_stream_list(query, filter_name))
        _set_cached_stream_list(query, filter_name, response)
        return response
    except Exception:
        logger.exception("")
        return None
    finally:
        with _stream_list_cache_lock:
            _stream_list_pending.pop(key, None)
        event.set()


from track_metadata import (
    _artist_credit_from_list, _artist_entries_from_item, _clean_artist_credit,
    _thumbnail_metadata, _thumbnail_url, _track_artist_fields,
)


def _metadata_from_queue(video_id):
    cur = _get_now_playing()
    for item in cur.get('queue') or []:
        if item.get('video_id') == video_id:
            return {
                'title': item.get('title', ''),
                'artist': item.get('artist', ''),
                'artists': item.get('artists', []),
                'video_id': video_id,
                'thumbnail': _thumbnail_metadata(item.get('thumbnail')),
                'duration_ms': item.get('duration_ms', 0),
            }
    return None


def _lookup_video_metadata(video_id):
    if not _valid_video_id(video_id):
        return None
    result = dict(_metadata_from_queue(video_id) or {})
    result['video_id'] = video_id
    result.setdefault('duration_ms', 0)
    def title_known(value):
        return bool(value and str(value).strip() and str(value).strip() != video_id and
                    str(value).strip().lower() not in ('youtube video', 'youtube track', 'loading…') and
                    (str(value).strip().lower() != 'untitled' or result.get('artist')))
    def duration(value):
        try:
            return max(0, int(value)) if not isinstance(value, bool) else 0
        except (TypeError, ValueError, OverflowError):
            return 0
    def merge(candidate):
        if not isinstance(candidate, dict):
            return
        if not title_known(result.get('title')) and candidate.get('title'):
            result['title'] = candidate['title']
        for key in ('artist', 'artists', 'thumbnail'):
            if not result.get(key) and candidate.get(key):
                result[key] = candidate[key]
        if not duration(result.get('duration_ms')) and duration(candidate.get('duration_ms')):
            result['duration_ms'] = duration(candidate['duration_ms'])
        if candidate.get('is_live') is True:
            result['is_live'] = True
    def complete():
        return title_known(result.get('title')) and (duration(result.get('duration_ms')) > 0 or result.get('is_live') is True)
    if complete() and result.get('artist'):
        return result
    relay = _youtube_stream_for()
    if relay.enabled:
        try:
            merge(relay.metadata(video_id))
        except Exception:
            logger.debug('Streaming metadata unavailable for %s', video_id)
    if complete():
        return result
    try:
        details = (_get_ytmusic().get_song(video_id) or {}).get('videoDetails') or {}
        thumbs = details.get('thumbnail', {}).get('thumbnails') or []
        merge({'title': details.get('title'), 'artist': _clean_artist_credit(details.get('author')),
               'thumbnail': thumbs[-1] if thumbs else None,
               'duration_ms': duration(details.get('lengthSeconds')) * 1000})
    except Exception:
        logger.debug('Catalog metadata unavailable for %s', video_id)
    if not complete():
        try:
            merge(Supporting.probe_metadata(video_id))
        except Exception:
            logger.debug('Fallback metadata unavailable for %s', video_id)
    return result if title_known(result.get('title')) else None


def _current_queue_for_video(video_id):
    cur = _get_now_playing()
    queue = cur.get('queue') or []
    if any(item.get('video_id') == video_id for item in queue):
        normalized = []
        for item in queue:
            normalized.append({
                'title': item.get('title', ''),
                'artist': item.get('artist', ''),
                'video_id': item.get('video_id', ''),
                'thumbnail': _thumbnail_metadata(item.get('thumbnail')),
                'duration_ms': item.get('duration_ms', 0),
            })
        return normalized
    return []


def _prewarm_queue_audio(queue, current_index=0, limit=4):
    """Prepare upcoming URLs and a single optional Echo playlist."""
    if _ytdlp_rate_limited():
        return 0
    generation = _current_playback_generation()
    warmed = 0
    for offset in range(1, len(queue or [])):
        if warmed >= limit or _generation_superseded(generation):
            break
        video_id = queue[(current_index + offset) % len(queue)].get('video_id', '')
        if _valid_video_id(video_id):
            _ensure_audio_ready_for_play(video_id, generation=generation, prefetch=True,
                                         validate_next=(offset == 1))
            if (offset == 1 and current_index + 1 < len(queue) and _YOUTUBE_STREAMING_ENABLED
                    and _echo_hls.enabled and _multiuser_layer is not None
                    and _playback_output.snapshot()['playback_output'] == 'alexa'):
                key = _audio_job_key(video_id)
                _hls_jobs.submit(key, lambda key=key: _echo_hls.prepare(
                    key, lambda: _youtube_stream_for(key[0]).open(key[1]),
                    lambda: _generation_superseded(generation)), prefetch=True)
            warmed += 1
    return warmed


def _audio_job_key(video_id):
    """Pool key for preparing one video's stream URL.

    Identity stays in the key: an account on its own fallback jar signs a URL
    nobody else can use, and the pool attributes work to the account that asked
    for it. Accounts on the shared server jar still pay only a cache hit on the
    resolver for a duplicate."""
    return (_current_identity(), video_id)


def _ensure_audio_ready_for_play(video_id, wait=False, generation=None, prefetch=False, validate_next=False):
    """Prepare a URL and optionally verify the immediate next track."""
    if not _valid_video_id(video_id):
        return False
    if prefetch and _ytdlp_rate_limited():
        return False
    identity = _current_identity()
    def prepare_url():
        if not _generation_superseded(generation):
            try:
                stream = _youtube_stream_for(identity)
                return stream.prepare_next(video_id) if validate_next else stream.prepare_playback(video_id)
            except StreamError:
                return None
    if wait:
        return bool(prepare_url())
    _audio_jobs.submit(_audio_job_key(video_id), prepare_url, prefetch=prefetch)
    return False


# YouTube video ids are [A-Za-z0-9_-]. Validate before handing an id to yt-dlp
# (an id beginning with "-" would otherwise be read as a CLI flag) or to the
# filesystem glob/-o template (blocks path traversal via "../").
_VIDEO_ID_RE = re.compile(r"\A[\w-]{1,64}\Z")


def _valid_video_id(video_id) -> bool:
    # isinstance: some callers pass raw JSON body values, and re.match raises
    # TypeError on a non-string (a number here must fail the check, not 500).
    return isinstance(video_id, str) and bool(_VIDEO_ID_RE.match(video_id))

from music_provider import build_music_provider

Supporting = build_music_provider(_runtime)


from skill_playlist_routes import register_skill_playlist_routes

_SKILL_QUEUE_WINDOW, _SKILL_QUEUE_BEHIND = register_skill_playlist_routes(app, _runtime)


def _resolve_next_track(queue, after_video_id, current_index=None):
    """Return the authoritative next-up item in ``queue`` after ``after_video_id``.

    Resolves purely from the given queue order — the server's live queue is the
    single source of truth for what plays next, so reorders, adds/removes, and
    shuffle all take effect immediately. A matching authoritative cursor selects
    the actual duplicate occurrence; legacy callers without a cursor retain
    the last-occurrence fallback. Returns the item
    dict, or None when the current video isn't in the queue or is already its
    last track (the caller then extends the queue).
    """
    idx = current_index if (isinstance(current_index, int) and 0 <= current_index < len(queue)
                            and queue[current_index].get('video_id') == after_video_id) else next(
        (i for i in range(len(queue) - 1, -1, -1) if queue[i].get('video_id') == after_video_id), -1)
    if idx < 0 or idx + 1 >= len(queue):
        return None
    return queue[idx + 1]


from app_queue_routes import register_app_queue_routes

register_app_queue_routes(app, _runtime)


from skill_radio_routes import register_skill_radio_routes

register_skill_radio_routes(app, _runtime)


from audio_routes import register_audio_routes

(
    _prefetch_owner_locked,
    proxy_stream,
    _audio_search_cache,
    _audio_search_song,
    _stream_superseded,
    _serve_youtube_stream,
) = register_audio_routes(app, _runtime)


_np_lookup_inflight = set()
_np_lookup_lock = threading.Lock()

_radio_refresh_inflight = set()
_radio_refresh_lock = threading.Lock()
_RADIO_REFRESH_COOLDOWN = 30.0  # seconds; recorded only after a successful build
_radio_refresh_done = {}  # (identity, video_id) -> time.time() of the last successful build
_radio_refresh_done_lock = threading.Lock()


from queue_advance import build_queue_advance

(
    _lookup_and_update_np,
    _refresh_radio_queue,
    _backfill_queue_thumbnail,
) = build_queue_advance(_runtime)


_PREFETCH_MAX_AGE = 15 * 60          # ignore prefetch records older than this
_OVERRUN_GRACE_MS = 12000            # position past duration before assuming advance
_FINISH_PROMOTE_DELAY = 1.5          # wait for the real 'started' webhook first


from queue_transition import build_queue_transition

(
    _promote_next_track,
    _check_track_overrun,
    _promote_after_finish,
    _queue_neighbor,
    _extend_server_queue,
) = build_queue_transition(_runtime)


from playback_confirmation import build_playback_confirmation

(
    _confirm_stream_delivery,
    PLAYBACK_CONFIRM_TIMEOUT,
    PLAYBACK_CONFIRM_TIMEOUT_CACHED,
    PLAYBACK_CONFIRM_POLL_INTERVAL,
    PLAYBACK_BUFFERING_FEEDBACK_DELAY,
    _download_in_progress,
    _watch_playback_confirmation,
    _watch_resume_confirmation,
) = build_playback_confirmation(_runtime)


_playback_failover_registry = _PlayerStateRegistry(
    factory=lambda identity: PlaybackFailoverBudget(limit=5))
_playback_failover_budget = _PlayerStateProxy(_playback_failover_registry)


from playback_recovery import build_playback_recovery

(
    _playback_failure_message,
    _auto_advance_after_failure,
    _still_relevant_video,
    _dispatch_play_with_retry,
) = build_playback_recovery(_runtime)


_PENDING_TTL = 300  # seconds
# Step one of sign-in leaves nothing in the cookie that reads as "already past
# the password": the proof is a single-use random token handed to the browser
# while the record behind it stays here. One store for both identities -- the
# legacy owner and a multi-user account -- discriminated by ``kind``, so the two
# never need separate mechanisms for the same few seconds of waiting.
_pending_2fa = None


def _pending_2fa_door():
    """``(store, this browser's fingerprint)``.

    Imported lazily: ``multiuser.pending`` is standard library only, but the
    single-owner boot path should not have to care even in principle.
    """
    global _pending_2fa
    from multiuser import pending as mu_pending
    if _pending_2fa is None:
        _pending_2fa = mu_pending.PendingSecondFactor(ttl_seconds=_PENDING_TTL)
    # Bucketed, not raw: an IPv6 client that rotates its address inside the few
    # minutes this waits should not have to start over, and the bucket is the same
    # granularity the login budget is already keyed on.
    return _pending_2fa, mu_pending.bind_value(
        _netids().ip_bucket(_client_ip()), request.headers.get('User-Agent', ''))


def _netids():
    """Client-addressing, shared with the multi-user layer's own abuse controls."""
    from multiuser import netids
    return netids


def _login_door_links():
    """Whether this door has an account side: ``(signup_open, forgot_url)``.

    ``account_available`` cannot be reused for that: it means "this browser
    already holds an account session", which is false exactly where the links are
    needed.
    """
    layer = _multiuser_layer
    if layer is None:
        return False, ''
    return layer.accounts.registration_open(), '/forgot-password'


from skill_identity_routes import register_skill_identity_routes

(
    _peek_armed_payload,
    _consume_armed_payload,
    _log_skill_runtime_timing,
) = register_skill_identity_routes(app, _runtime)


from login_routes import register_login_routes

login = register_login_routes(app, _runtime)


def _no_store(resp):
    """Auth-dependent HTML must never be served from any cache: a cached copy
    of the logged-in page replays a 'still signed in' UI after the session is
    gone (cleared site data, sign-out, expiry)."""
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route("/remote/", methods=["GET"])
def remote_page():
    if _jam_guest():
        return _render_root_shell()
    # The canonical URL is now the bare domain; keep /remote/ alive for old
    # bookmarks and installed PWAs but bounce them to the clean URL. The
    # key-in-URL scheme still serves here directly (see root()).
    if _remote_login_enabled():
        return redirect(_safe_spa_target(request.args.get('next')))
    mu_user = _mu_web_identity()
    is_auth = _ytmusic_is_authenticated()
    return _no_store(app.make_response(render_template(
        "remote.html", asset_v=_STATIC_VERSION,
        jam_guest=_jam_guest() and not _valid_key_supplied(),
        remote_username=(mu_user or {}).get('username') or REMOTE_USER,
        can_sign_out=mu_user is not None,
        is_authenticated=is_auth)))


# ---- Jam endpoints ----


_jam_echo_driver = None
_jam_echo_driver_lock = threading.Lock()
_jam_volume_last_poll = {}

def _jam_echo_snapshot(token, details, state):
    if not state:return None
    identity_token=_PLAYER_IDENTITY.set(details['identity'])
    try:
        mirrored=False
        with _np_lock:
            output=_playback_output.snapshot()
            ours=_now_playing.get('_jam_driver_room')==token
            if ours and _now_playing.get('_jam_driver_queue_version')!=state['queue_version']:
                _now_playing.update(queue=state['queue'],queue_index=state['queue_index'],queue_web_dirty=True,
                    _jam_driver_queue_version=state['queue_version'],updated_at=time.time())
                _now_playing['playback_revision']=int(_now_playing.get('playback_revision',0))+1
                mirrored=True
            np=_np_snapshot(details['serial'],retain_errors=True)
            actual=np.get('queue_index',-1)
            occurrence=state['queue'][actual] if isinstance(actual,int) and 0<=actual<len(state['queue']) else {}
            matches=occurrence.get('entry_id')==state['entry_id'] and np.get('video_id')==state.get('video_id')
            boundary = (ours and state['playing']
                        and _now_playing.get('_jam_driver_entry') != state['entry_id']
                        and _now_playing.get('_jam_driver_transport') == state.get('transport_revision', 1)
                        and _now_playing.get('_jam_driver_seek') == state['seek_revision'])
            tolerance_ms = 8000 if boundary else 1500
            preserve = (matches and np.get('playing') == state['playing'] and np.get('playback_confirmed')
                        and abs(int(np.get('position_ms') or 0) - state['position_ms']) <= tolerance_ms)
            if preserve and (ours or output.get('output_serial')==details['serial']):
                _now_playing.update(_jam_driver_room=token,_jam_driver_entry=state['entry_id'],
                    _jam_driver_transport=state.get('transport_revision',1),_jam_driver_seek=state['seek_revision'],
                    _jam_driver_queue_version=state['queue_version'])
                ours=True
            if not ours and output.get('output_serial')!=details['serial']:return None
            reported_seek=_now_playing.get('_jam_driver_seek',state['seek_revision']) if ours else state['seek_revision']
            finished=bool(_now_playing.get('_alexa_finished_token') and _now_playing.get('_jam_driver_entry')==state['entry_id'])
            next_index=state['queue_index']+1
            advanced=ours and actual==next_index and occurrence.get('video_id')==np.get('video_id') and np.get('playing') and np.get('playback_confirmed')
            if not matches and not advanced:
                prefetch = _playback_revision_state.prefetched_next or {}
                if (boundary and prefetch.get('video_id') == state.get('video_id')
                        and time.time() - prefetch.get('at', 0) < _PREFETCH_MAX_AGE):
                    return {'buffered_boundary': True}
                return None
            volume=_volume_by_serial.get(details['serial'])
        if mirrored:_notify_sse()
        volume_key=(details['identity'],details['serial'])
        with _jam_echo_driver_lock:
            poll_volume=time.monotonic()-_jam_volume_last_poll.get(volume_key,0)>30
            if poll_volume:_jam_volume_last_poll[volume_key]=time.monotonic()
        if poll_volume:_bg_thread(_refresh_volume,args=(details['serial'],))
        failure=np.get('playback_error') or {}
        failure_message=failure.get('message','') if ours and isinstance(failure,dict) and failure.get('type')!='buffering' and failure.get('terminal',True) else ''
        return dict(**({'volume':volume} if volume is not None else {}),error=failure_message,preserve=bool(preserve),
                    video_id=np['video_id'],entry_id=occurrence.get('entry_id',state['entry_id']),ended=finished,
                    playing=bool(np.get('playing')),confirmed=bool(np.get('playback_confirmed')),
                    processing=bool(np.get('playback_processing')),position_ms=state['duration_ms'] if finished else int(np.get('position_ms') or 0),
                    duration_ms=int(np.get('duration_ms') or 0),seek_revision=reported_seek,target_id='alexa:'+details['serial'])
    finally:_PLAYER_IDENTITY.reset(identity_token)

def _jam_send_echo(token, details, state):
    identity_token=_PLAYER_IDENTITY.set(details['identity'])
    try:
        if _now_playing.get('_jam_keep_playing_room') == token:
            return None
        serial=details['serial']
        if state:
            try:latest=_jam_rooms.transact(token)
            except (PermissionError,JamConflict):return None
            if details.get('device') not in latest['selected']:return None
            if state.get('action')!='volume' and (latest['entry_id'],latest['playing'],latest['seek_revision'],latest.get('transport_revision',1))!=(state['entry_id'],state['playing'],state['seek_revision'],state.get('transport_revision',1)):return None
        if state and state.get('action')=='volume':
            error=alexa_remote.remote.command(serial,'volume',state['value'])
            if not error:_record_volume_state(serial,state['value'],notify=True)
            return error
        if not state or not state['playing']:
            if state is None:
                if _now_playing.get('_jam_driver_room')!=token:return None
                if _jam_token_valid(token):
                    try:
                        if details.get('device') in _jam_rooms.transact(token)['selected']:return None
                    except (PermissionError,JamConflict):pass
            return alexa_remote.remote.command(serial,'pause')
        if not _jam_token_valid(token):return 'This Jam has ended.'
        with _np_lock:
            output=_playback_output.snapshot()
            staged=(_now_playing.get('_jam_driver_room')==token and _now_playing.get('_jam_driver_entry')==state['entry_id']
                    and _now_playing.get('_jam_driver_transport')==state.get('transport_revision',1)
                    and _now_playing.get('_jam_driver_seek')==state['seek_revision'] and _now_playing.get('playing')
                    and _now_playing.get('video_id')==state['video_id'] and _now_playing.get('queue_index')==state['queue_index'])
        # Echoes in one account share this occurrence, not an exclusive serial lease.
        if output['playback_output']!='alexa':_claim_alexa_output(serial,wait=False)
        metadata=state['queue'][state['queue_index']]
        if not staged:
            intent=time.time()
            with _np_lock:_now_playing.pop('_alexa_finished_token',None)
            _update_now_playing(queue=state['queue'],queue_index=state['queue_index'],queue_web_dirty=True,video_id=metadata['video_id'],title=metadata.get('title',''),
                artist=metadata.get('artist',''),thumbnail=metadata.get('thumbnail',''),duration_ms=metadata.get('duration_ms',0),
                position_ms=state['position_ms'],playing=True,playback_confirmed=False,playback_processing=True,
                _jam_driver_room=token,_jam_driver_entry=state['entry_id'],_jam_driver_transport=state.get('transport_revision',1),
                _jam_driver_seek=state['seek_revision'],_jam_driver_queue_version=state['queue_version'],alexa_intent_at=intent)
        with _np_lock:
            if (_now_playing.get('_jam_driver_entry') != state['entry_id']
                    or _now_playing.get('_jam_driver_transport') != state.get('transport_revision', 1)
                    or _now_playing.get('_jam_driver_seek') != state['seek_revision']):
                return None
            intent = _now_playing.get('alexa_intent_at')
            output_token = _playback_output.snapshot()['output_token']
            _arm_play(serial, metadata['video_id'], state['position_ms'])
        _ensure_audio_ready_for_play(metadata['video_id'], wait=False)
        _schedule_play_dispatch(serial, metadata['video_id'], state['position_ms'],
                                expected_intent=intent, expected_output=output_token)
        return None
    finally:_PLAYER_IDENTITY.reset(identity_token)

def _jam_drive(token):
    # Tests inject their transport; live workers never run provider calls in an HTTP request.
    if app.testing:return
    global _jam_echo_driver
    with _jam_echo_driver_lock:
        if _jam_echo_driver is None:
            from jam_echo import JamEchoDriver
            _jam_echo_driver=JamEchoDriver(_jam_rooms,_jam_send_echo,_jam_echo_snapshot,valid=_jam_token_valid)
    _jam_echo_driver.ensure(token)


def _jam_access_token():
    _jam_members.ensure()
    member = _jam_membership()
    if member:
        return session['jam'], member
    if session.get('jam'):
        return None, None
    if _logged_in() or _valid_key_supplied():
        return _jam_active_token(_jam_identity_id()), None
    return None, None


from jam_preparation import JamPreparation
_jam_preparation = JamPreparation(_jam_rooms, _jam_token_valid,
    lambda video: asyncio.run(Supporting.get_radio_queue(video)),
    lambda video: _ensure_audio_ready_for_play(video, prefetch=True), _spawn_for_identity)


def _jam_prepare(token, playback, expand=False):
    entry=_jam_cache().get(token)
    if not entry:return
    identity=_player_identity_for_user_id(entry['user_id']) if entry['user_id'] else 'owner'
    _jam_preparation.schedule(token,playback,identity,expand)


from jam_discovery import build_india_home
from jam_routes import JAM_ENDED_HTML, register_jam_routes


def _build_jam_india_home():
    return build_india_home(_get_ytmusic)


register_jam_routes(
    app,
    jam_members=_jam_members, rooms=_jam_rooms, cache=_jam_cache, membership=_jam_membership,
    identity_id=_jam_identity_id, access_token=_jam_access_token, token_valid=_jam_token_valid,
    active_token=_jam_active_token, url=_jam_url, open_room=_jam_open, close_all=_jam_close_all,
    prune_records=_jam_prune_records, purge_token=_jam_purge_token,
    clear_stale_jam_cookie=_clear_stale_jam_cookie,
    logged_in=_logged_in, valid_key_supplied=_valid_key_supplied,
    mu_web_identity=_mu_web_identity, player_identity_for_user_id=_player_identity_for_user_id,
    player_identity=_PLAYER_IDENTITY, no_store=_no_store, valid_video_id=_valid_video_id,
    error_response=error_response,
    device_serial=_jam_device_serial, drive=_jam_drive, prepare=_jam_prepare,
    safe_now_playing=_jam_safe_now_playing, np_lock=_np_lock, np_snapshot=_np_snapshot,
    jam_now_playing=_now_playing, mobile_devices=_mobile_devices,
    playback_output=_playback_output, reset_progress=_reset_progress,
    bump_playback_generation=_bump_playback_generation, notify_sse=_notify_sse,
    serve_youtube_stream=_serve_youtube_stream, build_jam_india_home=_build_jam_india_home,
)


from amazon_routes import register_amazon_routes

alexa_proxy_login = register_amazon_routes(app, _runtime)


from profile_routes import register_profile_routes

register_profile_routes(app, _runtime)


from youtube_browser_routes import register_youtube_browser_routes

_browser_owner_id, _browser_profile_key = register_youtube_browser_routes(app, _runtime)


from youtube_form_routes import register_youtube_form_routes

register_youtube_form_routes(app, _runtime)


def _active_logged_out_echo():
    output = _playback_output.snapshot()
    if output['playback_output'] != 'alexa' or getattr(alexa_remote.remote, 'connection_state', None) is not False:
        return None
    current = _get_now_playing()
    serial = output.get('output_serial')
    if not serial or not current.get('video_id') or not (current.get('playing') or current.get('playback_processing') or (current.get('playback_confirmed') and not current.get('_alexa_finished_token'))):
        return None
    raw = next((d for d in getattr(alexa_remote.remote, '_devices_raw', []) if d.get('serialNumber') == serial), {})
    return {'serial':serial, 'name':raw.get('accountName') or 'Alexa', 'online':True, 'logged_out':True, 'controllable':False}


@app.before_request
def guard_logged_out_echo_controls():
    path=request.path.rstrip('/')
    controls={'/alexa/command','/alexa/seek','/alexa/play','/alexa/play_queue','/alexa/shuffle_queue',
              '/alexa/queue_add','/alexa/queue_remove','/alexa/queue_reorder','/alexa/clear','/api/app/queue'}
    if request.method == 'POST' and path in controls:
        out=_playback_output.snapshot()
        body=request.get_json(silent=True) or {}
        target=str(body.get('serial') or '')
        physical_target=target and not target.startswith('mobile:') and target != 'phone'
        if not _alexa_access_enabled() and (physical_target or out['playback_output'] == 'alexa'):
            return error_response('Amazon access is disabled. Choose a phone or browser.', 403, code='alexa_access_disabled')
        if getattr(alexa_remote.remote, 'connection_state', None) is False and (physical_target or out['playback_output']=='alexa'):
            return error_response('Sign in to Amazon to control Alexa, or choose another playback device.',409,code='amazon_login_required')


@app.route("/alexa/devices/", methods=["GET"])
def alexa_devices():
    refresh = request.args.get("refresh") == "1"
    devices, error = alexa_remote.remote.devices(refresh=refresh)
    if error:
        retained = _active_logged_out_echo()
        if getattr(alexa_remote.remote, 'connection_state', None) is False:
            return jsonify({'devices':[retained] if retained else [], 'amazon_connected':False})
        return error_response(error, 502)
    return jsonify({'devices': devices, 'amazon_connected':True})


@app.route("/alexa/volume/", methods=["GET"])
def alexa_volume():
    serial = _effective_serial(request.args.get("serial"))
    if not serial:
        return error_response('missing "serial"', 400)
    volume, error = _read_alexa_volume(serial)
    if error:
        cached_volume = _get_volume_state(serial)
        return jsonify({
            'volume': cached_volume,
            'available': cached_volume is not None,
            'stale': cached_volume is not None,
            'error': error,
        })
    return jsonify({'volume': volume, 'available': True, 'stale': False})


from echo_dispatch import build_echo_dispatch

(
    _accept_verified_alexa_retry,
    _known_alexa_auth_failure,
    _stop_alexa_auth_failure,
    _report_alexa_auth_denial,
    _fail_play_dispatch,
    _device_dispatch_failed,
) = build_echo_dispatch(_runtime)


from echo_command_routes import register_echo_command_routes

alexa_command = register_echo_command_routes(app, _runtime)


from echo_event_routes import register_echo_event_routes

_reconcile_buffered_alexa_start = register_echo_event_routes(app, _runtime)


from home_sources import build_home
from recommendations import build_mix

CHARTS_COUNTRY = os.environ.get("CHARTS_COUNTRY", "IN")


@app.route("/api/home/", methods=["GET"])
def get_home():
    identity = _current_identity()

    def build():
        def personal_home():
            return _with_youtube_auth_renewal(
                lambda: _get_ytmusic_home(identity).get_home(limit=40), identity)
        return asyncio.run(build_home(personal_home, _get_ytmusic, CHARTS_COUNTRY))

    feed, stale = _home_cache.read(identity, _credential_stamp(_yt_auth_file(identity)), build,
                                   force=request.args.get('refresh') == '1')
    if feed is None:
        return jsonify(schemaVersion=home_feed.SCHEMA_VERSION, generatedAt=int(time.time()),
                       partial=True, stale=stale, filters=[{'id': 'all', 'label': 'All'}], shelves=[])
    return jsonify(dict(feed, stale=True) if stale else feed)


@app.route("/recommendations/", methods=["GET"])
def get_recommendations():
    identity = _current_identity()
    generation = _credential_stamp(_yt_auth_file(identity))

    def build():
        history_client = (lambda: _get_ytmusic_home(identity)) if generation else None
        return asyncio.run(build_mix(Supporting, history_client, _valid_video_id)) or None

    items, _ = _recs_cache.read(identity, generation, build, force=request.args.get('refresh') == '1')
    if items is None:
        return jsonify(error='Recommendations are temporarily unavailable.'), 503, {'Retry-After': '2'}
    return jsonify(items)


from history_routes import register_history

register_history(app, identity=lambda: _current_identity(),
                 connected=lambda account: bool(_yt_auth_file(account)),
                 client=lambda: _get_ytmusic_home(), valid_video_id=_valid_video_id)


from like_routes import register_like_routes

api_get_liked_songs = register_like_routes(app, _runtime)


from now_playing_routes import register_now_playing_routes

register_now_playing_routes(app, _runtime)


from play_routes import register_play_routes

extract_youtube_video_id = register_play_routes(app, _runtime)


from queue_routes import register_queue_routes

register_queue_routes(app, _runtime)


from search_routes import register_search_routes

register_search_routes(app, _runtime)


from library_routes import register_library_routes

register_library_routes(app, _runtime)


from album_routes import register_album_routes
from artist_routes import register_artist_routes
from explore_routes import register_explore_routes

register_album_routes(app, catalog_client=_catalog_client, anonymous_client=lambda: YTMusic(),
                      valid_video_id=_valid_video_id)
register_artist_routes(app, catalog_client=_catalog_client, anonymous_client=lambda: YTMusic())
register_explore_routes(app, catalog_client=_catalog_client, signed_in_client=_signed_in_catalog_client)


from browser_lyrics import BrowserLyrics
from track_routes import register_track_routes

_browser_lyrics = BrowserLyrics()
register_track_routes(app, _runtime)


@app.context_processor
def _browser_cache_scope():
    # A new login must not reuse an earlier browser session's private UI state.
    sid = session.get('mu_sid') or session.get('sid')
    if not sid:
        return {'browser_scope': ''}
    message = f"browser-cache:{_current_identity()}:{sid}".encode()
    return {'browser_scope': hmac.new(app.secret_key.encode() if isinstance(app.secret_key, str)
                                      else app.secret_key, message, hashlib.sha256).hexdigest()[:32]}


def _render_root_shell():
    # Serve the remote UI at the bare domain so the address bar shows just
    # the host, not /remote/. A valid API key is also a complete owner
    # credential, even when username/password login is configured. This matters
    # for direct deep links: the browser can open `/artist?...&key=...` in a
    # new tab before a session cookie has been adopted by the new document.
    if _valid_key_supplied():
        is_auth = _ytmusic_is_authenticated()
        return _no_store(app.make_response(render_template(
            "remote.html", asset_v=_STATIC_VERSION,
            jam_guest=False, remote_username=REMOTE_USER,
            is_authenticated=is_auth)))
    if not _remote_login_enabled():
        # A valid legacy key may enter at any canonical SPA URL. Keep it in
        # memory for API calls; router initialization removes it from history.
        if not _valid_key_supplied():
            return redirect('/remote/')
        is_auth = _ytmusic_is_authenticated()
        return _no_store(app.make_response(render_template(
            "remote.html", asset_v=_STATIC_VERSION,
            jam_guest=False, remote_username=REMOTE_USER,
            is_authenticated=is_auth)))
    is_auth = _ytmusic_is_authenticated()
    if _logged_in():
        mu_user = _mu_web_identity()
        return _no_store(app.make_response(render_template(
            "remote.html", asset_v=_STATIC_VERSION,
            remote_username=(mu_user or {}).get('username') or REMOTE_USER,
            can_sign_out=True,
            is_authenticated=is_auth)))
    if _jam_guest():
        return _no_store(app.make_response(render_template(
            'remote.html', asset_v=_STATIC_VERSION,
            jam_guest=True, remote_username='Jam guest', is_authenticated=False,
            jam_invite_path='/jam-invite/' + (_jam_members.invite(session['jam']) or ''))))
    # Keep the stale marker long enough to render an explicit terminal Jam
    # page. Clearing it first used to make a guest refresh land on /login/.
    if session.get('jam'):
        session.pop('jam', None)
        session.pop('jam_member', None)
        return _no_store(app.make_response((JAM_ENDED_HTML, 410)))
    target = _safe_spa_target(request.full_path.rstrip('?'))
    if target == '/':
        return redirect('/login/')
    return redirect('/login/?next=' + quote(target, safe=''))


# Dedicated bounded journal: the request/playback threads only enqueue records.
_status_journal = Journal(os.environ.get('STATUS_LOG_DB') or os.path.join(os.path.dirname(DB_FILE), 'status_logs.sqlite3'),
                          secrets=lambda: (API_KEY, app.secret_key))


def _status_log_context():
    if not has_request_context(): return {}
    quiet = request.path.startswith(('/api/status', '/static/')) or request.path.rstrip('/') == '/status'
    return {'request_id': request.environ.get('musicbox.trace', ''),
            'route': str(request.url_rule) if request.url_rule else '/unmatched', 'quiet': quiet}


def _deliver_error_alert(subject, text):
    from multiuser.mailer import Mailer, MailResult
    layer = _multiuser_layer
    if layer is None:
        return MailResult('disabled', 'Account mail is not configured.')
    recipient = layer.config.admin_email
    if not recipient:
        owner = layer.db.fetchone("SELECT email FROM users WHERE role='owner' AND status='active' AND email_verified=1 ORDER BY created_at LIMIT 1")
        recipient = owner['email'] if owner else ''
    if not recipient:
        return MailResult('disabled', 'No administrator email is configured.')
    return Mailer(layer.mailer.config, logger=None).send(recipient, subject, text)


from error_alerts import ErrorAlerts
_error_alerts = ErrorAlerts(_deliver_error_alert)
_status_journal.error_callback = _error_alerts.submit


_status_log_handler = JournalHandler(lambda: _status_journal, _status_log_context)
logging.getLogger().addHandler(_status_log_handler)
_status_original_thread_hook = threading.excepthook


def _status_thread_exception(args):
    frames = traceback.extract_tb(args.exc_traceback)[-12:]
    _status_journal.record('ERROR', 'thread', f'Background thread {getattr(getattr(args, "thread", None), "name", "unknown")} failed: {args.exc_type.__name__}: {args.exc_value}',
        trace='\n'.join(f'{os.path.basename(frame.filename)}:{frame.lineno} in {frame.name}' for frame in frames))
    _status_original_thread_hook(args)


threading.excepthook = _status_thread_exception


from status_routes import register_status_routes

_status_snapshot = register_status_routes(app, _runtime)


_status_watchdog_keys = set()


def _status_watchdog_once():
    global _status_watchdog_keys
    snapshot = _status_snapshot()
    active = {}
    for alert in snapshot['alerts']:
        if alert['level'] == 'critical': active['health:'+alert['title']] = alert['title'] + ': ' + alert['detail']
    for attempt in snapshot['active_fetches']:
        if time.time()-attempt['started_at'] > 120:
            active['fetch:'+attempt['video_id']] = 'Audio fetch has been active for more than 120 seconds: ' + attempt['video_id']
    for key in _status_watchdog_keys | active.keys():
        _status_journal.condition(key, key in active, active.get(key, ''))
    _status_watchdog_keys = set(active)


def _status_watchdog_loop():
    while True:
        time.sleep(60)
        try: _status_watchdog_once()
        except Exception:
            _status_journal.condition('watchdog-collector', True, 'The server health watchdog could not collect local health data.')
        else:
            _status_journal.condition('watchdog-collector', False, '')


threading.Thread(target=_status_watchdog_loop, daemon=True, name='status-watchdog').start()



from playback_timers import PlaybackTimers, same_output as _sleep_same_output
_playback_timers = PlaybackTimers(get_db)


from timer_routes import register_timer_routes

_expire_playback_timer, _playback_timer_loop = register_timer_routes(app, _runtime)


threading.Thread(target=_playback_timer_loop, daemon=True, name='playback-sleep-timers').start()


@app.route("/", methods=["GET"])
def root():
    if not (_logged_in() or _valid_key_supplied() or _jam_guest() or session.get('jam')):
        return welcome()
    return _render_root_shell()


@app.route("/welcome", methods=["GET"])
def welcome():
    base = _multiuser_layer.config.base_path if _multiuser_layer else '/admin'
    return _no_store(app.make_response(render_template(
        "landing.html", asset_v=_STATIC_VERSION, admin_login_url=base + '/login/')))


def spa_document():
    # Every recognized SPA document is shell-first. Do not validate or resolve
    # album/playlist/artist/search parameters here: this is the document
    # request, not the detail request. The browser must receive remote.html
    # first so its router can issue the backend request and display any backend
    # error in the app. Only paths that are not registered SPA documents reach
    # the document-level 404 handler.
    return _render_root_shell()


def spa_path_document(_detail_id=None):
    """Serve the same shell for a path-style deep link."""
    return _render_root_shell()


def _spa_endpoint_name(_spa_document_path):
    """Distinct endpoint names per canonical path. Without the trailing-slash
    suffix here, registering `/album` and `/album/` would collide on the same
    endpoint name and Flask would raise `AssertionError`. `_spa_document_path`
    itself already includes the trailing slash for the slash variant, so the
    path itself naturally differentiates the two before naming."""
    return 'spa_document_' + _spa_document_path.strip('/').replace('/', '_').replace('-', '_')

for _spa_document_path in _SPA_DOCUMENT_PATHS:
    # strict_slashes=False lets each canonical rule dispatch both `/album` and
    # `/album/` without forcing a 308 redirect that could clobber the
    # original query string. This is cleaner than registering two rules per
    # path because it sidesteps duplicate-endpoint mapping entirely.
    app.add_url_rule(
        _spa_document_path,
        endpoint=_spa_endpoint_name(_spa_document_path),
        view_func=spa_document,
        methods=['GET', 'HEAD'],
        strict_slashes=False,
    )

# Also accept path-style links copied from older versions or external clients.
# The shell is still returned first; router.js receives the identifier through
# the normalized query URL only when the browser has loaded the document.
for _spa_path, _spa_converter in (
    ('/album/<string:_detail_id>', 'album'),
    ('/playlist/<string:_detail_id>', 'playlist'),
    ('/artist/<string:_detail_id>', 'artist'),
    ('/artist/<string:_detail_id>/songs', 'artist_songs'),
    ('/artist/songs/<string:_detail_id>', 'artist_songs_prefix'),
):
    app.add_url_rule(
        _spa_path,
        endpoint='spa_path_' + _spa_converter,
        view_func=spa_path_document,
        methods=['GET', 'HEAD'],
        strict_slashes=False,
    )


@app.route("/setup/", methods=["GET", "POST"])
def index():
    hex_value = ""
    if request.method == "POST":
        apiurl_input = request.form.get("apiurl_input")
        playlist_input = request.form.get("playlist_input")
        if apiurl_input: hex_value = Supporting.encode_to_hex(apiurl_input)
        elif playlist_input: hex_value = Supporting.playlist_url_to_encoded_id(playlist_input) or 'Could not find a playlist id in that URL.'
        else: hex_value = 'Please fill the form to get encoded output.'
    return render_template("index.html", hex_value=hex_value)


@app.route("/privacy_policy/", methods=["GET"])
def privacy_policy():
    return render_template("privacy_policy.html")


@app.route("/terms_of_use/", methods=["GET"])
def terms_of_use():
    return render_template("terms_of_use.html")


@app.route("/favicon.ico")
def favicon():
    svg = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
<rect width="32" height="32" rx="6" fill="#0a0a0a"/>
<rect x="4" y="14" width="4" height="14" rx="1" fill="#e8590c"/>
<rect x="10" y="6" width="4" height="22" rx="1" fill="#e8590c"/>
<rect x="16" y="10" width="4" height="18" rx="1" fill="#e8590c"/>
<rect x="22" y="4" width="4" height="24" rx="1" fill="#e8590c"/>
</svg>'''
    return Response(svg, mimetype='image/svg+xml')


from pwa_routes import register_pwa

register_pwa(app, _TEMPLATE_STATIC_DIR, _STATIC_VERSION)


# Main entry point
# The multi-user layer is additive and disabled unless MULTI_USER_ENABLED=1.
# Explicitly configured authentication fails closed on initialization errors;
# an unavailable identity database must not enable a legacy fallback.
try:
    from multiuser import init_multiuser as _init_multiuser

    _multiuser_layer = _init_multiuser(app)
    def _amazon_access_policy(identity, email=None):
        if _multiuser_layer is None:
            return None
        user_id = _identity_account_id(identity)
        user = _multiuser_layer.accounts.get_user(user_id) if user_id else None
        if not _multiuser_layer.alexa_access.eligible(user):
            return 'Amazon access requires an active account, admin permission and a verified email.'
        # Amazon proves its own account during sign-in. The identifier may be
        # different from the Music Box mailbox, including a mobile number.
        return None
    if _multiuser_layer is not None:
        alexa_remote.set_access_policy(_amazon_access_policy)
        def _remember_amazon_identity(identity, email, customer_id):
            user_id = _identity_account_id(identity)
            if email is None:
                if user_id:
                    _multiuser_layer.alexa_access.unlink_amazon(user_id)
                return
            if not user_id:
                raise ValueError('An authenticated Music Box account is required.')
            _multiuser_layer.alexa_access.link_amazon(user_id, email, customer_id)
        alexa_remote.set_identity_hook(_remember_amazon_identity)

    if _multiuser_layer is not None:
        # Deleting the row is only the beginning: the queue snapshot, the Amazon
        # session, the credential file, the download jar and the Chromium profile
        # belong to this module, so this module is what erases them.
        _multiuser_layer.accounts.set_purge_hook(_purge_account_artifacts_hook)
        # A disconnect deletes the database row; the files and the live session are
        # this module's, so the account layer calls back for those too.
        _multiuser_layer.accounts.set_artifact_hook(_provider_artifact_hook)
        # The panel may start a YouTube sign-in for an account and show the
        # server account's health. Those functions live in this module because
        # they own the sidecar and the credential files, not the account layer.
        _multiuser_layer.youtube_admin = _YouTubeAdminHooks()
        # Only a delete can put work in that queue, and only this layer deletes
        # accounts -- so a single-owner install never pays for the sweep.
        threading.Thread(target=_account_purge_sweeper, daemon=True,
                         name='account-purge-sweeper').start()
except Exception:  # noqa: BLE001 - optional subsystem must not break startup
    _multiuser_layer = None
    raise RuntimeError("Multi-user authentication initialization failed; refusing to start") from None

if _YOUTUBE_STREAMING_ENABLED:
    warm_shared_downloader()

    def _initialize_youtube_stream():
        try:
            _youtube_stream_for(_OWNER_IDENTITY).prepare_playback()
        except StreamError:
            logger.warning('YouTube streaming client will retry initialization on playback.')
    _audio_jobs.submit('__youtube_stream_init__', _initialize_youtube_stream)

if __name__ == "__main__":
    import waitress
    start_youtube_server_keepalive()
    # Keep enough workers for simultaneous catalog/device calls. The legacy
    # SSE compatibility endpoint is finite and no longer owns a worker.
    waitress.serve(app, host="0.0.0.0", port=5000, threads=16)
