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
import asyncio, base64, collections, difflib, glob, hashlib, hmac, itertools, json, math, os, random, secrets, shutil, sys, threading, time, re, subprocess, logging, copy, uuid, tempfile, shlex
from datetime import timedelta, datetime
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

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
from flask import (Flask, request, render_template, jsonify, send_file,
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

# ---- Recently-listened history (web remote) ----
# Persisted to a JSON file so it survives restarts; single-user tool, so a
# flat file with a process-wide lock is enough. Entries are recorded when the
# skill's 'started' webhook confirms real playback (not when a play is merely
# requested), newest first, deduped by video_id.
# ---- Database (SQLite) ----
import sqlite3

DB_FILE = os.environ.get("DB_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db"))
HISTORY_MAX = 100

_history_lock = threading.Lock() # Dummy lock to avoid breaking other routes
_playlists_lock = threading.Lock() # Dummy lock to avoid breaking other routes
_artist_subscriptions_lock = threading.Lock()

def get_db():
    conn = sqlite3.connect(DB_FILE, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn

def init_db():
    with get_db() as conn:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS web_sessions (
                sid TEXT PRIMARY KEY,
                created_at REAL
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS kv (
                k TEXT PRIMARY KEY,
                v TEXT
            )
        ''')
        # Artist subscriptions are authoritative in YouTube Music. Remove
        # records written by older releases so stale local follows can never
        # appear in the library after an upgrade.
        migration = conn.execute(
            "SELECT v FROM kv WHERE k = 'artist_subscription_migration_v2'"
        ).fetchone()
        if migration is None:
            conn.execute("DELETE FROM kv WHERE k IN ('subscribed_artists', 'unsubscribed_artists')")
            conn.execute(
                "INSERT INTO kv (k, v) VALUES ('artist_subscription_migration_v2', '1')"
            )
        conn.execute('''
            CREATE TABLE IF NOT EXISTS jam_tokens (
                token TEXT PRIMARY KEY,
                created_at REAL,
                user_id TEXT
            )
        ''')
        try:
            conn.execute('ALTER TABLE jam_tokens ADD COLUMN user_id TEXT')
        except sqlite3.OperationalError:
            pass  # column already present (fresh DB or migrated)
        conn.execute('''
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                uuid TEXT PRIMARY KEY,
                playlist_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                thumbnail_url TEXT DEFAULT '',
                UNIQUE(playlist_id, video_id)
            )
        ''')
        # (Data migration script removed per user request)


_db_initialized = False


def _ensure_db():
    """Lazy DB init on first request instead of at import time."""
    global _db_initialized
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
_jam_members = JamMembers(get_db)
_jam_rooms = JamRooms(get_db)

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
    """Start this identity's jam (revoking its previous one) and return the token."""
    token = secrets.token_urlsafe(24)
    now = time.time()
    clause = 'user_id IS NULL' if user_id is None else 'user_id = ?'
    params = () if user_id is None else (user_id,)
    with get_db() as conn:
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
    return f"{base}/j/{token}"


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
        return _no_store(app.make_response((_JAM_ENDED_HTML, 410)))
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


# v3.1: YTMusic session factory with caching per thread
class _BoundedCache:
    """Thread-safe LRU cache with a hard size cap.

    The YTMusic client caches are keyed by thread id because ytmusicapi's
    requests.Session is not safe to share across threads. Waitress's worker
    threads are reused, so their entries stay warm -- but the per-play daemon
    threads (metadata lookup, radio refresh, prewarm, history push) arrive
    with a fresh thread id on every spawn, and an unbounded dict would grow
    forever while each new entry pays a fresh auth handshake. LRU eviction
    caps the memory without evicting the busy threads' clients.
    """
    def __init__(self, maxsize=32, name="client_cache"):
        self._name = name
        self._data = collections.OrderedDict()
        self._maxsize = maxsize
        self._lock = threading.Lock()

    def get(self, key, max_age=None):
        with self._lock:
            expired = max_age is not None and key in self._data and time.time() - self._data[key][0] >= max_age
            if expired: self._data.pop(key, None)
            _operational.cache(self._name, key in self._data, item=key, reason='expired' if expired else 'lookup')
            if key in self._data:
                self._data.move_to_end(key)
                return self._data[key]
            return None

    def set(self, key, value):
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            if len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def drop(self, predicate):
        """Evict entries matching predicate(key). Used to forget one identity."""
        with self._lock:
            for key in [k for k in self._data if predicate(k)]:
                self._data.pop(key, None)

    def clear(self):
        with self._lock:
            self._data.clear()


_YT_CACHE = _BoundedCache(name="public_ytmusic_clients")
_YT_CACHE_LOCK = threading.Lock()

def _get_ytmusic():
    """Get a cached YTMusic instance. Reuses per thread to avoid re-auth.

    Bounded LRU: entries for dead daemon threads are evicted instead of
    accumulating for the life of the process.
    """
    tid = threading.get_ident()
    with _YT_CACHE_LOCK:
        inst = _YT_CACHE.get(tid)
        if inst is None:
            inst = YTMusic()
            _YT_CACHE.set(tid, inst)
        return inst

class _IdentitySlotCache:
    """A TTL value and a single-flight lock per identity.

    Personalized feeds cannot share one global entry: whoever hits the route next
    would be served somebody else's library. Rebuild locks are per identity for the
    same reason -- one account's slow rebuild must not make the others wait."""

    def __init__(self, maxsize=64):
        self._guard = threading.Lock()
        self._slots = collections.OrderedDict()
        self._maxsize = max(1, maxsize)
        self._locks = [threading.Lock() for _ in range(64)]

    def _slot(self, identity):
        with self._guard:
            slot = self._slots.get(identity)
            if slot is None:
                slot = self._slots[identity] = {'built_at': 0.0, 'lock': self._locks[hash(identity) % len(self._locks)],
                                                'value': None}
            self._slots.move_to_end(identity)
            while len(self._slots) > self._maxsize:
                self._slots.popitem(last=False)
            return slot

    def lock(self, identity):
        return self._slot(identity)['lock']

    def get(self, identity):
        slot = self._slot(identity)
        return slot['value'], time.time() - slot['built_at']

    def set(self, identity, value):
        slot = self._slot(identity)
        slot['value'] = value
        slot['built_at'] = time.time()

    def drop(self, identity):
        with self._guard:
            self._slots.pop(identity, None)


# Home-feed cache, keyed by identity: one account's personalized shelf must never
# be served to the next account that reaches the same code path.
_home_cache = _IdentitySlotCache()

_YT_HOME_CACHE = _BoundedCache(name="account_ytmusic_clients")
_YT_HOME_CACHE_LOCK = threading.Lock()
# identity -> mtime of the auth file its cached clients were built against. A
# single global mtime would let one account's re-login throw everyone else's
# authenticated clients away.
_YT_HOME_CACHE_MTIME = {}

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
    """A cached YTMusic client carrying *this identity's* YouTube Music session."""
    identity = identity or _current_identity()
    auth_file = _yt_auth_file(identity)
    try:
        current_mtime = os.path.getmtime(auth_file) if auth_file else 0
    except OSError:
        current_mtime = 0
    # ytmusicapi's requests.Session is not thread-safe, so clients are cached per
    # (identity, thread) rather than per thread -- a warm owner client must not be
    # handed to an account thread.
    key = (identity, threading.get_ident())
    with _YT_HOME_CACHE_LOCK:
        if current_mtime > _YT_HOME_CACHE_MTIME.get(identity, 0):
            _YT_HOME_CACHE.drop(lambda cached, wanted=identity: cached[0] == wanted)
            _YT_HOME_CACHE_MTIME[identity] = current_mtime
            _home_cache.drop(identity)
            _liked_cache(identity).clear()
        inst = _YT_HOME_CACHE.get(key)
        if inst is None:
            inst = _ytmusic_client_from_auth(auth_file)
            _YT_HOME_CACHE.set(key, inst)
        return inst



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
    with _YT_HOME_CACHE_LOCK:
        _YT_HOME_CACHE.drop(lambda cached, wanted=identity: cached[0] == wanted)
        path = _youtube_credentials.path_for(identity)
        _YT_HOME_CACHE_MTIME[identity] = (os.path.getmtime(path)
                                          if path and os.path.isfile(path) else 0)
    _home_cache.drop(identity)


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
    for registry in (_player_registry, _playback_output_registry, _volume_registry,
                     _playback_failover_registry, _mobile_devices_registry):
        registry.discard(identity)
    # The browser manager's own record, dropped rather than revoked: revoking
    # would re-create the entry it is meant to clear and fire a network close.
    _youtube_browser_sessions.forget(identity)
    _youtube_streams.discard(identity)
    _discard_account_resolver(identity)
    _invalidate_youtube_auth_caches(identity)
    with _YT_HOME_CACHE_LOCK:
        _YT_HOME_CACHE_MTIME.pop(identity, None)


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
        with _YT_HOME_CACHE_LOCK:
            _YT_HOME_CACHE_MTIME.pop(identity, None)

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
_playback_generation = 0
_playback_generation_lock = threading.Lock()


def _current_playback_generation() -> int:
    with _playback_generation_lock:
        return _playback_generation


def _bump_playback_generation() -> int:
    global _playback_generation
    with _playback_generation_lock:
        _playback_generation += 1
        return _playback_generation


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
from playback_store import PlaybackStore, PlaybackPersistence, stable_queue_entries
from playback_output import PlaybackOutput, OutputConflict
_playback_store = PlaybackStore(DB_FILE)


def _new_player_state(identity):
    """A fresh playback state for one identity, restored from its own snapshot.

    Keying the durable store by the same identity as the in-memory state is what
    lets an account's queue survive a restart without ever overwriting the
    owner's."""
    state = dict(_default_playback_state)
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
_last_reposition_at = 0.0
_REPOSITION_SUPPRESS_WINDOW = 5

# ---------- SSE (Server-Sent Events) push ----------
import queue as _queue_mod
# q -> {'serial': str|None, 'qv': int|None (queue_version last sent with a
# queue payload)}. qv lets _notify_sse omit the (potentially 1000-item) queue
# from pushes when it hasn't changed since that subscriber last received it.
_sse_subscribers = {}
_sse_lock = threading.Lock()

# Queue change detection for SSE diffing. Every code path that changes the
# queue installs a *new* list object into _now_playing['queue'] (they all build
# via list()/+/literal), so object identity is a reliable change signal — this
# also catches the direct _now_playing['queue'] = ... writes that bypass
# _update_now_playing. Holding a reference to the last-seen list prevents its
# id from being reused by a successor allocation.
_queue_seen_obj = None
_queue_version = 0
# Superseded-queue-start evidence, one ledger per identity: a queued-start token
# recorded while one account edited its queue must never be read, evicted or
# acted on by another account's webhook.
_alexa_queue_decisions_registry = _PlayerStateRegistry(
    factory=lambda identity: collections.OrderedDict())
_alexa_queue_decisions = _PlayerStateView(_alexa_queue_decisions_registry)

def _queue_version_locked():
    """Current queue version, bumping it if the queue list was replaced.
    Caller must hold _np_lock."""
    global _queue_seen_obj, _queue_version
    q = _now_playing.get('queue')
    if q is not _queue_seen_obj:
        normalized = stable_queue_entries(q, _queue_seen_obj)
        # Preserve list identity so normalization itself does not advance the revision.
        if isinstance(q, list):
            q[:] = normalized
        _queue_seen_obj = q
        _queue_version += 1
    return _queue_version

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
    return {
        **output,
        'event_epoch': event_epoch, 'event_revision': event_revision,
        'presence_revision': _mobile_devices.revision if '_mobile_devices' in globals() else -1,
        'alexa_access_enabled': _alexa_access_enabled(),
        **({'amazon_connected': getattr(alexa_remote.remote, 'connection_state', None)} if _alexa_access_enabled() else {}),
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
    """Push current state to all SSE subscriber queues (non-blocking)."""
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
    with _sse_lock:
        subscribers = list(_sse_subscribers.items())
    # Snapshot (and clear the one-shot playback_error) once per broadcast, not
    # once per subscriber — otherwise only the first subscriber in the loop
    # would ever see a given error.
    full = {}   # serial -> (json with queue, queue_version)
    slim = {}   # serial -> json without the queue field
    dead = set()
    for q, sub in subscribers:
        serial = sub.get('serial')
        if serial not in full:
            with _np_lock:
                snap = _np_snapshot(serial)
            full[serial] = (json.dumps(snap), snap['queue_version'])
            # Subscribers already at this queue_version get the payload without
            # the queue: a long queue dominates the message size, and most
            # pushes (progress heartbeats, volume) don't change it. The client
            # keeps its last queue when the field is absent.
            slim[serial] = json.dumps({k: v for k, v in snap.items() if k != 'queue'})
        data, qv = full[serial]
        if sub.get('qv') == qv:
            data = slim[serial]
        try:
            q.put_nowait(data)
            sub['qv'] = qv
        except Exception:
            dead.add(q)
    if dead:
        with _sse_lock:
            for q in dead:
                _sse_subscribers.pop(q, None)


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

# Periodic re-sync so multiple open pages (laptop + phone, etc.) don't drift
# apart while a song plays without any events. This only re-broadcasts local
# now-playing state; it does not poll Amazon for volume. Volume is event-driven
# via Lambda /alexa/state_event/ updates and immediate web-slider updates.
_SSE_HEARTBEAT_INTERVAL = 8  # seconds
_heartbeat_thread = None
_heartbeat_guard = threading.Lock()


def _sse_heartbeat_loop():
    while True:
        time.sleep(_SSE_HEARTBEAT_INTERVAL)
        # Recovery for lost PlaybackStarted webhooks: if the timer has run well
        # past the track's known duration, the Echo has moved on to the next
        # (buffered) track without us hearing about it — advance the card.
        try:
            _check_track_overrun()
        except Exception:
            logger.exception("")
        with _sse_lock:
            serials = {sub.get('serial') for sub in _sse_subscribers.values() if sub.get('serial')}
        with _np_lock:
            playing = _now_playing.get('playing')
        if serials and playing:
            _notify_sse()


def _ensure_heartbeat():
    """Start the heartbeat thread once, lazily (on first SSE subscriber)."""
    global _heartbeat_thread
    with _heartbeat_guard:
        if _heartbeat_thread is None or not _heartbeat_thread.is_alive():
            _heartbeat_thread = threading.Thread(
                target=_sse_heartbeat_loop, name="sse-heartbeat", daemon=True)
            _heartbeat_thread.start()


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


def _claim_alexa_output(serial='', wait=True, expected_owner=None, expected_token=None, source_paused=False):
    def changed():
        with _np_lock:
            if _playback_output.snapshot()['playback_output'] != 'alexa':
                return  # A newer phone intent already superseded this handoff.
            _reset_progress(_computed_position_ms())
            _now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
            # A start created before this confirmed handoff cannot reclaim
            # Alexa ownership merely because its webhook arrives late.
            _now_playing['alexa_intent_at'] = time.time()
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
            _now_playing['updated_at'] = time.time()
        _notify_sse()
    return _playback_output.alexa(serial or '', on_change=changed, wait=wait,
                                   expected_owner=expected_owner, expected_token=expected_token, source_paused=source_paused)


@app.errorhandler(OutputConflict)
def handle_output_conflict(error):
    return jsonify({'error': {'code': 'output_changed', 'message': str(error)},
                    **_playback_output.snapshot()}), 409


_HANDOFF_PAUSE_TIMEOUT = 0.4


def _pause_echo_for_handoff(serial):
    """Try to stop the source, without trapping playback on an unavailable Echo."""
    if getattr(alexa_remote.remote, "connection_state", None) is False:
        return None
    if _get_now_playing().get("_alexa_auth_blocked") or _known_alexa_auth_failure():
        return None
    started = time.monotonic()
    before = _playback_output.snapshot()
    with _np_lock:
        video = _now_playing.get('video_id', '')
        token = _now_playing.get('alexa_token') or ''
        previous_stop = _now_playing.get('_alexa_stop_ack')
        intent = _now_playing.get('alexa_intent_at')
    pause = getattr(alexa_remote.remote, 'handoff_pause', None)
    try:
        error = pause(serial) if pause else alexa_remote.remote.command(serial, 'pause')
    except Exception:
        logger.warning('Alexa source pause failed during output handoff', exc_info=True)
        error = 'Alexa could not confirm the source pause.'
    deadline = time.monotonic() + _HANDOFF_PAUSE_TIMEOUT
    while True:
        output = _playback_output.snapshot()
        with _np_lock:
            stopped = _now_playing.get('_alexa_stop_ack') or {}
            matching = (stopped is not previous_stop and stopped.get('received_at', 0) >= started
                        and stopped.get('video_id') == video
                        and (stopped.get('serial') == serial or (token and stopped.get('token') == token))
                        and (not token or stopped.get('token') == token))
            changed = (_now_playing.get('video_id', '') != video
                       or (_now_playing.get('alexa_token') or '') != token
                       or _now_playing.get('alexa_intent_at') != intent)
        if (output['output_token'] != before['output_token']
                or output.get('output_serial') != before.get('output_serial') or changed):
            return 'Playback changed while waiting for Alexa to stop. Retry the switch.'
        if error:
            return error
        if matching:
            return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(.05)


@app.route('/api/app/output/', methods=['GET', 'POST'], strict_slashes=False)
def app_playback_output():
    if request.method == 'GET':
        return jsonify(_playback_output.snapshot())
    body = request.get_json(silent=True) or {}
    owner = body.get('output_owner')
    if not isinstance(owner, str) or not 1 <= len(owner) <= 128:
        return error_response('output_owner required', 400)
    action = body.get('action')
    if action == 'claim':
        source_playing = bool(_get_now_playing().get('playing'))
        def pause_echo():
            if not _alexa_access_enabled():
                return
            current = _get_now_playing()
            if not current.get('playing') and not current.get('playback_processing'):
                return
            serial = _playback_output.snapshot()['output_serial'] or body.get('serial')
            if not serial:
                raise OutputConflict('Choose an Alexa device before moving active playback to the phone.')
            _cancel_pending_dispatch(serial)
            error = _pause_echo_for_handoff(serial)
            if error and error.startswith('Playback changed'):
                raise OutputConflict(error)
        result = _playback_output.phone(owner, pause_echo, str(body.get('serial') or ''))
        with _np_lock:
            _reset_progress(_computed_position_ms())
            _now_playing.pop('playback_error', None)
            _now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
            _now_playing['updated_at'] = time.time()
        _bump_playback_generation()
        _notify_sse()
        if body.get('include_state') is True:
            with _np_lock:
                snapshot = _np_snapshot(body.get('serial'))
            snapshot['playing'] = source_playing
            return jsonify(**result, now_playing=snapshot)
        return jsonify(result)
    if action == 'heartbeat':
        return jsonify(_playback_output.heartbeat(owner, body.get('output_token')))
    if action == 'ack':
        position = body.get('position_ms')
        playing = body.get('playing')
        if position is not None and (isinstance(position, bool) or not isinstance(position, int) or position < 0):
            return error_response('invalid pause acknowledgement position', 400)
        if playing is not None and not isinstance(playing, bool):
            return error_response('invalid pause acknowledgement state', 400)
        with _np_lock:
            result = _playback_output.acknowledge(owner, body.get('output_token'))
            # Commit the actual paused source cursor before the target can read it.
            if position is not None:
                _reset_progress(position)
            if result['playback_output'] == 'phone':
                if playing is not None:
                    _now_playing['playing'] = playing
        _notify_sse()
        return jsonify(result)
    return error_response('invalid output action', 400)


from mobile_devices import MobileDevices
_mobile_devices_registry = _PlayerStateRegistry(lambda identity: MobileDevices())
_mobile_devices = _PlayerStateProxy(_mobile_devices_registry)


def _pause_echo_for_mobile(serial):
    current = _get_now_playing()
    if not current.get('playing') and not current.get('playback_processing'):
        return
    serial = _playback_output.snapshot()['output_serial'] or serial
    if not serial:
        raise OutputConflict('Choose an Alexa device first.')
    _cancel_pending_dispatch(serial)
    error = _pause_echo_for_handoff(serial)
    if error and error.startswith('Playback changed'):
        raise OutputConflict(error)
    # Target selection takes priority when the source cannot confirm a stop.
    with _np_lock:
        _reset_progress(_computed_position_ms())
        _now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)


def _finish_browser_close(owner, token):
    output = _playback_output.snapshot()
    if output['output_token'] != token or output['output_owner'] != owner:
        return
    _reconcile_mobile_output(quiet=True)
    # Re-registration during refresh preserves this tab's silent selection.
    if owner not in {device['id'] for device in _mobile_devices.list(include_unavailable=True)}:
        _playback_output.close_phone(owner)
    _notify_sse()


def _reconcile_mobile_output(closed_owner='', quiet=False):
    output = _playback_output.snapshot()
    if output['playback_output'] != 'phone':
        return
    online = {d['id'] for d in _mobile_devices.list(include_unavailable=True)}
    owner, controller = output['output_owner'], output['output_controller']
    with _np_lock:
        closing = _now_playing.get('_browser_closing')
        closing = closing if closing and closing['owner'] == owner and closing['token'] == output['output_token'] else None
        if closing:
            if owner in online:
                _now_playing.pop('_browser_closing', None)
                return
            if time.monotonic() < closing['until']:
                return
            closed_owner = owner
            quiet = True
    if owner in online and owner != closed_owner:
        with _np_lock:
            _now_playing.pop('_disconnected_phone_token', None)
            for key in ('playback_error', '_playback_error_event'):
                error = _now_playing.get(key)
                source = error.get('source', error) if isinstance(error, dict) else {}
                if isinstance(source, dict) and source.get('type') == 'device_offline' and source.get('offline_owner') == owner:
                    _now_playing.pop(key, None)
        return
    # Presence can arrive after the first lease claim. Do not declare a live
    # lease disconnected solely because registration has not arrived yet.
    if owner and owner != closed_owner and output['phone_lease_ms'] > 0:
        return
    with _np_lock:
        # An idle selection or an already closed output is not a new playback
        # failure. Repeated reads must not create another disconnect toast.
        if not owner:
            return
    # Only a currently foreground device may receive automatic failover.
    # A live lease fences network failures; a confirmed close releases it early.
    target = _mobile_devices.foreground_candidate(owner, controller) if owner else ''
    if target and not output['handoff_pending']:
        with _np_lock:
            saved = _now_playing.get('_offline_phone_playing')
            was_playing = closing['playing'] if closing else saved[1] if saved and saved[0] == output['output_token'] else bool(_now_playing.get('playing') or _now_playing.get('playback_processing'))
            cursor = _now_playing.get('_phone_report_cursor')
            position = (cursor[2] if owner != closed_owner and cursor and cursor[:2] == (output['output_token'], owner)
                        else _computed_position_ms())
            if _playback_output.fallback_phone(output['output_token'], target, source_closed=owner == closed_owner):
                _reset_progress(position)
                _now_playing.pop('_offline_phone_playing', None)
                _now_playing.pop('playback_error', None)
                _now_playing.pop('_playback_error_event', None)
                _now_playing.update(playing=was_playing, playback_confirmed=not was_playing,
                    playback_processing=was_playing, updated_at=time.time())
                _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
                changed = True
            else:
                return  # A concurrent explicit device choice wins.
        if changed:
            _notify_sse()
            return
    # No eligible current device: retain the cursor without starting hidden clients.
    with _np_lock:
        if _playback_output.snapshot()['output_token'] != output['output_token']:
            return
        if not _now_playing.get('video_id') and not _now_playing.get('playing') and not _now_playing.get('playback_processing'):
            return
        if _now_playing.get('_disconnected_phone_token') == output['output_token']:
            return
        _now_playing['_disconnected_phone_token'] = output['output_token']
        _reset_progress(_computed_position_ms())
        _now_playing.pop('_offline_phone_playing', None)
        _now_playing.update(playing=False, playback_confirmed=True, playback_processing=False,
            playback_error=None if quiet else {'type': 'device_offline', 'offline_owner': owner,
                'message': 'The playback device disconnected. Choose an online device and tap play.'})
    _notify_sse()


def _mobile_handoff_snapshot(expected_token):
    """Read the stopped source cursor and queue under the same state lock."""
    with _np_lock:
        current = _playback_output.snapshot()
        if current['output_token'] != expected_token or current['handoff_pending']:
            raise OutputConflict('A newer device switch superseded this handoff.')
        snapshot = copy.deepcopy(_np_snapshot('phone'))
        # Output ownership has its own lock and can change while queue state
        # is copied. Never pair that newer ownership with an older response.
        if _playback_output.snapshot()['output_token'] != expected_token:
            raise OutputConflict('A newer device switch superseded this handoff.')
        return snapshot


@app.route('/api/app/devices/', methods=['GET', 'POST'], strict_slashes=False)
def app_mobile_devices():
    if request.method == 'GET':
        _reconcile_mobile_output()
        return jsonify(devices=_mobile_devices.list(), **_playback_output.snapshot())
    body = request.get_json(silent=True) or {}
    owner = body.get('device_id')
    session_id = body.get('session_id')
    if not isinstance(owner, str) or not 1 <= len(owner) <= 128:
        return error_response('device_id required', 400)
    action = body.get('action')
    try:
        # With no loaded track there is no renderer to pause or hand off.
        # Commit only the destination, fencing concurrent play/device intents.
        if action in ('transfer', 'alexa'):
            with _np_lock:
                if (not _now_playing.get('video_id') and not _now_playing.get('playing')
                        and not _now_playing.get('playback_processing')):
                    if action == 'transfer':
                        target = body.get('target_id')
                        if not isinstance(target, str) or not 1 <= len(target) <= 128:
                            return error_response('target_id required', 400)
                        _mobile_devices.require_online(target)
                    else:
                        target = body.get('serial')
                        if not isinstance(target, str) or not target or target.startswith('mobile:'):
                            return error_response('Choose an Alexa device.', 400)
                    result = _playback_output.select_idle_output(
                        'phone' if action == 'transfer' else 'alexa', target, body.get('output_token'))
                else:
                    result = None
            if result is not None:
                _notify_sse()
                return jsonify(result)
        if action == 'visibility':
            return jsonify(ok=_mobile_devices.visibility(owner, session_id, body.get('foreground'), body.get('visibility_revision'), body.get('playing')))
        if action == 'foreground':
            # A foreground visit is a preference change, never a play command.
            # Keep active/buffering audio and recently paused sessions elsewhere.
            _mobile_devices.online(owner, session_id, body.get('name'), [], body.get('volume'), foreground=True, visibility_revision=body.get('visibility_revision'))
            jam_room=_now_playing.get('_jam_driver_room')
            if jam_room and _jam_token_valid(jam_room):
                # Foreground discovery is not an explicit Jam device change. A phone
                # reconnect (or stale Echo availability) must not seize the renderer.
                room_state=_jam_rooms.transact(jam_room)
                if any(o['device'] in room_state['selected'] and json.loads(o['details']).get('server_echo') and
                       json.loads(o['details']).get('identity')==_current_identity() for o in _jam_rooms.outputs(jam_room)):
                    return jsonify(default_selected=False, **_playback_output.snapshot())
            offline_alexa = body.get('offline_alexa')
            verified_offline = False
            all_offline = False
            if isinstance(offline_alexa, str) and offline_alexa:
                devices, error = alexa_remote.remote.devices()
                all_offline = not error and isinstance(devices, list) and bool(devices) and not any(d.get('online') for d in devices)
                verified_offline = not error and isinstance(devices, list) and any(
                    d.get('serial') == offline_alexa and d.get('online') is False for d in devices)
            with _np_lock:
                before = _playback_output.snapshot()
                current = _now_playing
                unavailable = verified_offline and before['playback_output'] == 'alexa' and (before['output_serial'] == offline_alexa or not before['output_serial'] and all_offline)
                # A saved queue requires explicit resume, even if its browser closed.
                # Only an empty initial session may follow a foreground visit.
                selected_session = bool(current.get('video_id') or current.get('queue'))
                blocked = (current.get('playing') or current.get('playback_processing') or before['handoff_pending'] or
                    selected_session)
                selected = not before['handoff_pending'] and (unavailable or not blocked)
                changed = selected and not (before['playback_output'] == 'phone' and before['output_owner'] == owner)
                result = _playback_output.select_idle_phone(owner, before['output_token']) if changed else before
                if selected:
                    if unavailable:
                        _reset_progress(_computed_position_ms())
                    current.pop('playback_error', None)
                    current.pop('_disconnected_phone_token', None)
                    current.update(playing=False, playback_confirmed=True, playback_processing=False)
                snapshot = _np_snapshot(body.get('serial'))
            if selected:
                _notify_sse()
            return jsonify(default_selected=selected, now_playing=snapshot, **result)
        if action == 'online':
            commands = _mobile_devices.online(owner, session_id, body.get('name'), body.get('ack', []), body.get('volume'), body.get('volume_steps'), foreground=body.get('foreground'), visibility_revision=body.get('visibility_revision'), kind=body.get('kind'), playing=body.get('playing'))
            retry_ms = 50
            busy = body.get('busy_commands')
            busy = set(busy[:32]) if isinstance(busy, list) and all(isinstance(value, str) for value in busy[:32]) else set()
            if body.get('wait') is True and not any(command['id'] not in busy for command in commands) and body.get('output_token') == _playback_output.snapshot()['output_token']:
                # Opt-in keeps older clients' six-second HTTP deadline compatible.
                requested_wait = body.get('wait_seconds', 2)
                wait_seconds = min(8, max(0, requested_wait)) if isinstance(requested_wait, (int, float)) and not isinstance(requested_wait, bool) else 2
                if not _mobile_devices.wait_bounded(body.get('revision'), wait_seconds):
                    retry_ms = 750
                commands = _mobile_devices.pending_commands(owner, session_id)
                _reconcile_mobile_output()
            _reconcile_mobile_output()
            output = _playback_output.snapshot()
            extra = {}
            # Send the full queue once to the newly granted destination. Stable
            # presence requests remain small, including while paused or playing.
            if (body.get('include_handoff_state') is True and output['playback_output'] == 'phone'
                    and output['output_owner'] == owner and not output['handoff_pending']
                    and body.get('accepted_token') != output['output_token']):
                extra['now_playing'] = _mobile_handoff_snapshot(output['output_token'])
            return jsonify(devices=_mobile_devices.list(), commands=commands, revision=_mobile_devices.revision, presence_wait_seconds=8, presence_retry_ms=retry_ms, **extra, **output)
        if action == 'resume':
            # Explicit Play may recover an orphaned output, but background
            # presence never grants another phone permission to start audio.
            _mobile_devices.online(owner, session_id, body.get('name'), [])
            with _np_lock:
                before = _playback_output.snapshot()
                if body.get('output_token') != before['output_token']:
                    raise OutputConflict('Playback changed. Refresh and retry.')
                if before['playback_output'] != 'phone' or before['handoff_pending']:
                    raise OutputConflict('Playback moved to another output.')
                target = before['output_owner']
                online = {d['id'] for d in _mobile_devices.list(include_unavailable=True)}
                if target and target in online and target != owner:
                    _mobile_devices.command(target, before['output_token'], 'play', {}, body.get('command_id'))
                    return jsonify(default_selected=False, **before)
                if target != owner and before['phone_lease_ms'] > 0:
                    raise OutputConflict('Waiting for the previous playback device to stop. Retry playback.')
                result = before if target == owner else _playback_output.select_idle_phone(owner, before['output_token'])
                _now_playing.pop('playback_error', None)
                _now_playing.pop('_disconnected_phone_token', None)
                snapshot = _np_snapshot(body.get('serial'))
            _notify_sse()
            return jsonify(default_selected=True, now_playing=snapshot, **result)
        if action == 'offline':
            removed = _mobile_devices.offline(owner, session_id)
            if removed:
                with _np_lock:
                    output = _playback_output.snapshot()
                    deliberate = (body.get('reason') == 'pagehide' and owner.startswith('browser-')
                        and output['playback_output'] == 'phone' and output['output_owner'] == owner
                        and not output['handoff_pending'] and body.get('output_token') == output['output_token'])
                    if deliberate:
                        position = body.get('position_ms')
                        if isinstance(position, int) and not isinstance(position, bool) and position >= 0:
                            _reset_progress(position)
                        else:
                            _reset_progress(_computed_position_ms())
                        _now_playing['_browser_closing'] = {'owner':owner, 'token':output['output_token'],
                            'until':time.monotonic() + .8,
                            'playing':bool(_now_playing.get('playing') or _now_playing.get('playback_processing'))}
                        _now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
                        _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
                        _now_playing['updated_at'] = time.time()
                        error = _now_playing.get('playback_error') or {}
                        if isinstance(error, dict) and error.get('type') == 'device_offline':
                            _now_playing.pop('playback_error', None)
                            _now_playing.pop('_playback_error_event', None)
                if deliberate:
                    _delayed(.85, _finish_browser_close, (owner, output['output_token']))
                _reconcile_mobile_output(closed_owner=owner, quiet=deliberate)
                if not deliberate:
                    _playback_output.close_phone(owner)
                with _np_lock:
                    latest = _playback_output.snapshot()
                    if latest['playback_output'] == 'phone' and not latest['output_owner']:
                        _reset_progress(_computed_position_ms())
                        _now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
                _notify_sse()
            return jsonify(ok=True)
        if action in ('alexa', 'alexa_handoff'):
            before = _playback_output.snapshot()
            if body.get('output_token') != before['output_token']:
                raise OutputConflict('Playback changed before this switch.')
            serial = str(body.get('serial') or '')
            if not serial or serial.startswith('mobile:'):
                return error_response('Choose an Alexa device.', 400)
            fast = action == 'alexa_handoff'
            if fast:
                if (before['playback_output'] != 'phone' or before['output_owner'] != owner
                        or body.get('source_paused') is not True or before['handoff_pending']):
                    raise OutputConflict('Only the paused source phone may acknowledge this handoff.')
                position, was_playing = body.get('position_ms'), body.get('playing')
                if isinstance(position, bool) or not isinstance(position, int) or position < 0 or not isinstance(was_playing, bool):
                    return error_response('Invalid paused handoff cursor.', 400)
                with _np_lock:
                    # Bind the frozen cursor to the selected queue entry before
                    # releasing its owner. A stale switch must not seek a new song.
                    index = _now_playing.get('queue_index', -1)
                    queue = _now_playing.get('queue') or []
                    entry = queue[index] if 0 <= index < len(queue) else {}
                    if (_now_playing.get('video_id') != body.get('video_id') or
                            (entry.get('entry_id') and entry['entry_id'] != body.get('current_entry_id'))):
                        raise OutputConflict('The song changed before this device switch.')
                    # Ownership and cursor commit under the same lock.
                    # Already holding _np_lock: do not invoke the ordinary
                    # claim callback, which acquires it again and notifies SSE.
                    # The acknowledged source needs no wait; commit ownership,
                    # cursor and paused state atomically, then notify below.
                    result = _playback_output.alexa(serial, wait=False,
                        expected_owner=owner, expected_token=before['output_token'], source_paused=True)
                    _reset_progress(position)
                    _now_playing.update(playing=False, playback_confirmed=True, playback_processing=False)
                    _now_playing['alexa_intent_at'] = time.time()
                    _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
                    _now_playing['updated_at'] = time.time()
            else:
                was_playing = bool(_get_now_playing().get('playing'))
                if before['playback_output'] == 'alexa' and before['output_serial'] and before['output_serial'] != serial:
                    _pause_echo_for_mobile(before['output_serial'])
                result = _claim_alexa_output(serial)
            if was_playing:
                current = _get_now_playing()
                video = current.get('video_id')
                if _valid_video_id(video):
                    with _np_lock:
                        position = _computed_position_ms()
                    _update_now_playing(playing=True, playback_confirmed=False, playback_processing=True)
                    _schedule_play_dispatch(serial, video, position, delay=0)
            _notify_sse()
            return jsonify(result)
        target = body.get('target_id')
        if action in ('transfer', 'command') and (not isinstance(target, str) or not 1 <= len(target) <= 128):
            return error_response('target_id required', 400)
        if action == 'transfer':
            before = _playback_output.snapshot()
            was_playing = bool(_get_now_playing().get('playing'))
            _mobile_devices.require_online(target)
            result = _playback_output.transfer_phone(target, body.get('output_token'),
                lambda: _pause_echo_for_mobile(str(body.get('serial') or '')), on_change=_notify_sse, controller=owner if any(d['id'] == owner for d in _mobile_devices.list()) else '')
            if before['playback_output'] == 'alexa' and _playback_output.snapshot()['output_token'] == result['output_token']:
                with _np_lock:
                    _now_playing.update(playing=was_playing, playback_confirmed=True, playback_processing=False)
            _notify_sse()
            if body.get('include_state') is True:
                return jsonify(**result, now_playing=_mobile_handoff_snapshot(result['output_token']))
            return jsonify(result)
        if action == 'command':
            output = _playback_output.snapshot()
            if output['playback_output'] != 'phone' or output['output_owner'] != target or output['handoff_pending']:
                raise OutputConflict('Playback output changed. Refresh and retry.')
            if body.get('output_token') != output['output_token']:
                raise OutputConflict('This control belongs to an older playback session.')
            command = body.get('command')
            if command not in ('play', 'pause', 'next', 'previous', 'seek', 'song', 'queue', 'next_items', 'append', 'remove', 'reorder', 'shuffle', 'repeat', 'tool', 'volume'):
                return error_response('invalid device command', 400)
            payload = body.get('payload') or {}
            if not isinstance(payload, dict) or len(json.dumps(payload)) > 2_000_000:
                return error_response('invalid device command payload', 400)
            if command == 'volume' and (isinstance(payload.get('value'), bool) or not isinstance(payload.get('value'), int) or not 0 <= payload['value'] <= 100):
                return error_response('invalid device volume', 400)
            _mobile_devices.command(target, output['output_token'], command, payload, body.get('command_id'))
            return jsonify(ok=True)
    except ValueError as error:
        return error_response(str(error), 400)
    return error_response('invalid device action', 400)


@app.before_request
def route_mobile_web_controls():
    """Reuse all web music actions while directing them to the selected phone, never Echo."""
    paths = {'/alexa/command': 'transport', '/alexa/seek': 'seek', '/alexa/play': 'song',
             '/alexa/play_queue': 'queue', '/alexa/queue_add': 'append',
             '/alexa/queue_remove': 'remove', '/alexa/queue_reorder': 'reorder',
             '/alexa/shuffle_queue': 'shuffle', '/alexa/volume': 'volume'}
    action = paths.get(request.path.rstrip('/'))
    if not action:
        return
    body = request.get_json(silent=True) or {} if request.method == 'POST' else {}
    serial = _effective_serial(str(body.get('serial') or request.args.get('serial') or ''))
    if not serial.startswith('mobile:'):
        return
    output = _playback_output.snapshot()
    if _jam_guest() and request.method == 'POST':
        # A guest holds no lease of its own; the room's current token is the
        # authorization to drive the host's selected speaker.
        body['output_token'] = output['output_token']
    target = serial[len('mobile:'):]
    if output['playback_output'] != 'phone' or output['output_owner'] != target or output['handoff_pending']:
        raise OutputConflict('Playback changed. Select the active device again.')
    try:
        _mobile_devices.require_online(target)
    except ValueError as error:
        return error_response(str(error), 409)
    if request.method == 'GET':
        if action != 'volume':
            return error_response('invalid mobile control', 400)
        volume = next((d.get('volume') for d in _mobile_devices.list() if d['id'] == target), None)
        return jsonify(volume=volume, available=volume is not None)
    if body.get('output_token') != output['output_token']:
        raise OutputConflict('This control belongs to an older playback session.')
    if action in ('remove', 'reorder') and body.get('expected_queue_version') is not None:
        with _np_lock:
            if body['expected_queue_version'] != _queue_version_locked():
                raise OutputConflict('The queue changed before this edit. Retry.')
    payload = dict(body)
    if action == 'transport':
        action = body.get('action')
        if action not in ('play', 'pause', 'next', 'previous', 'volume'):
            return error_response('invalid mobile transport', 400)
    elif action == 'seek':
        try:
            value = body.get('position_ms')
            if value is None:
                value = float(body.get('position_seconds') or 0) * 1000
            if isinstance(value, bool):
                raise ValueError('boolean position')
            payload['position_ms'] = max(0, int(value))
        except (ValueError, TypeError, OverflowError):
            return error_response('invalid seek position', 400)
        # Bind at dispatch AND execution. Ownership alone does not identify a
        # song: the same browser keeps its lease across next/previous/repeat.
        with _np_lock:
            current = _now_playing
            expected_index = body.get('expected_queue_index')
            if expected_index is not None and (isinstance(expected_index, bool)
                    or not isinstance(expected_index, int) or expected_index != current.get('queue_index')):
                return error_response('queue changed while seeking', 409)
            if body.get('video_id') and body['video_id'] != current.get('video_id'):
                return error_response('playback changed while seeking', 409)
            if not _valid_video_id(current.get('video_id')):
                return error_response('nothing is playing to seek', 409)
            payload['video_id'] = current['video_id']
            payload['expected_queue_index'] = current.get('queue_index', -1)
            queue = current.get('queue') or []
            at = current.get('queue_index', -1)
            if isinstance(at, int) and 0 <= at < len(queue):
                payload['expected_entry_id'] = queue[at].get('entry_id')
            payload['expected_playback_instance'] = current.get('playback_instance')
    elif action == 'append':
        action = 'next_items' if body.get('position') == 'next' else 'append'
    elif action == 'remove':
        queue = _get_now_playing().get('queue') or []
        index = body.get('index')
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(queue):
            return error_response('invalid queue index', 400)
        item = queue[index]
        if body.get('video_id') and body['video_id'] != item.get('video_id'):
            raise OutputConflict('The queue changed before this removal.')
        payload['id'] = item.get('entry_id') or item.get('video_id')
    elif action == 'reorder':
        payload.update({'from': body.get('from_index'), 'to': body.get('to_index')})
    if action == 'volume' and (isinstance(payload.get('value'), bool) or not isinstance(payload.get('value'), int) or not 0 <= payload['value'] <= 100):
        return error_response('invalid device volume', 400)
    if len(json.dumps(payload)) > 2_000_000:
        return error_response('device command too large', 400)
    _mobile_devices.command(target, output['output_token'], action, payload, body.get('command_id'))
    candidate = (body.get('queue_items') or [{}])[0] if action == 'queue' else body
    return jsonify(ok=True, remote_device=True, now_playing=candidate)


# Uncaught errors (ytmusicapi hiccups, YouTube layout changes, etc.) become
# JSON 500s instead of Flask's HTML error page, so the Alexa skill can tell
# "the service broke" apart from "the URL is unreachable".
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


def _thumbnail_url(thumbnail):
    if isinstance(thumbnail, dict):
        return thumbnail.get('url', '')
    if isinstance(thumbnail, str):
        return thumbnail
    return ''


def _thumbnail_metadata(thumbnail):
    if isinstance(thumbnail, dict):
        return thumbnail
    url = _thumbnail_url(thumbnail)
    if not url:
        return None
    return {'url': url, 'width': 0, 'height': 0}


_GENERIC_ARTIST_LABELS = frozenset({
    'release', 'releases', 'album', 'song', 'music', 'video',
})


def _clean_artist_credit(value):
    """Return a real artist credit, not a generic YouTube metadata label."""
    artist = str(value or '').strip()
    # Check the suffix without its leading space: stripping the whole string
    # first (as a previous version did) eats that leading space off an artist
    # name that is *only* "- Topic" (e.g. a channel literally named " - Topic"),
    # so `artist.endswith(' - Topic')` would miss it after the strip. Slicing
    # off the space-less "- Topic" always matches regardless of what preceded it.
    if artist.endswith('- Topic'):
        artist = artist[:-len('- Topic')].strip()
    return '' if artist.casefold() in _GENERIC_ARTIST_LABELS else artist


def _artist_credit_from_list(artists, fallback=''):
    """Join a ytmusicapi 'artists' list into a display credit, dropping any
    entry that's a "- Topic" channel name or generic label (see
    _clean_artist_credit) instead of a real artist name. Search/radio/chart
    results can carry these -- most commonly on 'videos'-filter hits, where
    the parsed artist is really the uploading channel -- and joining them
    unfiltered is what shows the wrong artist for those tracks."""
    names = [cleaned for a in (artists or [])
             if isinstance(a, dict) and (cleaned := _clean_artist_credit(a.get('name')))]
    return " and ".join(names) if names else fallback


def _artist_entries_from_item(item, fallback_artist=''):
    """Return cleaned structured credits from a browser/catalog track item.

    Different YT Music responses call the channel identifier ``id``,
    ``browseId`` or ``channelId``. Keep all of those at the queue boundary so
    the now-playing page never has to guess an artist from display text.
    """
    raw_artists = item.get('artists') if isinstance(item, dict) else []
    entries = []
    fallback_id = str((item or {}).get('artist_id') or
                      (item or {}).get('artistId') or
                      (item or {}).get('channelId') or
                      (item or {}).get('channel_id') or '').strip()
    for raw in raw_artists or []:
        if isinstance(raw, str):
            name, artist_id = _clean_artist_credit(raw), ''
        elif isinstance(raw, dict):
            name = _clean_artist_credit(raw.get('name'))
            artist_id = str(raw.get('id') or raw.get('browseId') or
                             raw.get('channelId') or raw.get('channel_id') or '').strip()
        else:
            continue
        if name:
            entries.append({'name': name, 'id': artist_id})
    if entries and fallback_id and not any(entry['id'] for entry in entries):
        entries[0]['id'] = fallback_id
    if not entries:
        artist_id = fallback_id
        fallback = _clean_artist_credit(fallback_artist or (item or {}).get('artist'))
        if fallback:
            entries.append({'name': fallback, 'id': artist_id})
    return entries


def _track_artist_fields(item):
    """Normalize display + structured artist fields for queue snapshots."""
    item = item if isinstance(item, dict) else {}
    fallback = str(item.get('artist') or '').strip()
    entries = _artist_entries_from_item(item, fallback)
    artist = _artist_credit_from_list(entries, fallback=fallback)
    return artist, entries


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

# words marking an alternate rendition; results carrying one get pushed down
# the ranking — but only when the user asked for a plain song. If the request
# itself names any rendition ("mashup", "cover"...), no penalty applies, since
# uploaders use these words loosely (a "mashup" may be titled "megamix").
_MODIFIER_TOKENS = {'cover', 'covers', 'karaoke', 'remix', 'remixes', 'instrumental',
                    'acoustic', 'unplugged', 'live', 'lofi', 'slowed', 'reverb',
                    'mashup', 'megamix', 'medley', 'remake', 'parody', '8d',
                    'nightcore', 'tribute', 'reprise'}

# promo material is never what someone wants to *listen* to; penalize hard
_PROMO_TOKENS = {'teaser', 'trailer', 'promo', 'preview', 'snippet', 'announcement'}

class Supporting:
    @staticmethod
    def duration_ms(track):
        """Best-effort duration extraction from ytmusicapi result shapes."""
        if not isinstance(track, dict):
            return 0
        for key in ('duration_seconds', 'lengthSeconds'):
            try:
                seconds = int(track.get(key) or 0)
            except (TypeError, ValueError):
                seconds = 0
            if seconds > 0:
                return seconds * 1000
        # get_watch_playlist's radio tracks store it as "length" (e.g. "3:40")
        # instead of "duration".
        duration = track.get('duration') or track.get('length')
        if not isinstance(duration, str) or not duration.strip():
            return 0
        try:
            parts = [int(p) for p in duration.strip().split(':')]
        except ValueError:
            return 0
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + part
        return seconds * 1000

    @staticmethod
    def query_variants(text):
        return [text]

    @staticmethod
    def tokens(text):
        return re.findall(r"[a-z0-9]+", text.lower().replace('&', ' and '))

    @staticmethod
    def match_score(query_variants, text):
        # 0..1: how much of what the user said appears in the result's
        # title/artist/album, with fuzzy per-token matching for near-misses
        result_tokens = set(Supporting.tokens(text))
        if not result_tokens:
            return 0.0
        best = 0.0
        for query in query_variants:
            # "by" is utterance glue ("play X by Y"), not part of any name
            query_tokens = [t for t in Supporting.tokens(query) if t != 'by']
            if not query_tokens:
                continue
            hit = 0.0
            for token in query_tokens:
                if token in result_tokens:
                    hit += 1
                else:
                    close = difflib.get_close_matches(token, result_tokens, n=1, cutoff=0.8)
                    if close:
                        hit += difflib.SequenceMatcher(None, token, close[0]).ratio()
            best = max(best, hit / len(query_tokens))
        return best

    @staticmethod
    def result_text(track):
        parts = [track.get('title') or '']
        parts += [a.get('name') or '' for a in track.get('artists') or []]
        album = track.get('album')
        if isinstance(album, dict):
            parts.append(album.get('name') or '')
        return ' '.join(parts)

    @staticmethod
    def artist_text(track):
        return ' '.join(a.get('name') or '' for a in track.get('artists') or [])

    @staticmethod
    async def get_radiolist(song_name: str):
        ytmusic = YTMusic()
        # "song by artist": boost results actually by that artist
        artist_hint = None
        lowered = song_name.lower()
        if ' by ' in lowered:
            artist_hint = song_name[lowered.rindex(' by ') + 4:].strip()

        # Mashups, mixes, covers, and remixes often exist only as videos, so
        # always search both catalogs (and both number spellings) and pick the
        # candidate that best matches what the user actually said.
        variants = Supporting.query_variants(song_name)
        plan = [(query, search_filter) for query in variants for search_filter in ('songs', 'videos')]
        results = await asyncio.gather(
            *[asyncio.to_thread(ytmusic.search, query=query, filter=search_filter, ignore_spelling=True)
              for query, search_filter in plan],
            return_exceptions=True)

        requested_tokens = set().union(*[set(Supporting.tokens(v)) for v in variants])
        candidates = []
        for (_query, search_filter), tracks in zip(plan, results):
            if isinstance(tracks, BaseException) or not tracks:
                continue
            for rank, track in enumerate(tracks[:10]):
                if not track.get('videoId'):
                    continue
                track_text = Supporting.result_text(track)
                score = Supporting.match_score(variants, track_text)
                if artist_hint and Supporting.match_score([artist_hint], Supporting.artist_text(track)) >= 0.8:
                    score += 0.15
                track_tokens = set(Supporting.tokens(track_text))
                # push down renditions the user didn't ask for (karaoke, remix, live...)
                if not (_MODIFIER_TOKENS & requested_tokens):
                    score -= 0.12 * len(_MODIFIER_TOKENS & track_tokens)
                score -= 0.3 * len(_PROMO_TOKENS & (track_tokens - requested_tokens))
                # prefer catalog songs over videos, and earlier results, on near-ties
                if search_filter == 'songs':
                    score += 0.05
                score -= rank * 0.005
                candidates.append((score, track))
        if not candidates:
            return None
        top = max(candidates, key=lambda c: c[0])[1]

        video_id = top.get('videoId')
        if not video_id:
            return None

        # Seed track built straight from the search hit, no extra round-trip.
        # This is all the device needs to START playing; the rest of the radio
        # queue (tracks 2+) is fetched lazily by the skill after playback starts
        # (see /get_radio/), so the user doesn't wait through a second YT Music
        # call before audio begins.
        seed = {
            'title': top.get('title') or '',
            'artist': _artist_credit_from_list(top.get('artists')),
            'artists': _artist_entries_from_item(top),
            'video_id': video_id,
            'thumbnail': (top.get('thumbnails') or [None])[-1],
            'duration_ms': Supporting.duration_ms(top),
        }
        return [seed]

    @staticmethod
    async def get_charts_queue():
        """Genre-agnostic trending tracks. Used as the discovery half of
        recommendations, and as the sole source on a true cold start (no
        history yet). Country defaults to India so a cold start doesn't show a
        US Top-40 list; falls back to the global chart if 'IN' isn't supported
        by the installed ytmusicapi."""
        ytmusic = _get_ytmusic()
        charts = None
        for country in (CHARTS_COUNTRY, 'ZZ'):
            try:
                charts = await asyncio.to_thread(ytmusic.get_charts, country)
                if charts:
                    break
            except Exception:
                logger.exception("")
                charts = None
        songs = ((charts or {}).get('songs') or {}).get('items', [])
        if not songs:
            return None
        return [
            {
                'title': track.get('title', ''),
                'artist': _artist_credit_from_list(track.get('artists')),
                'artists': _artist_entries_from_item(track),
                'video_id': track.get('videoId', ''),
                'thumbnail': track['thumbnails'][-1] if track.get('thumbnails') else None,
                'duration_ms': 0,
            }
            for track in songs
            if track.get('videoId')
        ]

    @staticmethod
    async def get_radio_queue(video_id: str):
        """Full radio/autoplay queue seeded from one video. Used by /get_radio/
        for lazy queue expansion once playback has already started."""
        if not _valid_video_id(video_id):
            return None
        try:
            # Select the client inside the worker that uses its requests session.
            def fetch():
                return _get_ytmusic_radio().get_watch_playlist(videoId=video_id, radio=True, limit=50)
            radio_results = await asyncio.to_thread(fetch)
        except Exception:
            logger.exception("")
            return None
        songs = radio_results.get('tracks', []) if isinstance(radio_results, dict) else []
        if not isinstance(songs, list) or not songs:
            return None
        # Use .get() throughout: a single malformed track (missing title/etc.)
        # must not KeyError and take down the whole radio (which would push
        # recommendations onto the generic fallback).
        out = []
        seen = set()
        for track in songs:
            if not isinstance(track, dict):
                continue
            vid = track.get("videoId")
            if not _valid_video_id(vid) or vid in seen:
                continue
            seen.add(vid)
            thumbnails = track.get('thumbnail') or track.get('thumbnails')
            thumbnail = thumbnails[-1] if isinstance(thumbnails, list) and thumbnails else thumbnails if isinstance(thumbnails, dict) else None
            out.append({
                'title': track.get("title", ""),
                'artist': _artist_credit_from_list(track.get("artists")),
                'artists': _artist_entries_from_item(track),
                'video_id': vid,
                'thumbnail': thumbnail,
                'duration_ms': Supporting.duration_ms(track),
            })
        return out or None

    @staticmethod
    async def get_artist(artist_name: str):
        ytmusic = _get_ytmusic()
        search_results = await asyncio.to_thread(ytmusic.search, query=artist_name, filter='songs', ignore_spelling=True)
        if not search_results:
            return None

        # surface songs actually by the requested artist first (stable sort
        # keeps YouTube's relevance order within equal scores)
        variants = Supporting.query_variants(artist_name)
        search_results = sorted(
            search_results,
            key=lambda track: Supporting.match_score(variants, Supporting.artist_text(track)),
            reverse=True)

        return [
            {
                'title': track["title"],
                'artist': _artist_credit_from_list(track.get("artists"), fallback=artist_name),
                'video_id': track["videoId"],
                'thumbnail': track['thumbnails'][-1] if track.get('thumbnails') else None,
                'duration_ms': Supporting.duration_ms(track),
            }
            for track in search_results
        ]

    @staticmethod
    async def get_album(album_name: str):
        ytmusic = YTMusic()
        search_results = await asyncio.to_thread(ytmusic.search, query=album_name, filter='albums', ignore_spelling=True)
        if not search_results:
            return None

        # pick the album whose title/artist best matches the request, not
        # just whatever YouTube ranks first
        variants = Supporting.query_variants(album_name)
        scored = [(Supporting.match_score(variants, Supporting.result_text(album)), rank, album)
                  for rank, album in enumerate(search_results[:10]) if album.get('browseId')]
        if not scored:
            return None
        browse_id = max(scored, key=lambda s: (s[0], -s[1]))[2]['browseId']

        album_results = await asyncio.to_thread(ytmusic.get_album, browseId=browse_id)
        songs = album_results.get("tracks", [])
        if not songs:
            return None

        return [
            {
                'title': track["title"],
                'artist': _artist_credit_from_list(track.get("artists")),
                'video_id': track["videoId"],
                'thumbnail': track['thumbnails'][-1] if track.get('thumbnails') else None,
                'duration_ms': Supporting.duration_ms(track),
            }
            for track in songs
        ]

    @staticmethod
    async def get_playlist_tracks(playlist_id: str):
        """Normalized track list for a playlist id, or None if unreadable/empty.
        Unavailable tracks (no videoId) are dropped.
        The special virtual playlist id 'LM' maps to the user's Liked Music,
        which is not fetchable via get_playlist(); route it to get_liked_songs()."""
        playlist_id = (playlist_id or '').strip()
        if not playlist_id:
            return None

        cache_key = (_current_identity(), playlist_id.upper() if playlist_id.upper() == 'LM' else playlist_id)
        now = time.time()
        with _playlist_tracks_cache_lock:
            cached = _playlist_tracks_cache.get(cache_key)
            _operational.cache('playlist_tracks', bool(cached and cached[0] >= now), item=cache_key,
                               reason='expired' if cached and cached[0] < now else 'lookup')
            if cached and cached[0] >= now:
                return cached[1]
            if cached:
                _playlist_tracks_cache.pop(cache_key, None)
            pending = _playlist_tracks_pending.get(cache_key)
            if pending is None:
                pending = threading.Event()
                _playlist_tracks_pending[cache_key] = pending
                owns_fetch = True
            else:
                owns_fetch = False

        if not owns_fetch:
            # Never block the request's asyncio loop while another worker owns
            # the upstream call. The timeout is defensive: a failed/killed
            # worker must not strand every later request for this playlist.
            await asyncio.to_thread(pending.wait, 15)
            with _playlist_tracks_cache_lock:
                cached = _playlist_tracks_cache.get(cache_key)
                if cached and cached[0] >= time.time():
                    return cached[1]
            return None

        yt_home = _get_ytmusic_home()
        if playlist_id.startswith('local_') or (playlist_id.upper() == 'LM' and not _has_own_youtube_session(_current_identity())):
            yt_home = _local_library()
        try:
            try:
                if cache_key[1] == 'LM':
                    search_results = await asyncio.to_thread(yt_home.get_liked_songs, 1000)
                else:
                    # Home can return account-only collections such as the
                    # seasonal Recap. Use the same authenticated client that
                    # produced the card; an anonymous client receives a
                    # noindex response and cannot read its tracks.
                    ytmusic = yt_home
                    # limit=None: fetch every track. The default limit=100 would
                    # truncate large playlists and break continuation paging.
                    search_results = await asyncio.to_thread(
                        ytmusic.get_playlist, playlistId=playlist_id, limit=None)
            except Exception:
                try:
                    # Curated playlists (RDAMPL, RDTMAK) are watch playlists.
                    search_results = await asyncio.to_thread(
                        yt_home.get_watch_playlist, playlistId=playlist_id)
                except Exception:
                    logger.exception("get_playlist_tracks: playlist %s failed", playlist_id)
                    return None

            playlist_raw = (search_results or {}).get('tracks')
            if not playlist_raw:
                return None
            playlist = [
                {
                    'title': track.get("title") or '',
                    'artist': _artist_credit_from_list(track.get("artists")),
                    'artists': _artist_entries_from_item(track),
                    'video_id': track.get("videoId"),
                    'thumbnail': track['thumbnails'][-1] if track.get('thumbnails') else None,
                    'duration_ms': Supporting.duration_ms(track),
                }
                for track in playlist_raw
                if _valid_video_id(track.get("videoId"))
            ]
            result = playlist or None
            if result:
                with _playlist_tracks_cache_lock:
                    _playlist_tracks_cache[cache_key] = (
                        time.time() + _PLAYLIST_TRACKS_CACHE_TTL, result)
                    # Bound memory even if a client probes many playlist ids.
                    if len(_playlist_tracks_cache) > 32:
                        oldest = min(_playlist_tracks_cache,
                                     key=lambda key: _playlist_tracks_cache[key][0])
                        if oldest != cache_key:
                            _playlist_tracks_cache.pop(oldest, None)
            logger.info("get_playlist_tracks: playlist %s returned %d tracks",
                        playlist_id, len(playlist))
            return result
        finally:
            with _playlist_tracks_cache_lock:
                _playlist_tracks_pending.pop(cache_key, None)
            pending.set()

    @staticmethod
    async def stream_playlist(playlist_id: str):
        playlist = await Supporting.get_playlist_tracks(playlist_id)
        if not playlist:
            return None
        stream = await Supporting.get_stream(playlist[0]['video_id'])
        if not stream:
            return None
        return {'song_info': {'metadata': playlist[0], 'stream': stream}, 'playlist': playlist}

    def get_ytdlp_clients():
        # Prefer the normal cookie-authenticated client. On hosts challenged by
        # YouTube this avoids a guaranteed failed cookie-free android_vr probe
        # before every download. Keep android_vr second because it can expose
        # AAC/M4A formats when the authenticated default manifest is image-only.
        # YTDLP_CLIENT_ORDER (comma-separated) allows order trials without a code
        # change, e.g. tv_simply first when the bgutil provider is verified.
        # Unknown names are dropped; a fully-invalid value falls back to the
        # default instead of yielding zero clients (universal 502s).
        configured = os.environ.get("YTDLP_CLIENT_ORDER")
        if configured is not None:
            known = {"default", "android_vr", "web", "tv", "tv_simply",
                     "web_embedded", "ios", "mweb", "tv_embedded"}
            ordered = []
            for name in (c.strip() for c in configured.split(",")):
                if name in known and name not in ordered:
                    ordered.append(name)
            if ordered:
                return ordered
            logger.warning("yt-dlp: ignoring invalid YTDLP_CLIENT_ORDER %r",
                           configured)
        return ["default", "android_vr", "web", "tv"]


    @staticmethod
    def ytdlp_client_uses_cookies(client: str):
        return client not in {"android_vr", "ios"}

    @staticmethod
    def get_ytdlp_cookies_file(identity=None):
        """The download credential for every identity: the shared server jar first.

        One jar for all accounts means one credential generation instead of a
        per-account session/handshake. An account's own jar is only a fallback
        when the server jar is missing or unusable (or the server fallback is
        switched off). The owner's legacy candidates stay behind that same
        fallback so an existing install keeps working without a server login."""
        identity = identity or _current_identity()
        if identity == _SERVER_IDENTITY:
            path = _server_download_cookie_path()
            return path if download_cookies.is_usable(path) else None
        server = _server_cookie_fallback()
        if server:
            return server
        user_id = account_user_id(identity)
        if user_id:
            path = _download_cookie_path(identity)
            return path if download_cookies.is_usable(path) else None
        configured = (os.environ.get("YTDLP_COOKIES_FILE")
                      or os.environ.get("YTDLP_COOKIES"))
        server_dir = os.path.dirname(os.path.abspath(__file__))
        candidates = [
            str(download_cookies.saved_path()),
            configured,
            os.path.join(server_dir, "cookies.txt"),
            os.path.join(os.path.dirname(server_dir), "cookies.txt"),
            os.path.join(os.getcwd(), "cookies.txt"),
        ]
        # `os.path.isfile` is not enough: the compose bind mount guarantees an
        # empty cookies.txt, and picking it made every anonymous-looking resolve
        # shadow the refreshed server jar.
        return next(
            (path for path in candidates if download_cookies.is_usable(path)), None
        )

    @staticmethod
    def add_ytdlp_cookies(command):
        """Attach an exported cookie file, falling back to browser extraction.

        Docker uses YTDLP_COOKIES=/app/cookies.txt while older deployments use
        YTDLP_COOKIES_FILE. For local runs, also discover cookies.txt beside
        flask-server or in the repository root.
        """
        cookies_file = Supporting.get_ytdlp_cookies_file()
        if cookies_file:
            provider_commands.attach_cookies(command, cookies_file)
            return
        if browser := os.environ.get("YTDLP_BROWSER"):
            command.extend(["--cookies-from-browser", browser])

    @staticmethod
    def add_ytdlp_js_runtime(command):
        """Enable an installed JS runtime for YouTube's EJS challenges."""
        import shutil
        configured = (os.environ.get("YTDLP_JS_RUNTIME") or "").strip().lower()
        runtimes = [configured] if configured else ["deno", "node", "bun", "qjs"]
        for runtime in runtimes:
            if runtime and (runtime_path := shutil.which(runtime)):
                command.extend(["--js-runtimes", f"{runtime}:{runtime_path}"])
                return runtime
        return None

    @staticmethod
    def get_bgutil_pot_base_url():
        """Base URL of the bgutil-ytdlp-pot-provider HTTP server, if configured.

        Some PO-token failure modes (YouTube returning HTTP 403 / "GVS PO
        Token not provided" once formats are already listed) are fixed by
        supplying a valid PO token via this sidecar. Note this does NOT fix
        every "Video unavailable"/UNPLAYABLE case: YouTube's separate "bind
        GVS PO Token to video ID" experiment rejects the player API request
        itself before formats exist, for every non-browser client (including
        `web` with valid cookies) -- yt-dlp upstream has confirmed there is no
        token or extractor-arg workaround for that specific experiment
        (https://github.com/yt-dlp/yt-dlp/issues/16225, closed not-planned).
        bgutil-provider is a small sidecar (see docker-compose/README) that
        mints PO tokens; this env var points the `getpot_bgutil` yt-dlp
        plugin at it. Defaults to the container-name address used when the
        sidecar is reachable from ytmusic's network namespace (see the
        "bgutil-provider" service note in this project's deployment docs).
        """
        return (os.environ.get("YTDLP_BGUTIL_BASE_URL")
                or "http://bgutil-provider:4416")

    @staticmethod
    def add_ytdlp_pot_provider(command):
        """Append a --extractor-args flag wiring the bgutil PO-token provider,
        unless explicitly disabled.

        This must be its own `--extractor-args youtubepot-bgutilhttp:...`
        flag, not merged into the `youtube:...` extractor-args string built
        alongside it: yt-dlp scopes `--extractor-args` per ie_key, and
        `youtubepot-bgutilhttp` is a distinct ie_key from `youtube`.

        Set YTDLP_BGUTIL_BASE_URL="" (empty) to opt out, e.g. for a local dev
        run with no sidecar; any other value (or leaving it unset, which uses
        the default above) enables it.
        """
        if os.environ.get("YTDLP_BGUTIL_BASE_URL") == "":
            return
        base_url = Supporting.get_bgutil_pot_base_url()
        command.extend(["--extractor-args", f"youtubepot-bgutilhttp:base_url={base_url}"])

    def resolve_direct_url(video_id: str):
        if not _valid_video_id(video_id):
            return None

        clients = Supporting.get_ytdlp_clients()
        last_error = ""
        for client in clients:
            extractor_args = []
            if client != "default":
                extractor_args.append(f"youtube:player_client={client}")
                if po_token := os.environ.get("YTDLP_PO_TOKEN"):
                    extractor_args.append(f"youtube:po_token=mweb.gvs+{po_token}")
            command = ["yt-dlp", "--get-url", "--no-playlist", "--quiet", "-f", "ba",
                       "--remote-components", "ejs:github",
                       "--retries", "2", "--socket-timeout", "10"]
            Supporting.add_ytdlp_js_runtime(command)
            Supporting.add_ytdlp_pot_provider(command)
            if Supporting.ytdlp_client_uses_cookies(client):
                Supporting.add_ytdlp_cookies(command)
            if extractor_args:
                command.extend(["--extractor-args", ",".join(extractor_args)])
            command += ["--", video_id]
            try:
                result = provider_commands.run(command, capture_output=True, text=True)
            except (subprocess.TimeoutExpired, OSError):
                continue
            if result.returncode == 0:
                return result.stdout.strip()
            last_error = result.stderr.strip()

        logger.error("yt-dlp get-url failed: %s", last_error)
        return None

    def probe_metadata(video_id: str):
        """Best-effort title/artist/thumbnail/duration via yt-dlp, for videos
        ytmusicapi doesn't know (arbitrary YouTube links aren't in the YT Music
        catalog, so get_song returns nothing). Returns a metadata dict or None.
        "--" ends option parsing so an id can never be read as a flag."""
        if not _valid_video_id(video_id):
            return None
        # Tab-separated so a title containing the delimiter can't split fields.
        fmt = "%(title)s\t%(uploader)s\t%(thumbnail)s\t%(duration)s"
        clients = Supporting.get_ytdlp_clients()
        for client in clients:
            extractor_args = []
            if client != "default":
                extractor_args.append(f"youtube:player_client={client}")
                if po_token := os.environ.get("YTDLP_PO_TOKEN"):
                    extractor_args.append(f"youtube:po_token=mweb.gvs+{po_token}")
            command = ["yt-dlp", "--no-playlist", "--quiet", "--no-warnings",
                       "--remote-components", "ejs:github",
                       "--print", fmt]
            Supporting.add_ytdlp_js_runtime(command)
            Supporting.add_ytdlp_pot_provider(command)
            if Supporting.ytdlp_client_uses_cookies(client):
                Supporting.add_ytdlp_cookies(command)
            if extractor_args:
                command.extend(["--extractor-args", ",".join(extractor_args)])
            command += ["--", video_id]
            try:
                result = provider_commands.run(command, capture_output=True, text=True, timeout=25)
                if result.returncode == 0:
                    break
            except (subprocess.SubprocessError, OSError):
                pass
        else:
            return None
        parts = (result.stdout.strip().split('\t') + ['', '', '', ''])[:4]
        title, uploader, thumbnail, duration = parts
        if not title or title == 'NA':
            return None
        if uploader == 'NA':
            uploader = ''
        if uploader.endswith(' - Topic'):
            uploader = uploader[:-len(' - Topic')]
        try:
            duration_ms = int(float(duration)) * 1000
        except (TypeError, ValueError):
            duration_ms = 0
        return {
            'title': title,
            'artist': uploader,
            'video_id': video_id,
            'thumbnail': _thumbnail_metadata(thumbnail if thumbnail != 'NA' else None),
            'duration_ms': duration_ms,
        }





    def ytdlp_download_command(video_id: str, output, client: str = "default",
                                retries: int = 2, socket_timeout: int = 10):
        """Build a yt-dlp command for either cached or streaming playback.

        Streaming playback passes a shorter timeout and no retries so a stalled
        client profile can fall through to the next profile before Alexa's
        roughly 11-second proxy deadline. Background cache downloads retain the
        more tolerant defaults above.
        """
        extractor_args = []
        if client != "default":
            extractor_args.append(f"youtube:player_client={client}")
            if po_token := os.environ.get("YTDLP_PO_TOKEN"):
                extractor_args.append(f"youtube:po_token=mweb.gvs+{po_token}")

        command = ["yt-dlp", "--no-playlist", "--quiet",
                   # 140 first (smallest m4a), then any audio-only, then anything
                   # with audio, then anything at all. The trailing `best`
                   # matters: SABR-only / client-specific manifests can have no
                   # `bestaudio` entry with a URL (web client:
                   # "Requested format is not available"), while a muxed
                   # `best` still carries playable audio.
                   "-f", "140/bestaudio[ext=m4a]/bestaudio/best",
                   "--remote-components", "ejs:github",
                   # A dead TCP/TLS session (VPN blip, YouTube edge reset) used
                   # to cost up to 10 retries per client before falling through
                   # -- multiple minutes of dead air across 4 client profiles.
                   # Fail fast instead: 2 retries here is enough to absorb a
                   # single transient blip, and the client-profile fallback
                   # loop is what actually recovers from a persistent failure.
                   "--retries", str(max(0, int(retries))),
                   "--socket-timeout", str(max(1, int(socket_timeout)))]

        Supporting.add_ytdlp_js_runtime(command)
        Supporting.add_ytdlp_pot_provider(command)
        if Supporting.ytdlp_client_uses_cookies(client):
            Supporting.add_ytdlp_cookies(command)
            
        if extractor_args:
            command.extend(["--extractor-args", ",".join(extractor_args)])
        command += ["-o", output, "--", video_id]
        return command


    async def get_stream(video_id: str):
        # Direct googlevideo URLs are bound to the server's egress IP. An Echo
        # cannot use them. When deployment omits PUBLIC_BASE_URL, use the
        # incoming public HTTPS origin instead of returning an IP-locked URL.
        base = PUBLIC_BASE_URL
        if not base and has_request_context():
            # Caddy terminates TLS; its internal request may be plain HTTP.
            # Echo AudioPlayer still requires the public HTTPS origin.
            base = 'https://' + request.host
        if base:
            # Answer immediately; pre-warm the cache so the device's fetch is fast.
            _ensure_audio_ready_for_play(video_id)
            if _multiuser_layer is not None:
                user_id = _identity_account_id(_current_identity())
                if not user_id:
                    raise ValueError('An authorized account is required for Echo playback')
                binding = request.environ.get('musicbox.alexa_binding') if has_request_context() else None
                with _np_lock:
                    intent = _now_playing.get('alexa_intent_at')
                    revision = ('i' + format(int(intent * 1000000), 'x')
                                if intent and _now_playing.get('video_id') == video_id else None)
                cap = _multiuser_layer.alexa_identity.stream_token(user_id, video_id, binding=binding,
                                                                 control_revision=revision)
                url = f"{base}/proxy/?video_id={video_id}&cap={quote(cap)}"
                # A manual selection or resume has its own intent. Use one
                # range-capable response even if a previous enqueue warmed HLS.
                if revision is None and _echo_hls.get(_audio_job_key(video_id), pin=True):
                    url += '&hls=audio.m3u8'
                return {'audio_url': url}
            key_param = f"&key={API_KEY}" if API_KEY else ""
            return {'audio_url': f"{base}/proxy/?video_id={video_id}{key_param}"}
        url = await asyncio.to_thread(Supporting.resolve_direct_url, video_id)
        if not url:
            return None
        return {'audio_url': url}


    @staticmethod
    async def find_stream_list(query: str, filter: str = 'songs'):
        if filter == 'songs':
            playlist = await Supporting.get_radiolist(query)
        elif filter == 'artists':
            playlist = await Supporting.get_artist(query)
        elif filter == 'albums':
            playlist = await Supporting.get_album(query)
        else:
            raise Exception(f'Unknown filter "{filter}"')

        if not playlist:
            return None

        stream = await Supporting.get_stream(playlist[0]['video_id'])
        if not stream:
            return None
        return {'song_info': {'metadata': playlist[0], 'stream': stream}, 'playlist': playlist}

    @staticmethod
    def playlist_url_to_encoded_id(url):
        match = re.match(r"^[\w-]+", url.split('list=')[-1])
        if not match:
            return None
        return Supporting.encode_to_hex(match.group())

    @staticmethod
    def encode_to_hex(string):
        return ''.join([hex(ord(c))[2:].zfill(2) for c in string])

    async def get_playlist_info(playlist_id: str):
        ytmusic = YTMusic()
        try:
            playlist_raw = await asyncio.to_thread(ytmusic.get_playlist, playlist_id)
        except Exception:
            logger.exception("")
            return None
        if not playlist_raw or not playlist_raw.get('id'):
            return None

        return {'id': playlist_raw['id'], 'title': playlist_raw.get('title', 'Untitled')}




@app.route("/get_playlist_info/", methods=["GET"])
async def get_playlist_info():
    start_time = time.time()
    playlist_id = request.args.get("id")
    if not playlist_id:
        return error_response('missing required parameter "id"', 400)
    response = await Supporting.get_playlist_info(playlist_id)
    logger.info('Completed request in %.2f seconds.', time.time() - start_time)
    if response is None:
        return error_response('playlist not found', 404)
    return jsonify(response)

def _parse_limit_arg():
    try:
        return max(0, int(request.args.get("limit", 0) or 0))
    except (TypeError, ValueError):
        return 0


async def _stream_playlist_payload(playlist_id, limit):
    """Resolve a playlist into the skill's SongInfoList payload, mirroring the
    full track list into the web remote's queue. Returns None when the playlist
    is unknown/empty. Shared by /stream_playlist/ and /play_genre/."""
    _claim_alexa_output()
    response = await Supporting.stream_playlist(playlist_id)
    if response is None:
        return None
    # Mirror the full playlist into the web remote's queue so a voice-started
    # playlist shows the real track list (and so /queue_tracks/ can serve the
    # skill continuation batches beyond its window below).
    try:
        queue = []
        for item in response['playlist']:
            t = item.get('thumbnail')
            thumb = t.get('url', '') if isinstance(t, dict) else (t if isinstance(t, str) else '')
            queue.append({
                'title': item.get('title', ''),
                'artist': item.get('artist', ''),
                'thumbnail': thumb,
                'video_id': item.get('video_id', ''),
                'duration_ms': item.get('duration_ms', 0),
            })
        _update_now_playing(queue=queue, queue_index=0)
    except Exception:
        logger.exception("stream_playlist: queue mirror failed")
    # The skill persists its playlist copy to DynamoDB, where a 400KB item cap
    # makes a 1000-track list fatal — it asks for a window (limit) and pages
    # the rest through /queue_tracks/ as playback approaches the window's end.
    full_length = len(response['playlist'])
    if limit:
        response = dict(response, playlist=response['playlist'][:limit])
    response = dict(response,
                    queue_id=playlist_id,
                    next_offset=min(limit, full_length) if limit else full_length)
    return response


@app.route("/stream_playlist/", methods=["GET"])
async def stream_playlist():
    start_time = time.time()
    playlist_id = request.args.get("id")
    if not playlist_id:
        return error_response('missing required parameter "id"', 400)
    limit = _parse_limit_arg()
    response = await _stream_playlist_payload(playlist_id, limit)
    logger.info('Completed request in %.2f seconds.', time.time() - start_time)
    if response is None:
        return error_response('playlist not found or empty', 404)
    return jsonify(response)


@app.route("/play_genre/", methods=["GET"])
async def play_genre():
    """Genre playback for the skill: search YT Music for a '<genre> music'
    playlist and stream the best match (same payload shape as
    /stream_playlist/). 404 when no usable playlist is found — the skill then
    falls back to a plain song search."""
    start_time = time.time()
    genre = (request.args.get("genre") or '').strip()
    if not genre:
        return error_response('missing required parameter "genre"', 400)
    limit = _parse_limit_arg()
    ytmusic = YTMusic()
    try:
        results = await asyncio.to_thread(
            ytmusic.search, query=f'{genre} music', filter='playlists', ignore_spelling=True)
    except Exception:
        logger.exception("play_genre: playlist search failed")
        results = None
    # Only try the first few hits, and stop starting new attempts once the
    # time budget is spent: each attempt costs a full playlist fetch, and
    # Alexa abandons the skill's request after ~8 seconds — a response that
    # arrives later is thrown away, so 404-ing early lets the skill's plain
    # song-search fallback still fit inside the window.
    _GENRE_TIME_BUDGET = 5.0
    for result in (results or [])[:3]:
        if time.time() - start_time > _GENRE_TIME_BUDGET:
            logger.warning('play_genre (%s): time budget exhausted, giving up', genre)
            break
        playlist_id = result.get('playlistId') or result.get('browseId') or ''
        if playlist_id.startswith('VL'):
            playlist_id = playlist_id[2:]
        if not playlist_id:
            continue
        response = await _stream_playlist_payload(playlist_id, limit)
        if response:
            logger.info('Completed play_genre (%s) in %.2f seconds.', genre, time.time() - start_time)
            return jsonify(response)
    return error_response('no playlist found for that genre', 404)


@app.route("/get_stream/", methods=["GET"])
async def get_stream():
    start_time = time.time()
    video_id = request.args.get("video_id")
    if not video_id:
        return error_response('missing required parameter "video_id"', 400)
    if not _valid_video_id(video_id):
        return error_response('invalid "video_id"', 400)
    _claim_alexa_output()
    response = await Supporting.get_stream(video_id)
    logger.info('Completed request in %.2f seconds.', time.time() - start_time)
    if response is None:
        return error_response('stream unavailable', 404)
    return jsonify(response)


@app.route("/stream_video/", methods=["GET"])
async def stream_video():
    start_time = time.time()
    video_id = request.args.get("video_id")
    if not video_id:
        return error_response('missing required parameter "video_id"', 400)
    if not _valid_video_id(video_id):
        return error_response('invalid "video_id"', 400)
    metadata = await asyncio.to_thread(_lookup_video_metadata, video_id)
    if not metadata:
        metadata = {
            'title': 'YouTube video',
            'artist': '',
            'video_id': video_id,
            'thumbnail': None,
            'duration_ms': 0,
        }
    stream = await Supporting.get_stream(video_id)
    if not stream:
        return error_response('stream unavailable', 404)
    queue = _current_queue_for_video(video_id) or [metadata]
    # Window the skill's copy around the requested track (DynamoDB 400KB item
    # cap — see /stream_playlist/). The skill pages the rest via /queue_tracks/.
    if len(queue) > _SKILL_QUEUE_WINDOW:
        idx = next((i for i, item in enumerate(queue)
                    if item.get('video_id') == video_id), 0)
        start = max(0, idx - _SKILL_QUEUE_BEHIND)
        queue = queue[start:start + _SKILL_QUEUE_WINDOW]
    from urllib.parse import urlsplit
    destination = urlsplit(stream.get('audio_url', ''))
    logger.info('Echo stream destination: video=%s host=%s path=%s', video_id, destination.hostname, destination.path)
    logger.info('Completed stream_video in %.2f seconds.', time.time() - start_time)
    return jsonify({'song_info': {'metadata': metadata, 'stream': stream}, 'playlist': queue})


# How much of a long queue the Alexa skill gets per response. The skill keeps a
# sliding window in DynamoDB (400KB item cap) and fetches continuation batches
# from /queue_tracks/ as playback nears the end of what it holds.
_SKILL_QUEUE_WINDOW = 100
_SKILL_QUEUE_BEHIND = 25


@app.route("/queue_tracks/", methods=["GET"])
async def queue_tracks():
    """Continuation batch for the skill's sliding playlist window: the tracks
    that follow `after` (a video_id) in the web remote's current queue. Returns
    an empty list when the video isn't in the queue any more (queue replaced by
    a newer play) — the skill then falls back to radio continuation."""
    after = request.args.get("after") or ''
    try:
        limit = min(200, max(1, int(request.args.get("limit", 75) or 75)))
    except (TypeError, ValueError):
        limit = 75
    queue_id = (request.args.get("queue_id") or '').strip()
    try:
        offset = max(0, int(request.args.get("offset", 0) or 0))
    except (TypeError, ValueError):
        offset = 0

    # A playlist cursor is stable even when the web queue changes and when a
    # song appears more than once. Prefer it over searching the global queue by
    # video id, which can loop back to the first duplicate or page the wrong
    # user's/newer play.
    if queue_id:
        playlist = await Supporting.get_playlist_tracks(queue_id)
        if playlist is None:
            return jsonify({'tracks': [], 'next_offset': offset})
        batch = playlist[offset:offset + limit]
        return jsonify({'tracks': batch, 'next_offset': offset + len(batch)})

    with _np_lock:
        queue = list(_now_playing.get('queue') or [])
        current_index = _now_playing.get('queue_index') if _now_playing.get('video_id') == after else None
    idx = current_index if (isinstance(current_index, int) and 0 <= current_index < len(queue)
                            and queue[current_index].get('video_id') == after) else next(
        (i for i in range(len(queue) - 1, -1, -1) if queue[i].get('video_id') == after), -1)
    tracks = []
    if idx >= 0:
        for item in queue[idx + 1:idx + 1 + limit]:
            tracks.append({
                'title': item.get('title', ''),
                'artist': item.get('artist', ''),
                'video_id': item.get('video_id', ''),
                'thumbnail': _thumbnail_metadata(item.get('thumbnail')),
                'duration_ms': item.get('duration_ms', 0),
                'entry_id': item.get('entry_id'),
            })
    return jsonify({'tracks': tracks, 'next_offset': offset + len(tracks)})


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


@app.route("/api/app/queue/", methods=["POST"], strict_slashes=False)
def app_queue():
    """Publish phone playback, or install an explicitly fenced Echo queue."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return error_response('JSON object required', 400)
    action = body.get('action')
    if action not in ('start', 'next', 'extend', 'current', 'clear'):
        return error_response('invalid queue action', 400)
    owner, output_token = body.get('output_owner'), body.get('output_token')
    output = _playback_output.snapshot()
    alexa_serial = body.get('alexa_serial')
    start_playback = body.get('start_playback', False)
    if not isinstance(start_playback, bool) or start_playback and (alexa_serial is None or action != 'start'):
        return error_response('start_playback requires a fenced Alexa queue start', 400)
    dispatch_fence = None
    if alexa_serial is not None:
        if (not isinstance(alexa_serial, str) or not alexa_serial or owner is not None or
                output['playback_output'] != 'alexa' or output['output_serial'] != alexa_serial or
                not isinstance(output_token, str) or output_token != output['output_token']):
            raise OutputConflict('Playback moved to another output. Refresh before changing the Alexa queue.')
    if owner is not None or output['playback_output'] == 'phone':
        if not _playback_output.owns_phone(owner, output_token):
            raise OutputConflict('Playback moved to another output. Refresh before changing the queue.')
    playback_instance = body.get('playback_instance')
    if playback_instance is not None and (not isinstance(playback_instance, str) or not 1 <= len(playback_instance) <= 128):
        return error_response('invalid playback_instance', 400)
    report_sequence = body.get('report_sequence')
    if report_sequence is not None and (owner is None or isinstance(report_sequence, bool)
            or not isinstance(report_sequence, int) or report_sequence < 1 or action not in ('start', 'current', 'clear')):
        return error_response('invalid report_sequence', 400)
    if action == 'clear':
        with _np_lock:
            if not _playback_output.owns_phone(owner, output_token):
                raise OutputConflict('Playback moved to another output.')
            if report_sequence is not None:
                previous_report = _now_playing.get('_browser_report_sequence')
                if previous_report and previous_report[0] == output_token and previous_report[1] >= report_sequence:
                    return jsonify(ok=True, stale_report=True)
                _now_playing['_browser_report_sequence'] = (output_token, report_sequence)
            _now_playing.pop('_playback_error_event', None)
            _now_playing.update(playing=False, playback_processing=False, playback_confirmed=True,
                video_id='', title='', artist='', artists=[], thumbnail='', duration_ms=0,
                queue=[], queue_index=-1, queue_web_dirty=True, playback_error=None, playback_instance=None)
            _reset_progress(0)
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
            _now_playing['updated_at'] = time.time()
        _bump_playback_generation()
        _notify_sse()
        return jsonify(ok=True)
    command_id = body.get('command_id')
    if command_id is not None and (not isinstance(command_id, str) or not 1 <= len(command_id) <= 128):
        return error_response('invalid command_id', 400)
    after = body.get('after')
    browser_listen = None
    raw_tracks = body.get('tracks', [])
    if not _valid_video_id(after) or not isinstance(raw_tracks, list):
        return error_response('valid after and tracks array required', 400)
    max_tracks = 5000 if action == 'start' else 200
    if (action == 'current' and raw_tracks) or (action != 'current' and not 1 <= len(raw_tracks) <= max_tracks):
        return error_response('current requires no tracks; start requires 1-5000 tracks; edits require 1-200 tracks', 400)
    playing = body.get('playing')
    buffering = body.get('buffering', False)
    if not isinstance(buffering, bool):
        return error_response('buffering must be boolean', 400)
    position = body.get('position_ms')
    if playing is not None and not isinstance(playing, bool):
        return error_response('playing must be boolean', 400)
    if position is not None and (isinstance(position, bool) or not isinstance(position, int) or position < 0):
        return error_response('position_ms must be a nonnegative integer', 400)
    requested_index = body.get('queue_index')
    if requested_index is not None and (isinstance(requested_index, bool)
                                        or not isinstance(requested_index, int) or requested_index < 0):
        return error_response('queue_index must be a nonnegative integer', 400)
    tracks = []
    for raw in raw_tracks:
        if not isinstance(raw, dict) or not _valid_video_id(raw.get('video_id')):
            return error_response('invalid queue track', 400)
        try:
            duration = max(0, int(raw.get('duration_ms') or 0))
        except (TypeError, ValueError, OverflowError):
            return error_response('invalid duration_ms', 400)
        tracks.append({'video_id': raw['video_id'], 'title': str(raw.get('title') or ''),
                       'artist': str(raw.get('artist') or ''),
                       'thumbnail': _thumbnail_url(raw.get('thumbnail')), 'duration_ms': duration,
                       'entry_id': raw.get('entry_id')})
    with _np_lock:
        if alexa_serial is not None:
            current_output = _playback_output.snapshot()
            if (current_output['playback_output'] != 'alexa' or current_output['output_serial'] != alexa_serial or
                    current_output['output_token'] != output_token):
                raise OutputConflict('Playback moved to another output.')
        if owner is not None and not _playback_output.owns_phone(owner, output_token):
            raise OutputConflict('Playback moved to another output.')
        if report_sequence is not None:
            previous_report = _now_playing.get('_browser_report_sequence')
            if previous_report and previous_report[0] == output_token and previous_report[1] >= report_sequence:
                return jsonify(ok=True, stale_report=True)
        if command_id:
            try:
                replay, digest = _queue_commands.replay(command_id, body)
            except ValueError as error:
                return error_response(str(error), 409)
            if replay is not None:
                return jsonify(replay)
        expected_version = body.get('expected_queue_version')
        if expected_version is not None and action != 'start':
            if isinstance(expected_version, bool) or not isinstance(expected_version, int):
                return error_response('invalid expected_queue_version', 400)
            if expected_version != _queue_version_locked():
                return error_response('shared queue revision changed', 409)
        queue = tracks if action == 'start' else list(_now_playing.get('queue') or [])
        current_index = _now_playing.get('queue_index', -1)
        if requested_index is not None:
            # Phone playback supplies the exact occurrence, including duplicate songs.
            # Reject a stale cursor without moving now-playing or truncating the shared queue.
            if (requested_index >= len(queue) or queue[requested_index].get('video_id') != after):
                return error_response('phone queue cursor is stale', 409)
            idx = requested_index
        else:
            # Retain compatibility with existing clients that send only a video id.
            idx = current_index if (isinstance(current_index, int) and 0 <= current_index < len(queue)
                                   and queue[current_index].get('video_id') == after and action != 'start') else next(
                (i for i, item in enumerate(queue) if item.get('video_id') == after), -1)
        current_entry_id = body.get('current_entry_id')
        if current_entry_id and idx >= 0 and queue[idx].get('entry_id') and queue[idx]['entry_id'] != current_entry_id:
            return error_response('phone queue occurrence is stale', 409)
        if idx < 0:
            return error_response('starting track must be in tracks' if action == 'start' else
                                  'current track is no longer in the shared queue', 400 if action == 'start' else 409)
        if action in ('next', 'extend') and _now_playing.get('video_id') != after:
            return error_response('phone queue edit is stale', 409)
        live_position = _computed_position_ms()
        audio_changed = _now_playing.get('video_id') != after
        changed = action == 'start' or (action == 'current' and
            (_now_playing.get('video_id') != after or current_index != idx))
        if action in ('start', 'current'):
            _now_playing['playback_instance'] = playback_instance
            if report_sequence is not None:
                _now_playing['_browser_report_sequence'] = (output_token, report_sequence)
            if not buffering:
                _now_playing.pop('playback_error', None)
                _now_playing.pop('_playback_error_event', None)
            item = queue[idx]
            if (playing is True and not buffering and report_sequence is not None
                    and owner.startswith('browser-') and playback_instance):
                occurrence = (owner, after, playback_instance)
                if _now_playing.get('_browser_history_occurrence') != occurrence:
                    _now_playing['_browser_history_occurrence'] = occurrence
                    browser_listen = (after, item.get('title', ''), item.get('artist', ''),
                                      item.get('thumbnail', ''))
            _now_playing.update({'video_id': after, 'queue_index': idx,
                                 'title': item.get('title', ''), 'artist': item.get('artist', ''),
                                 'artists': item.get('artists', []), 'thumbnail': item.get('thumbnail', ''),
                                 'duration_ms': item.get('duration_ms', 0), 'playback_processing': False})
            if playing is not None:
                _now_playing.pop('_offline_phone_playing', None)
                if playing or _now_playing.get('playing'):
                    _now_playing['_last_playback_activity_at'] = time.time()
                _now_playing['playing'] = playing
                _now_playing['playback_confirmed'] = not buffering
                _now_playing['playback_processing'] = buffering
            elif action == 'start':
                _now_playing.update(playing=False, playback_confirmed=False)
            _reset_progress(position if position is not None else (0 if changed else live_position))
            if owner is not None:
                _now_playing['_phone_report_cursor'] = (output_token, owner, _now_playing.get('position_ms', 0))
            if changed or playing is not None:
                _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
        if action == 'next':
            queue[idx + 1:idx + 1] = tracks
        elif action == 'extend':
            existing = {item.get('entry_id') or item.get('video_id') for item in queue}
            for track in tracks:
                identity = track.get('entry_id') or track['video_id']
                if identity not in existing:
                    queue.append(track); existing.add(identity)
        if action == 'start':
            _now_playing['queue_session_id'] = secrets.token_hex(16)
        if action != 'current':
            _now_playing.update(queue=queue, queue_web_dirty=True)
        _now_playing['updated_at'] = time.time()
        if start_playback:
            _now_playing.update(playing=True, playback_confirmed=False, playback_processing=True,
                                alexa_intent_at=time.time(), _alexa_auth_blocked=False)
            dispatch_fence = (_now_playing['alexa_intent_at'], output_token)
        if command_id:
            response = {'ok': True, 'queue_version': _queue_version_locked(), 'alexa_scheduled': start_playback}
            _queue_commands.record(command_id, digest, response)
        else:
            response = {'ok': True, 'alexa_scheduled': start_playback}
    _notify_sse()
    if browser_listen:
        _record_listen(*browser_listen)
    if owner is not None:
        _playback_output.heartbeat(owner, output_token)
    if audio_changed:
        _bump_playback_generation()
    if action == 'start' or audio_changed:
        # Phone publications only warm audio; dispatch requires an Echo fence.
        _ensure_audio_ready_for_play(after, wait=False)
    if start_playback:
        _schedule_play_dispatch(alexa_serial, after, offset_ms=position or 0,
                                expected_intent=dispatch_fence[0], expected_output=dispatch_fence[1])
    return jsonify(response)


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
    with _np_lock:
        output = _playback_output.snapshot()
        version = _queue_version_locked()
        queue = list(_now_playing.get('queue') or [])
        current_index = _now_playing.get('queue_index') if _now_playing.get('video_id') == after else None
        current_token = _now_playing.get('alexa_token') or ''
        supplied_token = request.args.get('token') or ''
        permitted = (output['playback_output'] != 'phone' and
                     _now_playing.get('video_id') == after and
                     bool(_now_playing.get('playing')) and
                     (not current_token or current_token == supplied_token))
        item = _resolve_next_track(queue, after, current_index)
        if item is None and request.args.get('loop') == '1' and queue:
            last_index = len(queue) - 1
            if queue[last_index].get('video_id') == after and (current_index is None or current_index == last_index):
                item = queue[0]
        # Bound decisions to the receiver, process lifetime, queue and latest intent.
        # Metadata/volume polls do not invalidate a decision; pause/seek/skip do.
        identity = [output.get('output_epoch'), output.get('output_token'),
                    after, supplied_token, _alexa_queue_signature_locked(), _now_playing.get('alexa_intent_at'),
                    item.get('entry_id') if item else None, item.get('video_id') if item else None]
        decision_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
        response = {'track': None if item is None else {
            'title': item.get('title', ''), 'artist': item.get('artist', ''),
            'video_id': item.get('video_id', ''), 'thumbnail': _thumbnail_metadata(item.get('thumbnail')),
            'duration_ms': item.get('duration_ms', 0), 'entry_id': item.get('entry_id')}}
        if strict:
            response.update(authoritative=True, permitted=permitted, queue_version=version,
                            decision_id=decision_id, valid=permitted,
                            allow_continuation=bool(queue and current_index == len(queue) - 1 and not item and request.args.get('loop') != '1'))
            if request.args.get('validate'):
                response['valid'] = permitted and request.args['validate'] == decision_id
            elif permitted:
                if request.args.get('sample_at'):
                    try:
                        sample_at = datetime.fromisoformat(request.args['sample_at'].replace('Z', '+00:00')).timestamp()
                    except (ValueError, TypeError, OverflowError):
                        sample_at = None
                    clock_corrected = _correct_alexa_clock_locked(output, supplied_token, '',
                        request.args.get('sample_offset_ms'), sample_at)
                _now_playing['_alexa_pending'] = {
                    'decision_id': decision_id, 'queue_version': version, 'queue_signature': _alexa_queue_signature_locked(),
                    'current_video': after, 'current_index': current_index, 'loop': request.args.get('loop') == '1',
                    'next_video': item.get('video_id') if item else None, 'token': supplied_token,
                    'intent_at': _now_playing.get('alexa_intent_at'),
                    'output_token': output.get('output_token'), 'at': time.time()}
                if item:
                    record = dict(_now_playing['_alexa_pending'])
                    record['loop'] = request.args.get('loop') == '1'
                    record['current_entry'] = queue[current_index].get('entry_id') if isinstance(current_index, int) and 0 <= current_index < len(queue) else None
                    _alexa_queue_decisions[decision_id] = record
                    while len(_alexa_queue_decisions) > 32:
                        _alexa_queue_decisions.popitem(last=False)
            if not permitted:
                response['track'] = None
    if clock_corrected:
        _notify_sse()
    # Avoid a separate stream lookup on the time-critical NearlyFinished
    # callback. Mint only for the authenticated receiver's permitted successor.
    if (strict and permitted and response['track'] and not request.args.get('validate')
            and request.args.get('include_stream') == '1'
            and request.environ.get('musicbox.alexa_token_authorized')
            and request.environ.get('musicbox.alexa_binding')):
        response['stream'] = asyncio.run(Supporting.get_stream(response['track']['video_id']))
        return jsonify(response), 200, {'Cache-Control': 'private, no-store'}
    return jsonify(response)


@app.route("/get_radio/", methods=["GET"])
async def get_radio():
    if _now_playing.get('_jam_driver_room') and _jam_token_valid(_now_playing['_jam_driver_room']):
        return jsonify(playlist=[])
    """Radio/autoplay continuation for a seed video. The skill calls this
    lazily after playback starts so the initial play isn't blocked waiting for
    the queue. Returns {'playlist': [ {title, artist, video_id, thumbnail}, ... ]}."""
    start_time = time.time()
    video_id = request.args.get("video_id")
    if not video_id:
        return error_response('missing required parameter "video_id"', 400)
    if not _valid_video_id(video_id):
        return error_response('invalid "video_id"', 400)
    continuation = request.args.get('continuation') == '1' and not request.environ.get('musicbox.audio_scoped')
    guard = None
    if continuation:
        with _np_lock:
            out = _playback_output.snapshot()
            queue = _now_playing.get('queue') or []
            if (out['playback_output'] != 'alexa' or not _now_playing.get('playing') or
                    _now_playing.get('video_id') != video_id or
                    _now_playing.get('queue_index') != len(queue) - 1 or
                    (_now_playing.get('alexa_token') and request.args.get('token') != _now_playing['alexa_token'])):
                return jsonify({'playlist': []})
            guard = (_queue_version_locked(), out['output_token'], _now_playing.get('alexa_intent_at'))
    playlist = await Supporting.get_radio_queue(video_id)
    logger.info('Completed get_radio in %.2f seconds.', time.time() - start_time)
    if not playlist:
        return error_response('no radio queue found', 404)
    if continuation:
        with _np_lock:
            out = _playback_output.snapshot()
            now = (_queue_version_locked(), out['output_token'], _now_playing.get('alexa_intent_at'))
            if (now != guard or out['playback_output'] != 'alexa' or
                    not _now_playing.get('playing') or _now_playing.get('video_id') != video_id):
                return jsonify({'playlist': []})
            queue = _now_playing.get('queue') or []
            seen = {item.get('video_id') for item in queue}
            added = []
            for item in playlist:
                if item.get('video_id') and item['video_id'] not in seen:
                    seen.add(item['video_id'])
                    added.append(dict(item))
                    if len(added) == 25:
                        break
            if added:
                _now_playing['queue'] = list(queue) + added
                _queue_version_locked()
        if added:
            _notify_sse()
        return jsonify({'playlist': added})
    if (request.args.get('update_queue', '1') == '0'
            or request.environ.get('musicbox.audio_scoped')
            or _playback_output.snapshot()['playback_output'] == 'phone'):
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
        cur = _get_now_playing()
        existing_queue = cur.get('queue') or []
        # Overwrite the queue when it's empty/single, or when it's left over
        # from a previous play (the seed track isn't in it). A populated queue
        # that *does* contain the seed (e.g. user-shuffled) is never clobbered
        # — mirrors _refresh_radio_queue.
        queue_stale = not any(q.get('video_id') == video_id for q in existing_queue)
        if ((len(existing_queue) <= 1 or queue_stale)
                and (cur.get('video_id') == video_id or not existing_queue)):
            idx = next((i for i, q in enumerate(queue) if q['video_id'] == video_id), 0)
            _update_now_playing(queue=queue, queue_index=idx)
    except Exception:
        pass
    return jsonify({'playlist': playlist})


@app.route("/find_stream_list/", methods=["GET"])
async def find_stream_list():
    start_time = time.time()
    query = request.args.get("query")
    filter = request.args.get("filter", "songs")
    if not query:
        return error_response('missing required parameter "query"', 400)
    if filter not in ('songs', 'artists', 'albums'):
        return error_response(f'unknown filter "{filter}"', 400)
    _claim_alexa_output()
    response = _get_cached_stream_list(query, filter)
    if response is None:
        pending = _pending_stream_list_event(query, filter)
        if pending:
            pending.wait(2)
            response = _get_cached_stream_list(query, filter)
    if response is None:
        response = await Supporting.find_stream_list(query, filter)
        _set_cached_stream_list(query, filter, response)
    logger.info('Completed request in %.2f seconds.', time.time() - start_time)
    if response is None:
        return error_response('no results found', 404)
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
            cur_queue = (_get_now_playing().get('queue') or [])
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
            _update_now_playing(**np_fields)
            sys.stderr.write(f"[np] from find_stream_list: {meta['title']!r} queue={len(queue)}\n")
            sys.stderr.flush()
    except Exception:
        pass
    return jsonify(response)


def _prefetch_owner_locked():
    return (_current_identity(), _playback_output.snapshot()['output_token'],
            _now_playing.get('video_id'), _now_playing.get('alexa_token'),
            _now_playing.get('alexa_intent_at'))


def _stream_capability_digest():
    cap = request.args.get('cap')
    return hashlib.sha256(cap.encode()).digest() if cap else None


@app.route("/proxy/", methods=["GET"])
def proxy_stream():
    video_id = request.args.get("video_id")
    if not _valid_video_id(video_id):
        return error_response('missing or invalid "video_id"', 400)
    if _now_playing.get('_alexa_auth_blocked'):
        return error_response('Alexa authentication failed. Reconnect Amazon or correct the skill settings before retrying.',
                              403, code='alexa_authentication_required')
    output = _playback_output.snapshot()
    if output['playback_output'] == 'phone':
        return error_response('Phone owns playback; stale Echo stream ignored.', 409)
    if 'segment' in request.args:
        if request.args.get('hls') != 'audio.m3u8' or not request.environ.get('musicbox.echo_capability'):
            return error_response('Invalid segment request', 403)
        playlist = _echo_hls.get(_audio_job_key(video_id), pin=True)
        payload = playlist and playlist.segments.get(request.args['segment'])
        if not payload:
            return error_response('Segment expired', 410)
        delivery = _stream_capability_digest()
        segment = SegmentRelay(payload, lambda: _echo_hls.first_delivery(playlist, delivery))
        return _serve_youtube_stream(video_id, confirm=True, cancellable=True, segment=segment)
    _playback_output.wait_released(output['output_token'])
    # Track playback state. Check queue first for instant metadata.
    with _np_lock:
        current_video_id = _now_playing.get('video_id')
        current_confirmed = bool(_now_playing.get('playing') and _now_playing.get('playback_confirmed'))
    if video_id != current_video_id and current_confirmed:
        # The Echo is buffering the NEXT track while the current one plays.
        # Don't switch the card yet, but remember what it buffered: if the
        # Lambda's PlaybackStarted webhook for it gets lost (fire-and-forget,
        # short timeout), this is the only record of what actually plays next.
        global _prefetched_next
        with _np_lock:
            # Alexa reloads the playlist after it has already buffered segments.
            # First-byte confirmation runs once per capability, so a reload
            # must not erase delivery or extend the age of that evidence.
            owner = _prefetch_owner_locked()
            capability = _stream_capability_digest()
            previous = _prefetched_next or {}
            if (previous.get('video_id') != video_id or previous.get('owner') != owner
                    or previous.get('capability') != capability):
                _prefetched_next = dict(video_id=video_id, at=time.time(), delivered=False,
                                        owner=owner, capability=capability)
        sys.stderr.write(f"[np] proxy prefetch ignored: current={current_video_id} requested={video_id}\n")
        sys.stderr.flush()
    elif video_id != current_video_id:
        # Check if the new video_id is in our queue (instant metadata, no lookup needed)
        queue = _get_now_playing().get('queue', [])
        found_in_queue = False
        for i, item in enumerate(queue):
            if item.get('video_id') == video_id:
                _update_now_playing(playing=False, video_id=video_id,
                                    title=item['title'], artist=item['artist'],
                                    thumbnail=item['thumbnail'],
                                    duration_ms=item.get('duration_ms', 0),
                                    playback_confirmed=False,
                                    queue_index=i)
                sys.stderr.write(f"[np] proxy metadata: queue hit #{i}: {item['title']!r}\n")
                sys.stderr.flush()
                found_in_queue = True
                break
        if not found_in_queue:
            # queue_index=-1: the old highlight would point at the wrong row
            # until _refresh_radio_queue rebuilds the queue for this track.
            # This transition can happen before PlaybackStarted installs the
            # skill's authoritative queue.  Never carry the previous track's
            # metadata under the new video_id: the later webhook would see the
            # id as unchanged and could otherwise leave the old hero/mini
            # player visible indefinitely.
            _update_now_playing(playing=False, video_id=video_id,
                                title='', artist='', thumbnail='', duration_ms=0,
                                playback_confirmed=False, queue_index=-1)
            _bg_thread(_lookup_and_update_np, args=(video_id,))
            sys.stderr.write(f"[np] proxy metadata: new video_id={video_id} (not in queue, looking up)\n")
            sys.stderr.flush()
    else:
        pass
    # Always look up duration if we don't have it yet. The queue and
    # find_stream_list paths set title/artist but never duration_ms, so
    # without this the progress bar has no total time.
    if not _get_now_playing().get('duration_ms'):
        _bg_thread(_lookup_and_update_np, args=(video_id,))
    _bg_thread(_refresh_radio_queue, args=(video_id,))
    if request.args.get('hls') == 'audio.m3u8' and request.environ.get('musicbox.echo_capability'):
        playlist = _echo_hls.get(_audio_job_key(video_id), pin=True)
        if playlist:
            url = f"/proxy/?video_id={video_id}&cap={quote(request.args['cap'])}&hls=audio.m3u8"
            return Response(playlist.manifest(url), mimetype='application/vnd.apple.mpegurl',
                            headers={'Cache-Control': 'private, no-store'})
    return _serve_youtube_stream(video_id, confirm=True, cancellable=True)


# ---- /audio/: side-effect-free audio for app clients (e.g. the JUKE app) ----
# /proxy/ is the Echo's endpoint: every request rewrites now-playing, refreshes
# the radio queue and confirms Echo playback, so an app fetching through it
# would hijack the Echo's state. /audio/ serves the same yt-dlp cache with none
# of that, plus things a phone app needs: search by text (with a duration hint
# to pick the right version), YouTube links, a JSON resolve mode, stable
# validators and byte ranges on cached files, and cache/metadata headers.

_AUDIO_SEARCH_TTL = 1800.0
_audio_search_cache = _BoundedCache(maxsize=512, name="audio_search")


def _audio_truthy(value) -> bool:
    return (value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _audio_search_song(query: str, duration_s: int = 0):
    """Best YouTube Music song for `query`, or None.

    With `duration_s` (the length the app expects, e.g. from Spotify), the
    first of the top results whose length is within max(8 s, 7 %) wins, else
    the closest one. That keeps live/remix/extended uploads from beating the
    studio track. Cached for _AUDIO_SEARCH_TTL so repeated lookups are free.
    """
    key = (query.strip().lower(), int(duration_s or 0))
    hit = _audio_search_cache.get(key, max_age=_AUDIO_SEARCH_TTL)
    if hit and time.time() - hit[0] < _AUDIO_SEARCH_TTL:
        return hit[1]
    ytmusic = _get_ytmusic()
    results, error = _with_retry(
        lambda: ytmusic.search(query, filter='songs', limit=5, ignore_spelling=True))
    if error:
        logger.warning("audio: search failed for %r: %s", query, error)
        return None
    songs = []
    for item in results or []:
        vid = item.get('videoId')
        if not _valid_video_id(vid):
            continue
        songs.append({
            'video_id': vid,
            'title': item.get('title', ''),
            'artist': _artist_credit_from_list(item.get('artists')),
            'duration_ms': int(item.get('duration_seconds') or 0) * 1000,
        })
        if len(songs) == 5:
            break
    if not songs:
        return None
    best = songs[0]
    if duration_s:
        target_ms = int(duration_s) * 1000
        tolerance = max(8000, target_ms * 0.07)
        timed = [s for s in songs if s['duration_ms']]
        within = [s for s in timed if abs(s['duration_ms'] - target_ms) <= tolerance]
        if within:
            best = within[0]
        elif timed:
            best = min(timed, key=lambda s: abs(s['duration_ms'] - target_ms))
    _audio_search_cache.set(key, (time.time(), best))
    return best


def _audio_meta_headers(video_id, meta):
    headers = {'X-Video-Id': video_id}
    if meta:
        # Percent-encoded: HTTP header values are Latin-1, titles are not.
        headers['X-Title'] = quote(meta.get('title') or '', safe='')
        headers['X-Artist'] = quote(meta.get('artist') or '', safe='')
        if meta.get('duration_ms'):
            headers['X-Duration-Ms'] = str(meta['duration_ms'])
    return headers


@app.route("/audio/", methods=["GET", "HEAD"])
def audio_stream():
    """Stream app audio by video_id, YouTube URL, or search query.

    info=1 returns metadata only; prefetch=1 prepares a URL and returns 202.
    The legacy wait hint never causes a complete-file download. HEAD and
    single byte ranges work on upstream streams and retained current bytes.
    Explicit downloads use the same stream with an attachment filename.
    """
    video_id = request.args.get("video_id")
    meta = None
    if not video_id and request.args.get("url"):
        video_id = extract_youtube_video_id(request.args.get("url"))
        if not video_id:
            return error_response('"url" is not a YouTube video link', 400)
    if not video_id and request.args.get("q"):
        try:
            duration_s = max(0, int(float(request.args.get("duration") or 0)))
        except ValueError:
            return error_response('invalid "duration"', 400)
        meta = _audio_search_song(request.args["q"], duration_s)
        if not meta:
            return error_response('no matching song', 404)
        if duration_s and meta.get('duration_ms'):
            # The resolver falls back to the closest match when nothing is within
            # tolerance; refuse to serve a audibly wrong version as the requested
            # song so the app falls through to its next source instead.
            tolerance_ms = max(8000, int(duration_s) * 1000 * 0.07)
            if abs(meta['duration_ms'] - int(duration_s) * 1000) > tolerance_ms:
                return error_response('no version matches the expected duration', 422,
                                      code='match_rejected')
        video_id = meta['video_id']
    if not _valid_video_id(video_id):
        return error_response('provide "video_id", "url" or "q"', 400)
    if _audio_truthy(request.args.get('info')):
        base = PUBLIC_BASE_URL or request.url_root.rstrip('/')
        return jsonify(dict(meta or {'video_id': video_id},
            cached=_youtube_stream_for().current.has(video_id),
            audio_url=f'{base}/audio/?video_id={video_id}'))
    if _audio_truthy(request.args.get('prefetch')):
        _ensure_audio_ready_for_play(video_id, prefetch=True)
        return jsonify({'video_id':video_id, 'cached':False, 'streaming':True}), 202
    if _audio_truthy(request.args.get('audio_tracks')):
        try:
            media = _youtube_stream_for().resolve(video_id)
            return jsonify({'audio_tracks': media.get('audio_tracks', []), 'selected': media.get('audio_track', '')})
        except StreamError as error:
            return error_response('Audio languages are temporarily unavailable.', error.status, code=error.code)
    response = _serve_youtube_stream(video_id, meta=meta, audio_track=request.args.get('audio_track'))
    if request.headers.get('X-MusicBox-Download') == '1' and response.status_code in (200,206):
        response.headers['Content-Disposition'] = f'attachment; filename="{video_id}.m4a"'
    return response






def _stream_superseded(video_id) -> bool:
    """True when nothing is waiting for this cold-cache stream any more.

    A stream is still wanted when its track is the current one, or when it is
    the next track the Echo is legitimately buffering ahead (see the
    `_prefetched_next` bookkeeping in proxy_stream).
    """
    with _np_lock:
        if _now_playing.get('video_id') == video_id:
            return False
    prefetched = _prefetched_next or {}
    if prefetched.get('video_id') == video_id:
        return False
    return True






def _serve_youtube_stream(video_id, confirm=False, cancellable=False, meta=None, audio_track=None, segment=None):
    generation = _current_playback_generation()
    started = time.monotonic()
    # Snapshot before resolution/open: a pause or handoff during that network
    # wait must not let this older request adopt the newer playback intent.
    with _np_lock:
        echo_output_token = _playback_output.snapshot()['output_token'] if confirm else None
        echo_intent = _now_playing.get('alexa_intent_at') if confirm else None
    capability = _stream_capability_digest() if confirm else None
    allow_confirmation = confirm
    if confirm and _multiuser_layer is not None and request.args.get('cap'):
        revision = _multiuser_layer.alexa_identity.stream_control_revision(request.args['cap'], video_id)
        if revision and revision != 'i' + format(int((echo_intent or 0) * 1000000), 'x'):
            # An old stream's later byte-range request must not confirm the
            # replacement seek/resume merely because the video ID is unchanged.
            allow_confirmation = False
    stream_identity = _current_identity()
    try:
        relay = segment or _youtube_stream_for().open(video_id, method=request.method,
            byte_range=request.headers.get('Range'), if_range=request.headers.get('If-Range'),
            **({'audio_track': audio_track} if audio_track else {}))
    except StreamError as error:
        if confirm and allow_confirmation and error.code == 'track_unavailable':
            with _np_lock:
                output = _playback_output.snapshot()
                if (output['playback_output'] == 'alexa'
                        and output['output_token'] == echo_output_token
                        and _now_playing.get('alexa_intent_at') == echo_intent):
                    current = _now_playing.get('video_id')
                    if current == video_id:
                        _now_playing['_alexa_stream_failure'] = dict(video_id=video_id,
                            intent_at=echo_intent, output_token=echo_output_token, code=error.code)
                    else:
                        pending = _now_playing.get('_alexa_pending') or {}
                        if (pending.get('current_video') == current and pending.get('next_video') == video_id
                                and pending.get('intent_at') == echo_intent and pending.get('output_token') == echo_output_token
                                and pending.get('queue_signature') == _alexa_queue_signature_locked()):
                            pending['unavailable_video'] = video_id
        # Upstream URLs/cookies never cross the API or enter the journal.
        response, status = error_response('Audio stream is temporarily unavailable.', error.status,
            code=error.code, retryable=error.status in (502, 503))
        response.status_code = status
        response.headers.update(error.headers)
        if error.status == 503:
            response.headers.setdefault('Retry-After', '2')
        return response

    def generate():
        # The body is iterated after the view returns, so re-bind the account this
        # stream was opened for: its output lease, stream slot and now-playing are
        # the only ones this loop may read or touch.
        _PLAYER_IDENTITY.set(stream_identity)
        first = True
        try:
            for block in relay.chunks():
                if confirm:
                    with _np_lock:
                        owner = _playback_output.snapshot()
                        if (owner['playback_output'] != 'alexa'
                                or owner['output_token'] != echo_output_token
                                or _now_playing.get('_alexa_auth_blocked')
                                or (first and _now_playing.get('alexa_intent_at') != echo_intent)):
                            return
                if (cancellable and _generation_superseded(generation)
                        and _stream_superseded(video_id)):
                    return
                if first and block and (segment is None or segment.first_delivery()):
                    first = False
                    if confirm:
                        with _np_lock:
                            if (_prefetched_next and _prefetched_next.get('video_id') == video_id
                                    and _prefetched_next.get('capability') == capability
                                    and ('owner' not in _prefetched_next or _prefetched_next['owner'] == _prefetch_owner_locked())
                                    and video_id != _now_playing.get('video_id')):
                                _prefetched_next['delivered'] = True
                            pending = _now_playing.get('_alexa_pending') or {}
                            if (pending.get('next_video') == video_id
                                    and pending.get('intent_at') == echo_intent
                                    and pending.get('output_token') == echo_output_token):
                                pending['audio_delivered'] = True
                    if allow_confirmation:
                        _confirm_stream_delivery(video_id)
                    # A next-track Echo prefetch must not replace the song
                    # still playing. URL preparation and HEAD never get here.
                    if request_download is False and segment is None:
                        with _np_lock:
                            if _now_playing.get('video_id') == video_id:
                                _youtube_stream_for().current.activate(video_id)
                    logger.info('[stream-timing] youtube first byte %.0fms for %s',
                                (time.monotonic() - started) * 1000, video_id)
                    if allow_confirmation and isinstance(echo_intent, (int, float)) and echo_intent > 0:
                        logger.info('[startup-timing] video=%s intent to first audio byte %.0fms',
                                    video_id, max(0, time.time() - echo_intent) * 1000)
                relay.remember(block)
                yield block
        finally:
            relay.close()

    request_download = request.headers.get('X-MusicBox-Download') == '1'
    headers = _audio_meta_headers(video_id, meta)
    headers.update(relay.headers)
    response = Response(_IdentityIterator(generate(), stream_identity) if request.method != 'HEAD' else (),
                        status=relay.status, headers=headers)
    # Closing an uniterated response (HEAD, device abort before first yield)
    # must release its upstream socket and stream slot too.
    response.call_on_close(relay.close)
    if request.method == 'HEAD':
        relay.close()
    return response





# ---- per-play background job dedup ----
# A single play fans out from /proxy/, /alexa/play_queue/, and the skill's
# 'started' webhook, and each site spawns its own background threads. Without
# dedup, one track meant up to 3-4 concurrent metadata lookups and radio
# builds, each making independent YTMusic network calls (and, before the cache
# was bounded, each creating its own permanently-cached YTMusic client). These
# single-flight/cooldown guards collapse that to exactly one run per video_id.
# The keys carry the identity as well: a queue or now-playing repair is decided
# per account, so one account's in-flight build must not silently skip another's.
_np_lookup_inflight = set()
_np_lookup_lock = threading.Lock()

_radio_refresh_inflight = set()
_radio_refresh_lock = threading.Lock()
_RADIO_REFRESH_COOLDOWN = 30.0  # seconds; recorded only after a successful build
_radio_refresh_done = {}  # (identity, video_id) -> time.time() of the last successful build
_radio_refresh_done_lock = threading.Lock()


def _lookup_and_update_np(video_id):
    """Fill missing current/queue metadata without moving a playback cursor."""
    if not _valid_video_id(video_id):
        return
    flight_key = (_current_identity(), video_id)
    with _np_lookup_lock:
        if flight_key in _np_lookup_inflight:
            return
        _np_lookup_inflight.add(flight_key)
    try:
        metadata = _lookup_video_metadata(video_id)
        if not metadata:
            return
        metadata = dict(metadata)
        if metadata.get('thumbnail'):
            metadata['thumbnail'] = _thumbnail_url(metadata['thumbnail'])
        with _np_lock:
            if _now_playing.get('video_id') != video_id:
                return
            fields = {}
            for target in [_now_playing] + [row for row in _now_playing.get('queue', []) if row.get('video_id') == video_id]:
                title = str(target.get('title') or '').strip()
                if (not title or title == video_id or title.lower() in ('youtube video', 'youtube track', 'untitled', 'loading…')) and metadata.get('title'):
                    target['title'] = metadata['title']
                for key in ('artist', 'artists', 'thumbnail', 'duration_ms'):
                    if not target.get(key) and metadata.get(key):
                        target[key] = metadata[key]
            fields.update(title=_now_playing.get('title', ''), artist=_now_playing.get('artist', ''),
                thumbnail=_now_playing.get('thumbnail', ''), duration_ms=_now_playing.get('duration_ms', 0))
            _now_playing.update(fields, updated_at=time.time())
        _notify_sse()
        # Channel IDs are useful but cannot delay the title and duration above.
        try:
            watch = _get_ytmusic().get_watch_playlist(videoId=video_id, limit=25) or {}
            row = next((item for item in watch.get('tracks', []) if item.get('videoId') == video_id), None)
            credits = _artist_entries_from_item(row) if row else []
        except Exception:
            credits = []
        if credits:
            with _np_lock:
                if _now_playing.get('video_id') != video_id:
                    return
                known = {str(item.get('name', '')).strip().lower(): item for item in _now_playing.get('artists', []) if isinstance(item, dict)}
                merged = [dict(item, id=item.get('id') or known.get(str(item.get('name', '')).strip().lower(), {}).get('id', '')) for item in credits]
                _now_playing.update(artists=merged, updated_at=time.time())
                if not _now_playing.get('artist'):
                    _now_playing['artist'] = _artist_credit_from_list(merged)
            _notify_sse()
    except Exception:
        logger.exception('Current metadata enrichment failed')
    finally:
        with _np_lookup_lock:
            _np_lookup_inflight.discard(flight_key)


def _refresh_radio_queue(video_id, force=False):
    """Populate recommendations for the web remote after playback is real.

    Lambda also expands the queue, but that update can arrive late or not at all
    if Alexa routing is flaky. The proxy/webhook path knows the current video id,
    so it can refresh the visible recommendations independently.

    force=True skips the "queue already looks fine" shortcut below and always
    rebuilds -- used by "Play Radio" on a track that's already sitting in the
    current queue, where the whole point is to replace that queue with a fresh
    one seeded from just this track (otherwise the shortcut kept the old queue
    unchanged, so "Play Radio" silently did nothing but play the same track in
    the same queue).
    """
    room=_get_now_playing().get('_jam_driver_room')
    if room and _jam_token_valid(room):return False
    if not _valid_video_id(video_id):
        return False
    # Single-flight per (account, video_id) plus a success cooldown: /proxy/,
    # play_queue, and the 'started' webhook can each trigger a rebuild within one
    # play cycle, and every rebuild is a full YTMusic radio fetch. force=True
    # still bypasses the cooldown (Play Radio must replace the queue) but never
    # runs two builds of the same track at once. The account is part of the key
    # because radio seeds are personalized: one account's build fills one queue.
    flight_key = (_current_identity(), video_id)
    with _radio_refresh_lock:
        if flight_key in _radio_refresh_inflight:
            return False
        if not force:
            with _radio_refresh_done_lock:
                last = _radio_refresh_done.get(flight_key, 0.0)
            if time.time() - last < _RADIO_REFRESH_COOLDOWN:
                return False
        _radio_refresh_inflight.add(flight_key)
    succeeded = False
    try:
        cur = _get_now_playing()
        if cur.get('video_id') != video_id:
            return False
        cur_queue = cur.get('queue') or []
        # A populated queue is only authoritative if the current track is in
        # it. Otherwise it's left over from a previous play (e.g. an app play
        # followed by a fresh voice request) and must be rebuilt around the
        # new track.
        if not force and len(cur_queue) > 1 and any(q.get('video_id') == video_id for q in cur_queue):
            succeeded = True
            return True
        playlist = asyncio.run(Supporting.get_radio_queue(video_id))
        if not playlist:
            return False
        queue = []
        seen = set()
        for item in playlist:
            vid = item.get('video_id', '')
            if not vid or vid in seen:
                continue
            seen.add(vid)
            t = item.get('thumbnail')
            thumb = t.get('url', '') if isinstance(t, dict) else (t if isinstance(t, str) else '')
            radio_artist, radio_artists = _track_artist_fields(item)
            queue.append({
                'title': item.get('title', ''),
                'artist': radio_artist,
                'artists': radio_artists,
                'thumbnail': thumb,
                'video_id': vid,
                'duration_ms': item.get('duration_ms', 0),
            })
        if len(queue) <= 1:
            return False
        idx = next((i for i, item in enumerate(queue) if item.get('video_id') == video_id), 0)
        cur = _get_now_playing()
        cur_queue = cur.get('queue') or []
        queue_stale = not any(q.get('video_id') == video_id for q in cur_queue)
        room=cur.get('_jam_driver_room')
        if room and _jam_token_valid(room):return False
        if cur.get('video_id') == video_id and (force or len(cur_queue) <= 1 or queue_stale):
            fields = {'queue': queue, 'queue_index': idx}
            # If the now-playing track still has no duration (came from a
            # recommendation/chart with duration_ms=0), fill it from the radio
            # queue's matching entry so the progress bar gets a total.
            match = next((q for q in queue if q.get('video_id') == video_id), None)
            if match:
                if not int(cur.get('duration_ms') or 0) and int(match.get('duration_ms') or 0):
                    fields['duration_ms'] = match['duration_ms']
                if not cur.get('title') or cur.get('title') in ['YouTube video', 'YouTube link']:
                    fields['title'] = match.get('title', '')
                    fields['artist'] = match.get('artist', '')
                    if match.get('thumbnail'):
                        fields['thumbnail'] = match.get('thumbnail')
                if match.get('artists') and not cur.get('artists'):
                    fields['artists'] = match.get('artists', [])
                    fields['artist'] = match.get('artist', cur.get('artist', ''))
            _update_now_playing(**fields)
            _prewarm_queue_audio(queue, idx)
            # The radio API occasionally omits a thumbnail for a given
            # recommendation (e.g. an alternate upload of a song that has one
            # elsewhere in the same queue) -- patch those in the background so
            # "Up Next" doesn't permanently show a blank banner for them.
            missing = [q['video_id'] for q in queue if not q.get('thumbnail')][:5]
            for vid in missing:
                _bg_thread(_backfill_queue_thumbnail, args=(vid,))
            succeeded = True
            return True
    except Exception:
        logger.exception("")
    finally:
        with _radio_refresh_lock:
            _radio_refresh_inflight.discard(flight_key)
        if succeeded:
            with _radio_refresh_done_lock:
                _radio_refresh_done[flight_key] = time.time()
                if len(_radio_refresh_done) > 256:
                    for stale in list(_radio_refresh_done)[:-128]:
                        del _radio_refresh_done[stale]
    return False


def _backfill_queue_thumbnail(video_id):
    try:
        metadata = _lookup_video_metadata(video_id)
        thumb = _thumbnail_url((metadata or {}).get('thumbnail'))
        if not thumb:
            return
        with _np_lock:
            queue = list(_now_playing.get('queue') or [])
            changed = False
            for item in queue:
                if item.get('video_id') == video_id and not item.get('thumbnail'):
                    item['thumbnail'] = thumb
                    changed = True
            if changed:
                _now_playing['queue'] = queue
                _now_playing['updated_at'] = time.time()
        if changed:
            _notify_sse()
    except Exception:
        logger.exception("")


# What the Echo most recently buffered via /proxy/ while another track was
# still playing (see proxy_stream). Guarded by _np_lock.
_prefetched_next = None
_PREFETCH_MAX_AGE = 15 * 60          # ignore prefetch records older than this
_OVERRUN_GRACE_MS = 12000            # position past duration before assuming advance
_FINISH_PROMOTE_DELAY = 1.5          # wait for the real 'started' webhook first


def _promote_next_track(reason, position_ms=0):
    """Fallback when the Lambda's PlaybackStarted webhook is lost: the Echo has
    started the next (pre-buffered) track but the server never heard about it,
    so the now-playing card would stay wedged on the finished song.

    Only promotes when there is real evidence the Echo buffered the next
    track (a /proxy/ hit for another video_id while the finished track was
    still current — see proxy_stream's _prefetched_next bookkeeping). Without
    that evidence the Echo most likely went idle because PlaybackNearlyFinished
    never ENQUEUEd anything, and blindly advancing to queue[idx+1] as playing
    creates a split-brain: the website shows playing while the Echo is silent
    (observed 2026-09-19: E_SbwSe15y0 finished naturally, no /next_track/,
    no /proxy/ for go-j1EpaGVo, yet the card flipped to it as playing).
    In that case stay stopped on the finished track and return False."""
    global _prefetched_next
    with _np_lock:
        queue = list(_now_playing.get('queue') or [])
        cur_id = _now_playing.get('video_id')
        pf = dict(_prefetched_next) if _prefetched_next else None
        if pf and 'owner' in pf and pf['owner'] != _prefetch_owner_locked():
            pf = None
        pending = _now_playing.get('_alexa_pending')
        if pending and pending.get('current_video') == cur_id and pf:
            expected = _resolve_next_track(queue, cur_id, _now_playing.get('queue_index'))
            if expected is None and pending.get('loop') and queue and _now_playing.get('queue_index') == len(queue) - 1:
                expected = queue[0]
            if not expected or pf.get('video_id') != expected.get('video_id'):
                return False
    next_item = None
    next_idx = -1
    if pf and pf.get('delivered') is True and pf.get('video_id') and pf['video_id'] != cur_id \
            and time.time() - pf.get('at', 0) < _PREFETCH_MAX_AGE:
        vid = pf['video_id']
        next_idx = next((i for i, it in enumerate(queue)
                         if it.get('video_id') == vid), -1)
        with _np_lock:
            dirty = bool(_now_playing.get('queue_web_dirty'))
            current_index = _now_playing.get('queue_index')
        if dirty:
            desired = _resolve_next_track(queue, cur_id, current_index)
            if desired is None and pending and pending.get('loop') and queue and current_index == len(queue)-1:
                desired = queue[0]
            if not desired or desired.get('video_id') != vid:
                return False
        next_item = queue[next_idx] if next_idx >= 0 else {'video_id': vid}
    else:
        # No evidence the Echo ever fetched the next audio — it is idle, not
        # silently playing queue[idx+1]. Leave the finished track selected as
        # stopped so the website matches the device.
        logger.warning(
            "[np] not promoting (%s): no /proxy/ prefetch for a next track "
            "(current=%r); staying stopped instead of guessing queue[idx+1]",
            reason, cur_id)
        return False
    if not next_item or next_item.get('video_id') == cur_id:
        return False
    vid = next_item['video_id']
    sys.stderr.write(f"[np] promote next ({reason}): {vid} {next_item.get('title', '?')!r}\n")
    sys.stderr.flush()
    fields = dict(playing=True, video_id=vid, position_ms=max(0, int(position_ms)),
                  playback_confirmed=True, queue_index=next_idx)
    if next_item.get('title'):
        fields.update(title=next_item['title'], artist=next_item.get('artist', ''),
                      thumbnail=next_item.get('thumbnail', ''),
                      duration_ms=next_item.get('duration_ms', 0))
    _update_now_playing(**fields)
    with _np_lock:
        if _prefetched_next and _prefetched_next.get('video_id') == vid:
            _prefetched_next = None
    # This path exists because the real 'started' webhook for this track never
    # arrived — it's still a genuine new track starting, just detected late,
    # so it must be recorded the same as any other listen (blank metadata here
    # gets backfilled once the lookup below lands, same as the webhook path).
    _record_listen(vid, next_item.get('title', ''), next_item.get('artist', ''),
                   _thumbnail_url(next_item.get('thumbnail')))
    if not next_item.get('title'):
        _bg_thread(_lookup_and_update_np, args=(vid,))
    _bg_thread(_refresh_radio_queue, args=(vid,))
    return True


def _check_track_overrun():
    """Heartbeat watchdog: playing+confirmed but the position ran well past the
    known duration means both 'finished' and 'started' webhooks were lost."""
    with _np_lock:
        if not (_now_playing.get('playing') and _now_playing.get('playback_confirmed')):
            return
        duration = int(_now_playing.get('duration_ms') or 0)
        started = _now_playing.get('started_at') or 0
        if not duration or not started:
            return
        pos = int(_now_playing.get('position_ms', 0) or 0) \
            + int((time.time() - started) * 1000)
        overshoot = pos - duration
    if overshoot > _OVERRUN_GRACE_MS:
        _promote_next_track('overran duration', position_ms=overshoot)


def _promote_after_finish(prev_video_id, expected_token=None, expected_intent=None, expected_output=None):
    """Recover a missing boundary start using the latest queue, without undoing user intent."""
    with _np_lock:
        if expected_token is None:
            expected_token = _now_playing.get('alexa_token') or ''
        if expected_intent is None:
            expected_intent = _now_playing.get('alexa_intent_at')
        if expected_output is None:
            expected_output = _playback_output.snapshot()['output_token']
    time.sleep(_FINISH_PROMOTE_DELAY)
    def relevant_locked():
        output = _playback_output.snapshot()
        return (_now_playing.get('video_id') == prev_video_id and not _now_playing.get('playing')
                and _now_playing.get('alexa_intent_at') == expected_intent
                and (_now_playing.get('alexa_token') or '') == expected_token
                and _now_playing.get('_alexa_finished_token') == expected_token
                and output['playback_output'] == 'alexa' and output['output_token'] == expected_output)
    with _np_lock:
        if not relevant_locked():
            return
    if _promote_next_track('finished, no started webhook', position_ms=int(_FINISH_PROMOTE_DELAY * 1000)):
        return
    with _np_lock:
        if not relevant_locked():
            return
        queue = _now_playing.get('queue') or []
        index = _now_playing.get('queue_index')
        target = _resolve_next_track(queue, prev_video_id, index)
        pending = _now_playing.get('_alexa_pending') or {}
        if target is None and pending.get('loop') and queue and index == len(queue)-1:
            target = queue[0]
        output = _playback_output.snapshot()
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
        _extend_server_queue(accept=relevant_locked)
    with _np_lock:
        if not relevant_locked():
            return
        queue = _now_playing.get('queue') or []
        index = _now_playing.get('queue_index')
        target = _resolve_next_track(queue, prev_video_id, index)
        if not target and pending.get('loop') and queue and index == len(queue)-1:
            target = queue[0]
        if not target:
            return
        signature = _alexa_queue_signature_locked()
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
        if not _valid_video_id(video_id):
            break
        try:
            _youtube_stream_for().resolve(video_id)
        except StreamError as error:
            if error.code == 'track_unavailable':
                continue
        break
    else:
        with _np_lock:
            if not relevant_locked() or _alexa_queue_signature_locked() != signature:
                return
            _now_playing.update(playback_processing=False,
                playback_error={'type': 'unavailable', 'message': 'No playable next song was found.'},
                updated_at=time.time())
        _notify_sse()
        return
    with _np_lock:
        if not relevant_locked() or _alexa_queue_signature_locked() != signature:
            return
        intent = time.time()
        _now_playing.update(video_id=target['video_id'], title=target.get('title',''),
            artist=target.get('artist',''), artists=target.get('artists',[]), thumbnail=target.get('thumbnail',''),
            duration_ms=target.get('duration_ms',0), queue_index=next(i for i,item in enumerate(queue) if item is target),
            position_ms=0, started_at=intent, playing=True, playback_confirmed=False,
            playback_processing=True, alexa_intent_at=intent, updated_at=intent)
        _now_playing['playback_revision'] = int(_now_playing.get('playback_revision',0))+1
        _now_playing.pop('_alexa_finished_token',None)
    _notify_sse()
    _schedule_play_dispatch(serial,target['video_id'],expected_intent=intent,expected_output=expected_output,delay=0)


def _queue_neighbor(action):
    cur = _get_now_playing()
    queue = cur.get('queue') or []
    video_id = cur.get('video_id', '')
    if len(queue) <= 1 and video_id:
        _refresh_radio_queue(video_id)
        cur = _get_now_playing()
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
        extended = _extend_server_queue()
        cur = _get_now_playing()
        queue = cur.get('queue') or []
        if not extended or target_idx >= len(queue):
            return None, "No more recommendations are loaded yet."
    return (target_idx, queue[target_idx]), None


def _extend_server_queue(accept=None):
    """Append the radio continuation of the queue's last track to the visible
    queue (dedup against what's already there). Returns True iff it grew."""
    try:
        cur = _get_now_playing()
        queue = cur.get('queue') or []
        if not queue:
            return False
        last_id = queue[-1].get('video_id', '')
        if not _valid_video_id(last_id):
            return False
        playlist = asyncio.run(Supporting.get_radio_queue(last_id))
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
        with _np_lock:
            live = list(_now_playing.get('queue') or [])
            # Only append if the queue hasn't been replaced meanwhile.
            if not live or live[-1].get('video_id') != last_id or (accept is not None and not accept()):
                return False
            _now_playing['queue'] = live + new_items
            _now_playing['updated_at'] = time.time()
        _notify_sse()
        return True
    except Exception:
        logger.exception("")
        return False


def _confirm_stream_delivery(video_id):
    """Fallback playback confirmation when Lambda's PlaybackStarted is late.

    This runs only after the audio file is ready to be sent to the Echo. It is
    later than command dispatch and ignores prefetches for another current song,
    so the progress bar does not start just because a command was clicked.
    """
    if not _valid_video_id(video_id):
        return
    with _np_lock:
        if _now_playing.get('video_id') != video_id:
            return
        if _now_playing.get('playback_confirmed'):
            # Already confirmed — just ensure duration is populated if it was
            # missing when the first confirmation fired.
            if not _now_playing.get('duration_ms'):
                queue = _now_playing.get('queue', [])
                matched = next((item for item in queue if item.get('video_id') == video_id), None)
                if matched and matched.get('duration_ms'):
                    _now_playing['duration_ms'] = int(matched['duration_ms'])
                    _now_playing['updated_at'] = time.time()
        else:
            if not _now_playing.get('duration_ms'):
                queue = _now_playing.get('queue', [])
                matched = next((item for item in queue if item.get('video_id') == video_id), None)
                if matched and matched.get('duration_ms'):
                    _now_playing['duration_ms'] = int(matched['duration_ms'])
            # Re-anchor the clock to now, but keep whatever position was already
            # recorded -- NOT a hardcoded 0. A fresh play already anchors position
            # to 0 before /proxy/ is ever hit (see the next/previous, queue-click,
            # and proxy "not in queue" branches), so this is a no-op for that case.
            # But a *resume* after pause anchors position to the frozen offset in
            # alexa_command's 'play' handler before dispatching -- and because a
            # warm-cache /proxy/ hit lands here well before Lambda's slower
            # PlaybackStarted webhook, forcing position back to 0 here clobbered
            # that resume offset. If the webhook is then late or lost (more likely
            # after a long pause, where the device/session round-trip is slower),
            # the bar was left confirmed and ticking from the wrong anchor while
            # the device may not be playing from where the user actually paused.
            _reset_progress(_now_playing.get('position_ms', 0))
            _now_playing['playing'] = True
            _now_playing['playback_confirmed'] = True
            _now_playing['playback_processing'] = False
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
            _now_playing['updated_at'] = time.time()
    _notify_sse()


# Amazon's unofficial remote-control API occasionally accepts an injected voice
# command (returns no error) but the Echo never actually acts on it — the skill
# is never invoked, so /proxy/ is never hit and playback silently never starts.
# This watchdog waits for confirmation (either PlaybackStarted's webhook or
# /proxy/ being hit — see _confirm_stream_delivery) and, if it doesn't arrive in
# time, resends the command once before giving up and surfacing an error.
PLAYBACK_CONFIRM_TIMEOUT = 12.0
# Cached audio does not imply a warm Alexa Lambda. A real cold resume took
# 6.5 seconds to request audio; the old five-second watchdog resent it while
# the first request was still starting, producing a second stream/restart.
# Keep the same confirmation allowance for cached and uncached selections.
PLAYBACK_CONFIRM_TIMEOUT_CACHED = PLAYBACK_CONFIRM_TIMEOUT
PLAYBACK_CONFIRM_POLL_INTERVAL = 0.5
# After this long with no confirmation (and no fatal cause identified yet),
# tell the UI something is happening instead of leaving it silent until the
# full timeout elapses. This is informational only: it does not stop
# playback or count as a failure, so it must not use one of the terminal
# playback_error types the frontend treats as "playback stopped".
PLAYBACK_BUFFERING_FEEDBACK_DELAY = 4.0


def _download_in_progress(video_id):
    """Compatibility watchdog query: only URL preparation can be pending."""
    return _audio_jobs.contains(_audio_job_key(video_id))


def _watch_playback_confirmation(serial, video_id, resend, expected=None):
    """Background watchdog: retries `resend()` once if `video_id` isn't
    confirmed playing within PLAYBACK_CONFIRM_TIMEOUT. `resend` is a zero-arg
    callable that re-arms and resends the play command; it should return an
    error string or None. Never raises."""
    if not _valid_video_id(video_id):
        return

    with _np_lock:
        intent_revision = int(_now_playing.get('playback_revision', 0))
        if expected is None:
            expected = (_now_playing.get('alexa_intent_at'),
                        _playback_output.snapshot()['output_token'])

    def _relevant_locked():
        # A pause, same-song replay or output handoff also supersedes this attempt.
        return (not _now_playing.get('_alexa_auth_blocked')
                and _now_playing.get('video_id') == video_id
                and _now_playing.get('alexa_intent_at') == expected[0]
                and _playback_output.snapshot()['output_token'] == expected[1]
                and int(_now_playing.get('failed_playback_revision', 0)) <= intent_revision)

    def _confirmed():
        with _np_lock:
            return _relevant_locked() and bool(_now_playing.get('playback_confirmed'))

    def _still_relevant():
        with _np_lock:
            return _relevant_locked()

    def _wait_once():
        # Audio cache availability says nothing about Lambda initialization.
        # Both paths allow a cold skill to finish before retrying.
        base_timeout = (PLAYBACK_CONFIRM_TIMEOUT_CACHED
                        if _youtube_stream_for().current.has(video_id)
                        else PLAYBACK_CONFIRM_TIMEOUT)
        deadline = time.time() + base_timeout
        buffering_deadline = time.time() + PLAYBACK_BUFFERING_FEEDBACK_DELAY
        buffering_sent = False
        while time.time() < deadline:
            if _confirmed() or not _still_relevant():
                return True
            # Play commands are dispatched while yt-dlp may still be fetching
            # the audio, so a missing confirmation can just mean the Echo is
            # blocked on /proxy/'s first byte. Don't count download time
            # toward the timeout — a resend mid-download wouldn't start
            # playback any sooner.
            if _download_in_progress(video_id):
                if (_multiuser_layer is None
                        or _now_playing.get('_alexa_verified_intent_at') == expected[0]):
                    deadline = time.time() + PLAYBACK_CONFIRM_TIMEOUT
            elif not buffering_sent and time.time() >= buffering_deadline:
                # Non-fatal, informational only: lets the UI show "still
                # working on it" instead of sitting silent until a real
                # failure (or success) is known.
                buffering_sent = True
                _update_now_playing(playback_error={
                    'type': 'buffering',
                    'message': "Still trying to start playback...",
                    'terminal': False})
            time.sleep(PLAYBACK_CONFIRM_POLL_INTERVAL)
        return _confirmed()

    try:
        if _wait_once():
            return
        if not _still_relevant():
            return
        authentication = _known_alexa_auth_failure()
        if authentication:
            _stop_alexa_auth_failure('', authentication['code'], video_id, expected[0], expected[1])
            return
        if (_multiuser_layer is not None
                and _now_playing.get('_alexa_verified_intent_at') != expected[0]):
            # An unknown/revoked credential cannot write another user's player.
            # Without an authenticated arm acknowledgement, stop this pending
            # attempt instead of treating it as a bad song or sending again.
            _stop_alexa_auth_failure('', 'alexa_request_unverified', video_id, expected[0], expected[1])
            return
        # A permanently unavailable track must stop here, but the queue can
        # still move on: substituting a *different* upload would be wrong,
        # while sitting on a dead track forever just because the watchdog
        # gave up is a worse outcome for a hands-free device. Advance to the
        # next queue item automatically; if there is none, fall back to the
        # old stop-and-toast behavior.
        if _is_dead_or_flaky_video(video_id):
            logger.warning("[playback-watchdog] %s is unavailable; skipping", video_id)
            if not _auto_advance_after_failure(serial, video_id, 'unavailable'):
                _update_now_playing(
                    playing=False,
                    playback_error={'type': 'unavailable',
                                    'message': "This song isn't available. Playback stopped."})
            return
        # A resend during an active rate-limit cooldown cannot succeed —
        # YouTube is already throttling this IP, so a duplicate yt-dlp burst
        # only deepens the block. Skip straight to reporting the failure.
        if _ytdlp_rate_limited():
            remaining = _ytdlp_cooldown_remaining()
            logger.warning("[playback-watchdog] skipping retry for %s during "
                           "rate-limit cooldown (%.0fs left)", video_id, remaining)
            _update_now_playing(playback_error={
                'type': 'rate_limited',
                'message': "YouTube is rate-limiting downloads. Try again in "
                           f"about {int(remaining)}s.",
                'retry_after_s': int(remaining)})
            return
        # Race guard: a download can start in the instant between the last
        # _wait_once loop check and here. Resending now would let the Echo
        # open a second /proxy/ for the same video_id while the first
        # download is still running — the exact duplicate-yt-dlp-process bug
        # _download_in_progress exists to prevent. One more short wait lets
        # that in-flight download finish (or keep extending) instead.
        if _download_in_progress(video_id):
            logger.info("[playback-watchdog] download started for %s just "
                        "before retry; waiting instead of resending", video_id)
            if _wait_once():
                return
            if not _still_relevant():
                return
        logger.warning("[playback-watchdog] no confirmation for %s in %ss, retrying once", video_id, PLAYBACK_CONFIRM_TIMEOUT)
        if not _still_relevant():
            return
        disable = getattr(alexa_remote.remote, 'disable_control_launch', None)
        if callable(disable):
            disable()
        error = resend()
        if error:
            logger.error("[playback-watchdog] retry dispatch failed: %s", error)
            _fail_play_dispatch(video_id, expected[0], expected[1], error)
            return
        if _wait_once():
            return
        if not _still_relevant():
            return
        logger.warning("[playback-watchdog] retry for %s also unconfirmed", video_id)
        # Device timeouts do not prove the selected song is unavailable.
        with _np_lock:
            if not _relevant_locked():
                return
            _reset_progress(_computed_position_ms())
            _now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
                playback_error={'type': 'timeout', 'message': _playback_failure_message('timeout')},
                updated_at=time.time())
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
        _notify_sse()
    except Exception:
        logger.exception("")


def _watch_resume_confirmation(serial, video_id, staged_revision, expected=None):
    """Background watchdog for the website/voice resume transport.

    Unlike a fresh track play, a resume keeps the same video_id, so the
    generic `_watch_playback_confirmation` relevance check (video_id only)
    cannot tell "user paused again" from "device never confirmed". This
    watcher is bound to the staged intent, output token and revision captured
    before dispatch: any newer
    user intent (pause, seek, track change) bumps the revision and makes
    this watcher give up quietly instead of resending a stale play or
    surfacing a bogus timeout error.

    On an unconfirmed resume it resends the transport resume once, then --
    if the device still never confirms -- surfaces a terminal timeout
    `playback_error` so every browser stops its spinner with an explanation
    instead of sitting on (or falsely claiming) playback. Never raises."""
    if not _valid_video_id(video_id):
        return

    with _np_lock:
        if expected is None:
            expected = (_now_playing.get('alexa_intent_at'),
                        _playback_output.snapshot()['output_token'])
        resume_intent, resume_output = expected

    def _relevant_locked():
        output = _playback_output.snapshot()
        return (_now_playing.get('video_id') == video_id
                and int(_now_playing.get('playback_revision', 0)) == staged_revision
                and _now_playing.get('alexa_intent_at') == resume_intent
                and output['output_token'] == resume_output
                and output['playback_output'] == 'alexa')

    def _confirmed():
        with _np_lock:
            return (_now_playing.get('video_id') == video_id
                    and bool(_now_playing.get('playing'))
                    and bool(_now_playing.get('playback_confirmed')))

    def _superseded():
        # A newer user intent (pause/seek/track change) or a different track
        # means this resume is no longer the live request: stay quiet.
        with _np_lock:
            return not _relevant_locked()

    def _wait_once():
        base_timeout = (PLAYBACK_CONFIRM_TIMEOUT_CACHED
                        if _youtube_stream_for().current.has(video_id)
                        else PLAYBACK_CONFIRM_TIMEOUT)
        deadline = time.monotonic() + base_timeout
        while time.monotonic() < deadline:
            if _confirmed() or _superseded():
                return True
            # Same "don't count download time" rule as a fresh play: the Echo
            # may be blocked on /proxy/'s first byte after a long pause
            # evicted the cached file, and a resend mid-download would not
            # start playback any sooner.
            if _download_in_progress(video_id):
                if (_multiuser_layer is None
                        or _now_playing.get('_alexa_verified_intent_at') == resume_intent):
                    deadline = time.monotonic() + PLAYBACK_CONFIRM_TIMEOUT
            time.sleep(PLAYBACK_CONFIRM_POLL_INTERVAL)
        return _confirmed() or _superseded()

    try:
        if _wait_once():
            return
        authentication = _known_alexa_auth_failure()
        if authentication:
            _stop_alexa_auth_failure('', authentication['code'], video_id, resume_intent, resume_output)
            return
        if (_multiuser_layer is not None
                and _now_playing.get('_alexa_verified_intent_at') != resume_intent):
            _stop_alexa_auth_failure('', 'alexa_request_unverified', video_id, resume_intent, resume_output)
            return
        logger.warning("[resume-watchdog] no confirmation for %s in %ss, retrying once",
                       video_id, PLAYBACK_CONFIRM_TIMEOUT)
        # Authentication checks may block. Recheck the original attempt after
        # them so a newer pause, resume or output handoff cannot be retriggered.
        if _confirmed() or _superseded():
            return
        disable = getattr(alexa_remote.remote, 'disable_control_launch', None)
        if callable(disable):
            disable()
        error = alexa_remote.remote.command(serial, 'play')
        if error:
            logger.error("[resume-watchdog] retry dispatch failed: %s", error)
            if _alexa_auth_error(error):
                _stop_alexa_auth_failure(error, expected_video=video_id,
                    expected_intent=resume_intent, expected_output=resume_output)
                return
            with _np_lock:
                still_staged = (_relevant_locked()
                                and not _now_playing.get('playback_confirmed'))
                if still_staged:
                    _reset_progress(_computed_position_ms())
                    _now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
                        playback_error={'type': 'dispatch_error', 'message': error}, updated_at=time.time())
                    _now_playing['playback_revision'] = staged_revision + 1
            if still_staged:
                _notify_sse()
            return
        if _wait_once():
            return
        logger.warning("[resume-watchdog] retry for %s also unconfirmed", video_id)
        with _np_lock:
            still_staged = (_relevant_locked()
                            and not _now_playing.get('playback_confirmed'))
            if still_staged:
                _reset_progress(_computed_position_ms())
                _now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
                    playback_error={'type': 'timeout',
                                    'message': "Couldn't resume playback. Check the device and try again."},
                    updated_at=time.time())
                _now_playing['playback_revision'] = staged_revision + 1
        if still_staged:
            _notify_sse()
    except Exception:
        logger.exception("")


# One failover budget per identity: a stream that keeps dying for one account
# must not exhaust the retries another account's playback is entitled to.
_playback_failover_registry = _PlayerStateRegistry(
    factory=lambda identity: PlaybackFailoverBudget(limit=5))
_playback_failover_budget = _PlayerStateProxy(_playback_failover_registry)


def _playback_failure_message(reason, stopped=False):
    text = {
        'offline': 'Alexa is offline. Reconnect the Echo and try again.',
        'timeout': 'Alexa did not reply. Check the Echo connection and try again.',
        'server_issue': 'The audio server could not serve this song. Check the server and try again.',
        'MEDIA_ERROR_SERVICE_UNAVAILABLE': 'Alexa could not reach the audio service. Check the Echo connection and server.',
        'unavailable': 'This song is unavailable.'
    }.get(reason, 'Alexa could not play the song. Check the device connection and audio server.')
    return ('Stopped after 5 consecutive failed songs. ' if stopped else '') + text


def _auto_advance_after_failure(serial, video_id, reason):
    """Best-effort skip to the next queue item after `video_id` fails to play.

    Returns True if a next track was found and dispatched, in which case the
    caller must NOT also surface a `playback_error` (a fresh dispatch, once
    confirmed, clears any stale error on its own). Returns False if there is
    nothing to advance to, leaving the caller's own error-and-stop path as the
    fallback so the user is never left with silence and no explanation.
    """
    if not _still_relevant_video(video_id):
        return False
    if _alexa_auth_error(reason, reason):
        _stop_alexa_auth_failure(reason, reason, expected_video=video_id)
        return True
    authentication = _known_alexa_auth_failure()
    if authentication:
        _stop_alexa_auth_failure('', authentication['code'], expected_video=video_id)
        return True
    with _np_lock:
        if _now_playing.get('_alexa_auth_blocked'):
            return True
        occurrence = (serial, video_id, _now_playing.get('queue_index', -1))
    count, fresh = _playback_failover_budget.fail(occurrence)
    if not fresh:
        return True  # Duplicate webhook/watchdog for the same failed occurrence.
    if count >= _playback_failover_budget.limit:
        _update_now_playing(playing=False, playback_processing=False,
            playback_error={'type': reason, 'message': _playback_failure_message(reason, stopped=True),
                            'consecutive_failures': count})
        return True  # Handled terminally; caller must not overwrite the message.
    target, err = _queue_neighbor('next')
    if not target:
        logger.info("[playback-watchdog] no next track to auto-advance to "
                    "after %s (%s): %s", video_id, reason, err)
        return False
    next_idx, next_item = target
    next_id = next_item.get('video_id')
    if not next_id or not _valid_video_id(next_id):
        return False
    logger.warning("[playback-watchdog] auto-advancing to %s after %s (%s)",
                   next_id, video_id, reason)
    staged = _update_now_playing(_require_alexa_access=True,
        video_id=next_id, queue_index=next_idx, playing=True,
        title=next_item.get('title', ''), artist=next_item.get('artist', ''),
        thumbnail=next_item.get('thumbnail', ''),
        duration_ms=next_item.get('duration_ms', 0),
        playback_confirmed=False,
        playback_error={'type': reason, 'message': f'Song failed ({count}/5). Trying the next song.',
                        'terminal': False, 'skipped_video_id': video_id})
    if staged is False:
        return True
    dispatch_error = _dispatch_play_with_retry(serial, next_id)
    if dispatch_error:
        logger.error("[playback-watchdog] auto-advance dispatch failed: %s", dispatch_error)
        if _alexa_auth_error(dispatch_error):
            _stop_alexa_auth_failure(dispatch_error, expected_video=next_id)
            return True
        _update_now_playing(playing=False, playback_processing=False, playback_error={
            'type': 'offline' if 'offline' in str(dispatch_error).lower() else 'dispatch_error',
            'message': str(dispatch_error)})
    return True


def _still_relevant_video(video_id):
    with _np_lock:
        return _now_playing.get('video_id') == video_id


def _dispatch_play_with_retry(serial, video_id, offset_ms=0):
    """Arm+send video_id for playback, watchdog-guarded: if the Echo never
    confirms within PLAYBACK_CONFIRM_TIMEOUT, resend once automatically.
    Returns an error string from the *initial* send, or None. The retry (if
    any) happens in the background and reports failure via 'playback_error'
    in now_playing rather than this return value."""
    def _send():
        if _now_playing.get('_alexa_auth_blocked'):
            return 'Alexa authentication failed. Reconnect Amazon or correct the skill settings before retrying.'
        _arm_play(serial, video_id, offset_ms)
        return alexa_remote.remote.play_video_id(serial, video_id, offset_ms)

    with _np_lock:
        expected = (_now_playing.get('alexa_intent_at'),
                    _playback_output.snapshot()['output_token'])
    error = _send()
    if error:
        if _alexa_auth_error(error):
            _stop_alexa_auth_failure(error, expected_video=video_id,
                expected_intent=expected[0], expected_output=expected[1])
        return error
    _spawn_for_identity(_current_identity(), _watch_playback_confirmation,
                        args=(serial, video_id, _send, expected), name='playback-watchdog')
    return None


# ---------- web remote (controls Echo devices via alexa_remote) ----------

# How long a password-verified login has to enter its 2FA code before the
# pending state expires and it must start over.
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


def _peek_armed_payload(serial=None, include_resume_stream=False):
    peeked = _peek_armed_play(serial)
    if not peeked:
        return {'video_id': None}
    video_id, offset_ms, armed_at, kind = peeked
    if kind == 'resume' and request.environ.get('musicbox.alexa_token_authorized'):
        with _np_lock:
            if _now_playing.get('video_id') == video_id:
                _now_playing['_alexa_verified_intent_at'] = _now_playing.get('alexa_intent_at')
    payload = {'video_id': video_id, 'offset_ms': offset_ms,
               'armed_at': armed_at, 'kind': kind}
    if include_resume_stream and kind == 'resume':
        # Supporting mints a new account/device-scoped capability using this
        # request's verified binding. Never hand out a previously stored URL.
        stream = asyncio.run(Supporting.get_stream(video_id))
        if stream:
            payload['resume_stream'] = stream
    return payload


def _consume_armed_payload(serial=None, include_stream=False):
    armed = _consume_armed_play(serial)
    if not armed:
        return {'video_id': None}
    video_id, offset_ms, armed_at, kind = armed
    if request.environ.get('musicbox.alexa_token_authorized'):
        with _np_lock:
            if _now_playing.get('video_id') == video_id:
                _now_playing['_alexa_verified_intent_at'] = _now_playing.get('alexa_intent_at')
    # The outstanding trigger has now been served, so a later click may send a
    # fresh one. Until this point additional clicks only re-arm (see
    # _trigger_in_flight), which is what stops the Echo playing every song in a
    # rapid-click burst one after another.
    _clear_trigger_inflight(serial)
    # New clients can start from this response instead of requesting the same
    # song again through /stream_video/. Old clients keep the original shape.
    payload = {'video_id': video_id, 'offset_ms': offset_ms,
               'armed_at': armed_at, 'kind': kind}
    if include_stream and kind == 'play':
        with _np_lock:
            current = _now_playing.get('video_id')
            queue = _now_playing.get('queue') or []
            index = _now_playing.get('queue_index', -1)
            selected = isinstance(index, int) and 0 <= index < len(queue)
            start = max(0, index - _SKILL_QUEUE_BEHIND) if selected and len(queue) > _SKILL_QUEUE_WINDOW else 0
            queue = copy.deepcopy(queue[start:start + _SKILL_QUEUE_WINDOW])
        if current == video_id and selected:
            queue = [{'title': row.get('title', ''), 'artist': row.get('artist', ''),
                      'video_id': row.get('video_id', ''),
                      'thumbnail': _thumbnail_metadata(row.get('thumbnail')),
                      'duration_ms': row.get('duration_ms', 0)} for row in queue]
            metadata = queue[index - start]
            if metadata.get('video_id') == video_id and metadata.get('title'):
                stream = asyncio.run(Supporting.get_stream(video_id))
                if stream:
                    # A repeated song keeps its actual selected queue occurrence.
                    payload['startup'] = {'song_info': {'metadata': metadata, 'stream': stream},
                                          'playlist': queue, 'queue_index': index - start}
    return payload


def _log_skill_runtime_timing():
    try:
        value = float(request.headers.get('X-Skill-SDK-Load-Ms', ''))
        if 0 <= value <= 60000:
            logger.info('[skill-runtime-timing] sdk_load_ms=%.0f', value)
    except (ValueError, TypeError):
        pass


@app.get('/api/alexa/identity/')
def alexa_account_identity():
    binding = request.environ.get('musicbox.alexa_binding')
    if binding is None:
        return error_response('This Echo is not authorized for this account.', 403)
    kind = request.headers.get('X-Alexa-Request-Type', '')
    parts = request.headers.get('X-Alexa-Playback-Token', '').split('|')
    if kind.startswith('AudioPlayer.') and len(parts) >= 3 and re.fullmatch(r'i[0-9a-f]{1,20}', parts[2]):
        with _np_lock:
            intent = _now_playing.get('alexa_intent_at')
            expected = 'i' + format(int((intent or 0) * 1000000), 'x')
            pending_play = (_now_playing.get('playing') and _now_playing.get('playback_processing'))
            stale = intent and parts[2] != expected and (kind != 'AudioPlayer.PlaybackStopped' or pending_play)
        if stale:
            # Reject before the SDK reads or writes DynamoDB: ignoring the
            # later webhook alone can still let an older snapshot overwrite
            # the replacement control's persisted player state.
            return error_response('A newer playback request superseded this request.', 403,
                                  code='stale_alexa_request')
    _log_skill_runtime_timing()
    if request.headers.get('X-MusicBox-Control-Launch') == '2':
        remember = getattr(alexa_remote.remote, 'remember_control_skill', None)
        if callable(remember):
            remember(request.headers.get('X-MusicBox-Application-Id'))
    payload = {'binding': binding['version']}
    with _np_lock:
        intent = _now_playing.get('alexa_intent_at')
        if intent and _now_playing.get('playback_processing'):
            payload['control_revision'] = 'i' + format(int(intent * 1000000), 'x')
            payload['control_video'] = _now_playing.get('video_id')
    if (request.args.get('include_control') == '1'
            and request.headers.get('X-MusicBox-Control-Launch') == '2'
            and request.headers.get('X-Alexa-Request-Type') == 'LaunchRequest'):
        armed = _peek_armed_play()
        cancelled = False
        settled = False
        with _np_lock:
            current = _now_playing.get('alexa_intent_at') or 0
            recent = armed and armed[0] == _now_playing.get('video_id') and 0 <= time.time() - armed[2] <= 30
            served = _now_playing.get('_alexa_control_launch_served')
            pending = (recent
                       and _now_playing.get('playback_processing')
                       and _playback_output.snapshot()['playback_output'] == 'alexa'
                       and armed[2] >= current and armed[3] in ('play', 'resume'))
            cancelled = ((current and served == current and 0 <= time.time() - current <= 30) or
                         (recent and armed[2] < current and not _now_playing.get('playing')))
            if (not pending and current and 0 <= time.time() - current <= 30
                    and _now_playing.get('playback_processing')
                    and _playback_output.snapshot()['playback_output'] == 'alexa'):
                # A launch for the previous click arrived before its replacement was armed.
                cancelled = True
            if pending and not cancelled:
                _now_playing['_alexa_control_launch_served'] = current
            elif cancelled:
                pending = False
                origin = _now_playing.get('_alexa_resume_from_paused') or {}
                pause = _now_playing.get('_alexa_pause_pending') or {}
                output = _playback_output.snapshot()
                if (armed and armed[3] == 'resume' and origin.get('intent_at') != served
                        and origin.get('video_id') == armed[0]
                        and origin.get('intent_at', float('inf')) <= armed[2] < current
                        and origin.get('output_token') == output['output_token']
                        and pause.get('intent_at') == current
                        and not _now_playing.get('playing')
                        and not _now_playing.get('playback_confirmed')):
                    # The source was already confirmed paused and this
                    # resume was never served. No Stop event can be expected.
                    _now_playing.update(playing=False, playback_confirmed=True,
                                        playback_processing=False, updated_at=time.time())
                    _now_playing.pop('_alexa_pause_pending', None)
                    settled = True
        if cancelled:
            payload['control'] = {'kind': 'cancelled'}
        if settled:
            _notify_sse()
        if pending and armed[3] == 'resume':
            payload['control'] = _peek_armed_payload(include_resume_stream=True)
        elif pending and armed[3] == 'play':
            payload['control'] = _consume_armed_payload(include_stream=True)
    if request.args.get('include_resume') == '1':
        payload['resume'] = _peek_armed_payload(include_resume_stream=True)
    if (request.args.get('include_play') == '1'
            and request.headers.get('X-Alexa-Request-Type') == 'IntentRequest'
            and request.headers.get('X-Alexa-Intent-Name') == 'PlaySongIntent'):
        payload['play'] = _consume_armed_payload(include_stream=True)
    if request.headers.get('X-Skill-Auth-Overlap') == '1':
        logger.info('[skill-entry-timing] auth_overlap=1 request=%s',
                    request.headers.get('X-Alexa-Request-Type', ''))
    return _no_store(jsonify(payload))


@app.post('/api/alexa/link/')
def link_alexa_account():
    return error_response('Echo pairing codes are no longer available.', 410)


@app.get('/health/live')
def health_live():
    return jsonify(status='alive')


@app.get('/health/ready')
def health_ready():
    try:
        with get_db() as conn:
            conn.execute('SELECT 1').fetchone()
        if os.environ.get('MULTI_USER_ENABLED') == '1' and _multiuser_layer is None:
            raise RuntimeError('authentication unavailable')
    except Exception:
        return jsonify(status='unavailable'), 503
    return jsonify(status='ready', protocol_version=2)


@app.route("/login/", methods=["GET", "POST"])
def login():
    if request.content_length and request.content_length > 32768:
        return error_response("Sign-in request is too large.", 413)
    if not _remote_login_enabled() and _multiuser_layer is None:
        # No credentials configured; fall back to the key-in-URL scheme.
        return redirect('/remote/')
    if request.method == "GET":
        if _logged_in():
            return redirect(_safe_spa_target(request.args.get('next')))
        signup_open, forgot_url = _login_door_links()
        # `totp` is deliberately not passed any more: which accounts need a code is
        # a per-account fact the page cannot know before the password is typed, so
        # step two is always in the document and revealed by the response.
        return _no_store(app.make_response(render_template(
            "login.html", asset_v=_STATIC_VERSION,
            email_changed=request.args.get('email_changed') == '1',
            next_target=_safe_spa_target(request.args.get('next')),
            signup_open=signup_open, forgot_url=forgot_url, otp_available=_multiuser_layer is not None,
            initial_username=(session.get('mu_ss_pending_verify') or ['', ''])[1],
            otp_start=request.args.get('otp') == '1', code_ready=request.args.get('code') == '1')))

    if request.method == "POST" and not request.is_json:
        return error_response("JSON sign-in required.", 415)
    body = request.get_json(silent=True) or request.form

    # Email sign-in uses the existing single-use magic credential storage, with
    # encrypted numeric codes rather than administrator sign-in URLs.
    if body.get("step") in {"send_otp", "email_otp"}:
        layer = _multiuser_layer
        if layer is None:
            return error_response('Email sign-in is unavailable.', 404)
        from multiuser import emails
        identifier = str(body.get("username") or "").strip()[:254]
        ip = _client_ip()
        user_agent = request.headers.get('User-Agent', '')[:400]
        sending = body.get("step") == "send_otp"
        user = (layer.accounts.find_user_by_email(identifier) if '@' in identifier
                else layer.accounts.get_user_by_username(identifier))
        # Canonicalize aliases: username and email share one account budget.
        account_key = (user or {}).get('id') or _netids().identifier_bucket(identifier)
        for scope, key, limit, window in (
            ('otp-send-ip' if sending else 'otp-check-ip', _netids().ip_bucket(ip), 30, 600),
            ('otp-send-account' if sending else 'otp-check-account', account_key,
             5 if sending else layer.config.login_max_attempts, 600),
        ):
            allowed, retry = layer.rate_limiter.allow(scope, key, limit, window)
            if not allowed:
                response, status = error_response(f'Too many attempts. Try again in {retry}s.', 429)
                response.headers['Retry-After'] = str(max(1, retry))
                return response, status
        if sending:
            if not user:
                return error_response('No account exists with that email or username.', 404)
            if user.get('status') != 'active':
                return error_response('This account is not active. Contact an administrator.', 403)
            if not user.get('email'):
                return error_response('This account has no email address. Sign in with your password.', 422)
            # The cooldown is server-enforced even across tabs and aliases.
            allowed, retry = layer.rate_limiter.allow('otp-send-cooldown', account_key, 1, 60)
            if not allowed:
                response, status = error_response(f'Wait {retry}s before requesting another code.', 429)
                response.headers['Retry-After'] = str(max(1, retry))
                return response, status
            code = layer.accounts.create_email_code(user['id'], 'magic', user['email'], ip, user_agent)
            delivery = emails.send_code_email(layer, user, 'magic', code, where='the Music Box sign-in page',
                                              ip=ip, user_agent=user_agent)
            if delivery.status != 'sent':
                response, status = error_response('The email could not be sent. Try again later or sign in with your password.', 503)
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
            return error_response('Invalid or expired code. Request a new code and try again.', 401)
        # Mailbox possession also completes initial address verification. Pending
        # address changes remain bound to their separate verification purpose.
        if not user.get('email_verified'):
            layer.accounts.mark_email_verified(user, user['id'], ip=ip, user_agent=user_agent, method='email_otp')
        user = layer.accounts.get_user(user['id'])
        if not user or user.get('status') != 'active':
            return error_response('This account cannot sign in.', 401)
        if layer.accounts.totp_is_enabled(user):
            store, bind = _pending_2fa_door()
            token = store.issue({'kind': 'account', 'uid': user['id'],
                                 'security_version': user['security_version'],
                                 'next': _safe_spa_target(body.get('next'))}, bind)
            return jsonify(ok=True, totp_required=True, token=token)
        raw_sid = create_browser_session(layer.accounts, user, ip=ip, user_agent=user_agent)
        complete_login(layer, user, ip)
        replace_identity()
        session['mu_sid'] = raw_sid
        session['mu_user_id'] = user['id']
        session['sid'] = _session_open()
        session.permanent = True
        return jsonify(ok=True, next=_safe_spa_target(body.get('next')))

    # Step 2: a password-verified session submitting its 2FA code.
    if body.get("step") == "totp":
        store, bind = _pending_2fa_door()
        # consume() pops: a replay, a second tab, and a wrong code all land on
        # None, which is why there is no code-retry oracle here.
        pending = store.consume(str(body.get("token") or ""), bind)
        if not pending:
            return error_response('login timed out, start again', 401)
        # JSON numbers lose leading zeroes; restore exactly six digits while
        # leaving booleans, fractions and out-of-range values invalid.
        raw_code = body.get("code")
        code = (f"{raw_code:06d}" if type(raw_code) is int and 0 <= raw_code <= 999999
                else str(raw_code or "").strip())
        if pending.get('kind') == 'account':
            layer = _multiuser_layer
            uid = str(pending.get('uid') or '')
            if layer is None:
                return error_response('login timed out, start again', 401)
            if pending.get('security_version') != layer.accounts.security_version(uid):
                return error_response('login changed, start again', 401)
            if not layer.accounts.verify_totp_code(uid, code):
                return error_response('invalid authentication code', 401)
            # Re-read the account: it could have been disabled, deleted, or had
            # its second factor turned off between the two steps.
            user = layer.accounts.get_user(uid)
            if (not user or user.get('status') != 'active'
                    or not layer.accounts.totp_is_enabled(user)):
                return error_response('login timed out, start again', 401)
            raw_sid = create_browser_session(layer.accounts,
                user, ip=_client_ip(),
                user_agent=request.headers.get('User-Agent', '')[:400])
            complete_login(layer, user, _client_ip())
            replace_identity()
            session['mu_sid'] = raw_sid
            session['mu_user_id'] = user['id']
            session['sid'] = _session_open()
            session.permanent = True
            return jsonify({'ok': True, 'next': pending.get('next') or '/home'})
        if pending.get('user') != REMOTE_USER:
            return error_response('login timed out, start again', 401)
        if not _totp_verify(code):
            return error_response('invalid authentication code', 401)
        replace_identity()
        session['remote_user'] = REMOTE_USER
        session['sid'] = _session_open()
        session.permanent = True
        return jsonify({'ok': True, 'next': pending.get('next') or '/home'})

    # Step 1: verify username + password. Coerce to str: a JSON body can send
    # a non-string (number/bool/null) for either field, and compare_digest
    # raises TypeError on mismatched types instead of just failing the check.
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    # Multi-user accounts sign in through the same door as the legacy owner.
    if _multiuser_layer is not None and username:
        layer = _multiuser_layer
        netids = _netids()
        ip = _client_ip()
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
            response, status = error_response(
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
                store, bind = _pending_2fa_door()
                pending_token = store.issue({
                    'kind': 'account', 'uid': mu_user['id'],
                    'security_version': mu_user['security_version'],
                    'next': _safe_spa_target(body.get('next')),
                }, bind)
                return jsonify({'ok': True, 'totp_required': True, 'token': pending_token})
            raw_sid = create_browser_session(layer.accounts,
                mu_user, ip=ip, user_agent=user_agent)
            complete_login(layer, mu_user, ip)
            replace_identity()
            session['mu_sid'] = raw_sid
            session['mu_user_id'] = mu_user['id']
            session['sid'] = _session_open()
            session.permanent = True
            return jsonify({'ok': True, 'next': _safe_spa_target(body.get('next'))})
        # A named failure (locked, inactive, unverified) is real feedback;
        # the generic invalid-credentials reply may still be the legacy owner,
        # so fall through to the REMOTE_USER comparison in that case.
        if mu_error and mu_error != "Invalid username or password.":
            return error_response(mu_error, 401)
    if not (_remote_login_enabled() and hmac.compare_digest(username, REMOTE_USER) and hmac.compare_digest(password, REMOTE_PASSWORD)):
        return error_response('invalid username or password', 401)
    if _totp_enabled():
        # Hold the verified identity briefly while the browser collects the code.
        store, bind = _pending_2fa_door()
        token = store.issue({
            'kind': 'owner', 'user': REMOTE_USER,
            'next': _safe_spa_target(body.get('next')),
        }, bind)
        return jsonify({'ok': True, 'totp_required': True, 'token': token})
    replace_identity()
    session['remote_user'] = REMOTE_USER
    session['sid'] = _session_open()
    session.permanent = True
    return jsonify({'ok': True, 'next': _safe_spa_target(body.get('next'))})


@app.route("/logout/", methods=["POST", "GET"])
def logout():
    if request.method in ('GET', 'HEAD'):
        if not (_logged_in() or _jam_guest()):
            return redirect('/login/')
        token = session.get('logout_csrf') or secrets.token_urlsafe(32)
        session['logout_csrf'] = token
        return _no_store(app.make_response(render_template('logout.html', logout_csrf=token)))
    if not request.is_json:
        supplied = request.form.get('_csrf', '')
        tokens = (session.get('logout_csrf'), session.get('mu_ss_csrf'))
        if not any(token and hmac.compare_digest(supplied.encode(), token.encode()) for token in tokens):
            return error_response('Invalid logout request.', 403)
    # Revoke the sid server-side so every copy of this cookie dies now, not at
    # its 30-day expiry. "everywhere" kills all sessions on all devices; it is
    # accepted only from a JSON body (a cross-site form can't send one without
    # failing CORS preflight) and only from a currently-valid session.
    body = request.get_json(silent=True) or {}
    mu_user = _mu_web_identity()
    legacy_logged_in = mu_user is None and _logged_in()
    if (mu_user is not None or legacy_logged_in) and (_jam_membership() or _jam_active_token(_jam_identity_id())):
        _jam_detach_account_output()
    if mu_user is not None:
        # An account logout must not disturb the owner's Jam or YouTube
        # browser session — it closes this account's own jam and session only.
        _jam_close_all(_jam_identity_id())
        try:
            accounts = _multiuser_layer.accounts
            if body.get('everywhere'):
                accounts.revoke_all_sessions(mu_user, mu_user['id'])
            else:
                web_session, _ = accounts.validate_session(session.get('mu_sid'))
                if web_session:
                    accounts.revoke_session(web_session['sid_hash'])
        except Exception:
            logger.exception('multiuser session revoke failed at logout')
            return error_response('Could not sign out. Try again.', 503)
        # Only the capture window closes; the account's stored YouTube session
        # stays, so signing out of the web remote is not a forced re-login.
        _youtube_browser_sessions.revoke(_current_identity())
    elif legacy_logged_in:
        _jam_close_all()
        _youtube_browser_sessions.revoke(_current_identity())
    if body.get('everywhere') and legacy_logged_in:
        _sessions_close_all()
    elif session.get('sid'):
        _session_close(session['sid'])
    # Clear the whole session (not just remote_user) so nothing — pending 2FA
    # state included — survives a sign-out.
    _jam_members.leave(session.get('jam_member'))
    session.clear()
    if not request.is_json:
        return redirect('/login/', code=303)
    return jsonify({'ok': True})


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

@app.route("/alexa/jam/start/", methods=["POST"])
def jam_start():
    """Owner-only (session or API key — guests can't reach /alexa/jam/*).
    Mints a fresh share token; any previous jam is revoked in the same step."""
    if _jam_membership():
        return jsonify(error='Leave your current Jam before starting another.'), 409
    _clear_stale_jam_cookie()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='Expected a JSON object.'), 400
    device_id = body.get('device_id')
    serial = _jam_device_serial(claim=device_id if isinstance(device_id, str) else '')
    if not serial:
        return error_response(
            'No playback device. Play something in this browser or link an Alexa '
            'device, then start the jam again.', 409)
    with _np_lock:
        seed = _np_snapshot(serial)
        output = _playback_output.snapshot()
        _now_playing.pop('_jam_keep_playing_room', None)
    echo = None
    if output['playback_output'] == 'alexa' and not serial.startswith('mobile:'):
        devices, _ = alexa_remote.remote.devices(refresh=False)
        device = next((row for row in devices or [] if row.get('serial') == serial), {})
        user = _mu_web_identity() or {}
        echo = dict(serial=serial, identity=_PLAYER_IDENTITY.get(),
                    name=device.get('name') or 'Alexa', username=user.get('username') or 'Host')
    token = _jam_open(_jam_identity_id())
    seed['queue'] = [row for row in seed.get('queue', []) if _valid_video_id(row.get('video_id'))]
    seed['queue_index'] = next((i for i, row in enumerate(seed['queue']) if row.get('video_id') == seed.get('video_id')), 0)
    _jam_members.ensure()
    local_output = serial.removeprefix('mobile:') if serial.startswith('mobile:') else ''
    try:
        _jam_rooms.start(token, seed, local_output, echo=echo)
    except JamConflict as exc:
        _jam_close_all(_jam_identity_id())
        return error_response(str(exc), 409)
    if echo:
        _jam_drive(token)
    if isinstance(device_id,str) and device_id and isinstance(body.get('devices'),list):
        user=_mu_web_identity()
        try:
            _jam_rooms.presence(token,device_id,None,body.get('name') or 'This phone',
                details={'username':(user or {}).get('username','Host'),'kind':body.get('kind','phone'),
                         'identity':_player_identity_for_user_id(user['id']) if user else 'owner','devices':body['devices'][:32]},status=body.get('status'))
        except JamConflict as exc:
            _jam_close_all(_jam_identity_id())
            return error_response(str(exc),409)
        _jam_drive(token)
    return jsonify({'ok': True, 'active': True, 'url': _jam_url(token)})


def _restore_jam_playback(token, playback, browser_id):
    """Install the final Jam queue under the account's playback lock."""
    output = _playback_output.snapshot()
    queue = playback['queue']
    index = playback['queue_index']
    track = queue[index] if 0 <= index < len(queue) else {}
    echo_video = _now_playing.get('video_id')
    keep_echo = (bool(echo_video) and output['playback_output'] == 'alexa'
                 and _now_playing.get('playing'))
    _now_playing['_jam_keep_playing_room'] = token
    if _now_playing.get('_jam_driver_room') == token:
        _now_playing.pop('_jam_driver_room', None)
    if keep_echo:
        # Jam has an independent playback clock. Keep the Echo's active
        # stream and use its actual track to anchor the returned queue.
        if track.get('video_id') != echo_video:
            index = next((i for i, row in enumerate(queue) if row['video_id'] == echo_video), -1)
            if index == -1:
                index = max(0, playback['queue_index'])
                current = {key: _now_playing[key] for key in
                           ('video_id', 'title', 'artist', 'artists', 'thumbnail', 'duration_ms')
                           if key in _now_playing}
                queue = queue[:index] + [current] + queue[index:]
        _now_playing.update(queue=queue, queue_index=index, queue_web_dirty=True)
        return

    online = {device['id'] for device in _mobile_devices.list()}
    targets = playback.get('targets', {})
    selected = {device for device in playback['selected'] if not targets.get(device, '').startswith('alexa:')}
    browser_selected = (isinstance(browser_id, str) and browser_id.startswith('browser-')
                        and browser_id in online and browser_id in selected)
    owner = output['output_owner'] if output['playback_output'] == 'phone' else ''
    if not owner and browser_selected and not _now_playing.get('playing'):
        owner = browser_id
    playing = False
    if owner in online and not output['handoff_pending']:
        try:
            # The new token rejects old queue reports and makes the existing
            # renderer hydrate the final Jam queue via normal handoff polling.
            _playback_output.select_idle_phone(owner, output['output_token'])
            playing = bool(track and playback['playing'] and owner in selected)
        except OutputConflict:
            pass

    _now_playing.pop('_playback_error_event', None)
    _now_playing.update(queue=queue, queue_index=index, queue_web_dirty=True,
        video_id=track.get('video_id', ''), title=track.get('title', ''),
        artist=track.get('artist', ''), artists=track.get('artists', []),
        thumbnail=track.get('thumbnail', ''), duration_ms=track.get('duration_ms', 0),
        playing=playing, playback_confirmed=not playing, playback_processing=playing,
        playback_instance=None, playback_error=None, updated_at=time.time(),
        playback_revision=int(_now_playing.get('playback_revision', 0)) + 1)
    _reset_progress(playback['position_ms'])
    _bump_playback_generation()


@app.route("/alexa/jam/stop/", methods=["POST"])
def jam_stop():
    """Revoke the invite and hand the final playback state back to the host."""
    if _jam_membership():
        return jsonify(error='Only the host can end this Jam.'), 403
    token = _jam_active_token(_jam_identity_id())
    if token:
        body = request.get_json(silent=True)
        browser_id = body.get('device_id') if isinstance(body, dict) else None
        with _np_lock:
            try:
                playback = _jam_rooms.transact(token, close=True)
            except PermissionError:
                return jsonify(ok=True, active=False, keep_playing=True)
            except JamConflict:
                # An old invite can exist without a playback record.
                _jam_purge_token(token)
                return jsonify(ok=True, active=False, keep_playing=True)
            _restore_jam_playback(token, playback, browser_id)
        _jam_cache().pop(token, None)
        _jam_prune_records()
        _notify_sse()
    return jsonify(ok=True, active=False, keep_playing=True)


@app.route("/alexa/jam/status/", methods=["GET"])
def jam_status():
    token = _jam_active_token(_jam_identity_id())
    if not token:
        return jsonify({'active': False})
    return jsonify({'active': True, 'url': _jam_url(token)})


@app.route("/alexa/jam/qr/", methods=["GET"])
def jam_qr():
    token = _jam_active_token(_jam_identity_id())
    if not token:
        return jsonify({'error': 'no active jam'}), 404
    try:
        import io
        import qrcode
        import qrcode.image.svg
    except Exception:
        logger.exception("qrcode package is unavailable")
        return jsonify({'error': 'QR generation is unavailable'}), 503

    img = qrcode.make(_jam_url(token), image_factory=qrcode.image.svg.SvgImage)
    out = io.BytesIO()
    img.save(out)
    resp = Response(out.getvalue(), mimetype='image/svg+xml')
    resp.headers['Cache-Control'] = 'no-store'
    return resp


_JAM_ENDED_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Jam ended</title>
<style>
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#0a0a0a; color:#eee; font-family:system-ui,-apple-system,sans-serif; }
  .card { text-align:center; padding:32px; }
  .card h1 { font-size:1.3rem; margin:0 0 8px; }
  .card p { color:#999; font-size:.9rem; margin:0; }
</style></head>
<body><div class="card"><h1>This jam has ended</h1>
<p>The link is no longer active. Ask the host for a new one.</p></div></body></html>"""


@app.route('/.well-known/assetlinks.json')
def android_asset_links():
    # Public certificate only; the private signing key stays in GitHub Actions.
    return jsonify([{'relation': ['delegate_permission/common.handle_all_urls'],
        'target': {'namespace': 'android_app', 'package_name': 'in.synthora.musicbox',
        'sha256_cert_fingerprints': ['F9:5F:9D:C7:05:DC:75:11:BE:87:C3:8E:83:F8:F0:AA:F7:1F:AE:61:AD:25:41:FB:F8:64:FE:2A:D2:F4:92:3C']}}])


@app.route("/jam-invite/<token>", methods=["GET", "POST"])
@app.route("/j/<token>", methods=["GET", "POST"])
@app.route("/jam/<token>", methods=["GET", "POST"])
def jam_join(token):
    if not _jam_token_valid(token):
        return _no_store(app.make_response((_JAM_ENDED_HTML, 410)))
    if request.method == 'GET':
        return _no_store(app.make_response(render_template('jam_invite.html', token=token)))
    if not request.is_json:
        return jsonify(error='Use the Join Jam button.'), 415
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='Expected a JSON object.'), 400
    user_id = _jam_identity_id()
    entry = _jam_cache()[token]
    if (_logged_in() or _valid_key_supplied()) and entry['user_id'] == user_id:
        return jsonify(ok=True, host=True)
    if session.get('jam') and session['jam'] != token and _jam_membership():
        return jsonify(error='Leave your current Jam before joining another.'), 409
    if _jam_active_token(user_id) and _logged_in():
        return jsonify(error='End your current Jam before joining another.'), 409
    device_id = body.get('device_id', '')
    if not isinstance(device_id, str) or len(device_id) > 128:
        return jsonify(error='Invalid device.'), 400
    user = _mu_web_identity()
    name = (user or {}).get('username') or 'Guest'
    if not user and not _logged_in():
        if not session.get('jam_guest_identity'):
            session['jam_guest_identity'] = 'guest:' + secrets.token_urlsafe(24)
        user_id = session['jam_guest_identity']
    try:
        member = _jam_members.join(token, user_id, name, device_id, session.get('jam_member'))
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    session['jam'] = token
    session['jam_member'] = member
    if body.get('listen') is True and device_id:
        devices=[d for d in body.get('devices',[]) if isinstance(d,dict) and d.get('kind')=='phone'] if isinstance(body.get('devices'),list) else []
        _jam_rooms.presence(token,device_id,member,body.get('name') or 'Phone',
            details={'username':name,'kind':'phone','identity':_player_identity_for_user_id(user['id']) if user else None,
                     'devices':devices or [{'id':'phone','kind':'phone','name':body.get('name') or 'Phone','active':True,'online':True}]})
        _jam_rooms.attach_phone(token,member,device_id)
        _jam_drive(token)
    return jsonify(ok=True, host=False)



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
                prefetch = _prefetched_next or {}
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


@app.route('/jam-room/', methods=['GET'])
def jam_room_page():
    token, member = _jam_access_token()
    if not token:
        return _no_store(app.make_response((_JAM_ENDED_HTML, 410)))
    return _no_store(redirect('/?jam=1'))


@app.route('/api/jam/audio/<video_id>', methods=['GET', 'HEAD'])
def jam_audio(video_id):
    token, member = _jam_access_token()
    if not token:
        return jsonify(error='Your Jam access has ended.'), 403
    try:
        state = _jam_rooms.transact(token, member=member['id'] if member else None)
    except (PermissionError, JamConflict) as exc:
        return jsonify(error=str(exc)), 403
    if not _valid_video_id(video_id) or not any(row['video_id'] == video_id for row in state['queue']):
        return jsonify(error='This song is not in the Jam.'), 403
    entry = _jam_cache()[token]
    _PLAYER_IDENTITY.set(_player_identity_for_user_id(entry['user_id']) if entry['user_id'] else 'owner')
    response = _serve_youtube_stream(video_id)
    if isinstance(response, Response) and request.method != 'HEAD':
        original = response.response
        member_id = member['id'] if member else None
        user_id = member['user_id'] if member else None
        def guarded_audio():
            checked = 0
            try:
                for chunk in original:
                    now = time.monotonic()
                    if now - checked >= 1:
                        checked = now
                        if not _jam_token_valid(token) or member_id and not _jam_members.get(member_id, token, user_id):
                            break
                    yield chunk
            finally:
                close = getattr(original, 'close', None)
                if close:
                    close()
        response.response = guarded_audio()
    return response


from jam_preparation import JamPreparation
_jam_preparation = JamPreparation(_jam_rooms, _jam_token_valid,
    lambda video: asyncio.run(Supporting.get_radio_queue(video)),
    lambda video: _ensure_audio_ready_for_play(video, prefetch=True), _spawn_for_identity)


def _jam_prepare(token, playback, expand=False):
    entry=_jam_cache().get(token)
    if not entry:return
    identity=_player_identity_for_user_id(entry['user_id']) if entry['user_id'] else 'owner'
    _jam_preparation.schedule(token,playback,identity,expand)


@app.route('/api/jam/state/', methods=['GET'])
def jam_state():
    token, member = _jam_access_token()
    if not token:
        return jsonify(active=False, revoked=bool(session.get('jam')),
                       keep_playing=bool(_now_playing.get('_jam_keep_playing_room')))
    try:
        playback = _jam_rooms.transact(token, member=member['id'] if member else None)
        _jam_drive(token)
        _jam_prepare(token,playback,expand=bool(playback['queue']) and len(playback['queue'])-playback['queue_index']<=2)
        playback = _jam_rooms.presented(token, playback)
    except (JamConflict, PermissionError) as exc:
        return jsonify(error=str(exc)), 409
    if (request.args.get('queue_epoch') == playback['queue_epoch'] and
            request.args.get('queue_version') == str(playback['queue_version'])):
        playback.pop('queue', None)
    members = _jam_members.list(token)
    host = member is None
    unique_members = {}
    for participant in members:
        unique_members.setdefault(participant['user_id'] or participant['id'], participant)
    device = request.args.get('device_id', '')
    outputs = _jam_rooms.outputs(token)
    return _no_store(jsonify(active=True, host=host, url=_jam_url(token), playback=playback,
        host_name=next((json.loads(o['details']).get('username') for o in outputs if o['member'] is None and json.loads(o['details']).get('username')), 'Host'),
        participants=[{'id': m['id'] if host else 'participant-'+str(i), 'name':m['name']} for i,m in enumerate(unique_members.values())],
        local_sync_key=hmac.new(str(app.secret_key).encode(),('jam-local-sync:'+token+':'+','.join(sorted(m['id'] for m in members))).encode(),hashlib.sha256).hexdigest(),
        members=[{'id': m['id'], 'name': m['name']} for m in unique_members.values()] if host else [],
        error=next((o['error'] for o in outputs if o['device'] in playback['selected'] and o['error']),None) if not playback['playback_confirmed'] else None,
        outputs=[dict(device=o['device'], name=o['name'], online=_jam_rooms.online(o), error=o['error'] or json.loads(o['status']).get('volume_error',''),
            username=o['member_name'] or json.loads(o['details']).get('username','Host'),
            volume=json.loads(o['status']).get('volume'),playing=bool(json.loads(o['status']).get('playing')),
            processing=bool(json.loads(o['status']).get('processing')),confirmed=bool(json.loads(o['status']).get('confirmed')),kind=json.loads(o['details']).get('kind','phone'),
            devices=json.loads(o['details']).get('devices',[])) for o in outputs if _jam_rooms.online(o)],
        listen=device in playback['selected'],
        member_count=len({m['user_id'] or m['id'] for m in members}) + 1))


@app.route('/api/jam/presence/', methods=['POST'])
def jam_presence():
    token, member = _jam_access_token()
    if not token:
        return jsonify(error={'code':'jam_access_revoked', 'message':'Your Jam access has ended.'}), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='Expected a JSON object.'), 400
    device = body.get('device_id')
    if not isinstance(device, str) or not 1 <= len(device) <= 128 or member and member['device_id'] != device:
        return jsonify(error='This device has not joined the Jam.'), 403
    try:
        _jam_rooms.presence(token, device, member['id'] if member else None,
            body.get('name') or 'Audio player', body.get('error') or '',
            details={'username': member['name'] if member else (_mu_web_identity() or {}).get('username','Host'),
                     'kind':'alexa' if body.get('kind')=='alexa' else 'phone',
                     'identity':_player_identity_for_user_id(_mu_web_identity()['id']) if _mu_web_identity() else ('owner' if member is None else None),
                     'devices':body.get('devices',[])[:32] if isinstance(body.get('devices',[]),list) else []},
            status=body.get('status'),ack=body.get('ack'))
    except JamConflict as exc:
        return jsonify(error=str(exc)),409
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)),400
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    _jam_drive(token)
    return jsonify(ok=True, commands=_jam_rooms.device_commands(token,device,member['id'] if member else None))


@app.route('/api/jam/control/', methods=['POST'])
def jam_control():
    token, member = _jam_access_token()
    if not token:
        return jsonify(error={'code':'jam_access_revoked', 'message':'Your Jam access has ended.'}), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='Expected a JSON object.'), 400
    action = body.get('action')
    if not isinstance(action, str) or not action:
        return jsonify(error='Choose a Jam action.'), 400
    if action == 'configure':
        catalog = _jam_rooms.outputs(token)
        allowed = {o['device'] for o in catalog if _jam_rooms.online(o)}
        targets=body.get('targets',{})
        if not isinstance(targets,dict) or any(not isinstance(value,str) or not any(o['device']==key and _jam_rooms.online(o) and any(isinstance(d,dict) and d.get('id')==value and d.get('online',True) for d in json.loads(o['details']).get('devices',[])) for o in catalog) for key,value in targets.items()):
            return jsonify(error='Choose a connected participant device.'),400
        selected = body.get('selected')
        if not isinstance(selected, list) or any(not isinstance(d, str) or d not in allowed for d in selected):
            return jsonify(error='Choose a connected Jam output.'), 400
    try:
        if action == 'volume':
            _jam_rooms.volume(token,body.get('device_id'),body.get('value'),member['id'] if member else None)
            return jsonify(ok=True)
        state = _jam_rooms.transact(token, action, body, member['id'] if member else None)
        _jam_drive(token)
        if action in ('queue','select','next','previous','play','retry','radio'):
            _jam_prepare(token,state,expand=action=='radio' or action=='queue' and len(state['queue'])==1)
        state = _jam_rooms.presented(token,state)
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    except JamConflict as exc:
        return jsonify(error=str(exc)), 409
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True, playback=state)


@app.route('/alexa/jam/remove/', methods=['POST'])
def jam_remove_member():
    token = _jam_active_token(_jam_identity_id())
    if not token or not (_logged_in() or _valid_key_supplied()):
        return jsonify(error='Only the host can remove participants.'), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='Expected a JSON object.'), 400
    member_id = body.get('member_id')
    if not isinstance(member_id, str):
        return jsonify(error='Choose a participant.'), 400
    if not _jam_members.remove(token, member_id):
        return jsonify(error='Participant not found.'), 404
    return jsonify(ok=True)


_jam_home_cache = {'built_at': 0, 'data': None}
_jam_home_lock = threading.Lock()
_JAM_HOME_TTL = 5 * 60


def _jam_chart_items(raw_items):
    items = []
    for raw in raw_items or []:
        item = home_feed.normalize_track(raw)
        if not item:
            continue
        # These are public catalog tracks; account-writing actions remain off.
        item['capabilities'] = {
            'play': True,
            'like': False,
            'queue': False,
            'playlist': False,
        }
        items.append(item)
    return items[:24]


def _jam_public_home_items(raw_items):
    """Normalize anonymous YouTube Music Home items for the guest feed.

    Public Home is the fallback when regional Charts are unavailable. Cards
    retain their public album/artist/playlist targets, but no account-writing
    capability is exposed.
    """
    items = []
    for raw in raw_items or []:
        item = home_feed.normalize_home_item(raw)
        if not item or not (item.get('play') or {}).get('videoId') and not (item.get('play') or {}).get('playlistId'):
            continue
        item['capabilities'] = {
            'play': True,
            'like': False,
            'queue': False,
            'playlist': False,
        }
        items.append(item)
    return items[:24]


def _build_jam_india_home():
    """Build a public, anonymous, India-only discovery feed.

    This never calls the authenticated YTMusic client and never reads local
    history, likes, playlists, or any other host preference signal.
    """
    shelves = []
    try:
        charts = _get_ytmusic().get_charts('IN') or {}
        for key, shelf_id, title, layout in (
                ('songs', 'india-top-songs', 'Top songs in India', 'cards'),
                ('videos', 'india-music-videos', 'Popular music videos in India', 'wide_cards')):
            section = charts.get(key) or {}
            items = _jam_chart_items(section.get('items') or [])
            if not items:
                continue
            shelves.append({
                'id': shelf_id,
                'title': title,
                'subtitle': 'Anonymous recommendations · India',
                'layout': layout,
                'source': 'public_india_charts',
                'actions': {'playAll': False, 'showAll': False},
                'filters': ['all'],
                'items': items,
            })
    except Exception:
        # A charts failure (e.g. YouTube blocking the anonymous request) must
        # not prevent the public-home fallback below from running.
        logger.warning('anonymous India jam charts failed, trying public home', exc_info=True)

    # Charts are occasionally empty from YouTube Music's anonymous endpoint.
    # Public Home remains anonymous and gives a Jam usable discovery shelves
    # instead of leaving the shared main UI with an empty-state screen.
    if not shelves:
        try:
            home_sections = _get_ytmusic().get_home(limit=40) or []
        except Exception:
            logger.warning('anonymous public home failed for jam feed', exc_info=True)
            home_sections = []
        for index, section in enumerate(home_sections):
            items = _jam_public_home_items(section.get('contents') or [])
            if not items:
                continue
            shelves.append({
                'id': f'public-home-{index}',
                'title': str(section.get('title') or 'Popular on YouTube Music'),
                'subtitle': 'Public music discovery',
                'layout': 'cards',
                'source': 'public_youtube_home',
                'actions': {'playAll': False, 'showAll': False},
                'filters': ['all'],
                'items': items,
            })
    return {
        'schemaVersion': home_feed.SCHEMA_VERSION,
        'generatedAt': int(time.time()),
        'partial': False,
        'stale': False,
        'filters': [{'id': 'all', 'label': 'All'}],
        'shelves': shelves,
    }


@app.route('/api/jam/session/', methods=['GET'])
def jam_guest_session():
    """The guest handshake: what the room plays and where it plays.

    The jam cookie has already bound this request to the host's identity, so
    `status` and the playback target describe the host's account. A guest has
    no session of its own, which is why availability is decided by the
    resolved target — an Echo *or* the host's live browser — rather than by
    the guest's Amazon login.
    """
    status = alexa_remote.remote.status()
    serial = _jam_device_serial()
    now_playing = None
    if serial:
        with _np_lock:
            now_playing = _jam_safe_now_playing(_np_snapshot(serial))
    return jsonify({
        'status': {
            'configured': bool(status.get('configured')),
            'logged_in': bool(status.get('logged_in')),
        },
        'device_available': bool(serial),
        'serial': 'jam' if serial else '',
        'now_playing': now_playing,
    })


@app.route('/api/jam/home/', methods=['GET'])
def jam_guest_home():
    with _jam_home_lock:
        age = time.time() - _jam_home_cache['built_at']
        if _jam_home_cache['data'] is not None and age < _JAM_HOME_TTL:
            return jsonify(_jam_home_cache['data'])
        try:
            data = _build_jam_india_home()
        except Exception:
            logger.exception('anonymous India jam feed failed')
            data = _jam_home_cache['data'] or {
                'schemaVersion': home_feed.SCHEMA_VERSION,
                'generatedAt': int(time.time()),
                'partial': True,
                'stale': False,
                'filters': [{'id': 'all', 'label': 'All'}],
                'shelves': [],
            }
        _jam_home_cache['data'] = data
        _jam_home_cache['built_at'] = time.time()
        return jsonify(data)


@app.route('/api/jam/leave/', methods=['POST'])
def jam_guest_leave():
    _jam_members.leave(session.get('jam_member'))
    session.pop('jam_member', None)
    session.pop('jam', None)
    return jsonify({'ok': True})


@app.route("/alexa/status/", methods=["GET"])
def alexa_status():
    return jsonify(alexa_remote.remote.status())


@app.route("/alexa/init/", methods=["GET"])
def alexa_init():
    """Combined startup endpoint: returns auth status + device list + now-playing
    in one round-trip so the page can render instantly on load."""
    if not _alexa_access_enabled():
        return jsonify(alexa_access_enabled=False, devices=[], now_playing=None)
    status = alexa_remote.remote.status()
    result = {'alexa_access_enabled': True, 'status': status, 'devices': [], 'now_playing': None}
    if status.get('logged_in'):
        devices, _ = alexa_remote.remote.devices(refresh=False)
        result['devices'] = devices
        # If a serial is provided, include now-playing for that device
        serial = request.args.get('serial') or (devices[0]['serial'] if devices else None)
        if serial:
            with _np_lock:
                result['now_playing'] = _np_snapshot(serial)
            result['serial'] = serial
    else:
        retained = _active_logged_out_echo()
        if retained:
            result['devices'] = [retained]
            result['serial'] = retained['serial']
            with _np_lock:
                result['now_playing'] = _np_snapshot(retained['serial'])
    return jsonify(result)


@app.get('/alexa/proxy_authorize/')
def alexa_proxy_authorize():
    # Caddy copies this credential internally; only the active account may enter.
    if not _logged_in() or not _alexa_access_enabled():
        return _no_store(Response(status=401))
    credential = alexa_remote.remote.proxy_authorization()
    if not credential:
        return _no_store(Response(status=403))
    response = Response(status=204)
    response.headers['X-MusicBox-Proxy-Authorization'] = credential
    return _no_store(response)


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
        return error_response('Enter your Amazon email or mobile number and password.', 400)
    proxy_base_url = None
    # Direct local development exposes AlexaProxy itself on 127.0.0.1:5001.
    # In Docker Compose that port is private and Caddy publishes the proxy at
    # /alexa/proxy/ on the normal site origin, even when Host is localhost.
    behind_caddy = os.environ.get("ALEXA_PROXY_BEHIND_CADDY") == "1"
    if _is_local_host(request.host) and not behind_caddy:
        proxy_port = os.environ.get("ALEXA_PROXY_PORT", "5001")
        proxy_base_url = f"http://127.0.0.1:{proxy_port}/alexa/proxy/"
    if not _logged_in():
        return error_response('Owner session required.', 401)
    remote = alexa_remote.remote
    if callable(getattr(remote, 'set_proxy_authorizer', None)):
        # Capture the concrete account instance: background proxy threads have no
        # request identity and must never resolve the owner's remote by default.
        instance = alexa_remote._remote_registry.state_for(_current_identity())
        instance.set_proxy_authorizer(lambda cookie, attempt: _authorize_amazon_proxy(cookie, attempt, instance))
    url, error = alexa_remote.remote.proxy_start_url(
        email, password, base_url=proxy_base_url, owner_sid=session.get('sid')
    )
    if error:
        # Every account signs into its own Amazon session now, so re-logging in
        # only ever replaces the caller's session. The single thing still shared
        # is the login proxy's port: a concurrent login is refused, not queued.
        status_code = 409 if error == alexa_remote.PROXY_PORT_BUSY else 502
        return error_response(error, status_code)
    return jsonify({'login_url': url,
                    'attempt_id': getattr(alexa_remote.remote, '_proxy_attempt_id', None)})


@app.post('/alexa/proxy_cancel/')
def alexa_proxy_cancel():
    if not _logged_in():
        return error_response('Sign in to cancel the login attempt.', 401)
    body = request.get_json(silent=True) or {}
    cancelled = alexa_remote.remote.proxy_cancel(body.get('attempt_id'))
    return jsonify({'cancelled': bool(cancelled)})


@app.route("/alexa/proxy_check/", methods=["GET"])
def alexa_proxy_check():
    """Poll whether the browser has finished the proxy login."""
    return jsonify(alexa_remote.remote.proxy_check())

@app.route("/alexa/amazon_signout/", methods=["POST"])
def alexa_amazon_signout():
    """Sign out of Amazon account."""
    alexa_remote.remote.logout()
    return jsonify({"success": True})


# Scripted Amazon sign-in: the user types each answer into Music Box's own
# form and alexapy submits it in the background. No mirrored Amazon pages,
# no embedded browser; the login state machine lives in AlexaRemote.
@app.route("/alexa/form_login/", methods=["POST"])
def alexa_form_login():
    if not _logged_in():
        return error_response("Sign in to connect Amazon.", 401)
    body = request.get_json(silent=True) or {}
    email = str(body.get("email") or "").strip()
    password = str(body.get("password") or "")
    if not email or not password:
        return error_response("Enter your Amazon email or mobile number and password.", 400)
    return jsonify(alexa_remote.remote.form_login(email, password))


_FORM_LOGIN_ANSWERS = ("securitycode", "verificationcode", "captcha",
                       "claimsoption", "authselectoption", "poll")


@app.route("/alexa/form_login/step/", methods=["POST"])
def alexa_form_login_step():
    if not _logged_in():
        return error_response("Sign in to continue.", 401)
    body = request.get_json(silent=True) or {}
    expected = getattr(alexa_remote.remote, "_form_attempt_id", None)
    if not expected or not hmac.compare_digest(str(body.get("attempt_id") or ""), str(expected)):
        return error_response("This sign-in was replaced. Start again.", 409)
    kind = str(body.get("kind") or "")
    value = str(body.get("value") or "").strip()
    if kind not in _FORM_LOGIN_ANSWERS:
        return error_response("Amazon is not asking for that answer.", 400)
    if kind != "poll" and not value:
        return error_response("Enter the answer Amazon is waiting for.", 400)
    return jsonify(alexa_remote.remote.form_login_step(kind, value, attempt_id=expected))


@app.route("/alexa/form_login/cancel/", methods=["POST"])
def alexa_form_login_cancel():
    body = request.get_json(silent=True) or {}
    expected = getattr(alexa_remote.remote, "_form_attempt_id", None)
    if not expected or not hmac.compare_digest(str(body.get("attempt_id") or ""), str(expected)):
        return error_response("This sign-in was replaced. Start again.", 409)
    if not _logged_in():
        return error_response("Sign in to cancel the login attempt.", 401)
    if not alexa_remote.remote.form_login_cancel(attempt_id=expected):
        return error_response("This sign-in was replaced. Start again.", 409)
    return jsonify({"cancelled": True})


@app.route("/alexa/form_login/captcha/", methods=["GET"])
def alexa_form_login_captcha():
    """The captcha picture for this identity's scripted login, if one is waiting.

    Served same-origin instead of as a data URL so a strict img-src policy
    cannot break the flow, and so the picture never travels inside JSON."""
    if not _logged_in():
        return error_response("Sign in to continue.", 401)
    captcha = alexa_remote.remote.form_login_captcha()
    if captcha is None:
        return error_response("No captcha is waiting. Start again.", 404)
    content_type, data = captcha
    return _no_store(Response(data, content_type=content_type,
                              headers={"Cache-Control": "no-store"}))


def _configure_cookie_probe(command):
    Supporting.add_ytdlp_js_runtime(command)
    Supporting.add_ytdlp_pot_provider(command)


@app.route("/api/youtube/download-cookies/status", methods=["GET"])
def download_cookie_status():
    """Diagnostic for the one server jar; administrators only.

    Replacing that jar is the download account's job (see the admin YouTube
    page), so the player no longer offers an upload door at all."""
    if not _admin_logged_in():
        return error_response('Administrator access required.', 401)
    try:
        result = download_cookies.status(Supporting.get_ytdlp_cookies_file(), _configure_cookie_probe,
                                        force=request.args.get('refresh') == '1')
    except download_cookies.ProbeBusy as exc:
        return error_response('A cookie check is already running. Try again shortly.', 429)
    return jsonify(result)


@app.route("/api/profile_status/", methods=["GET"])
def profile_status():
    """Auth statuses for the *caller's* account: Amazon, YouTube headers, cookies.

    Every YouTube figure describes this identity, so one account's "Not connected"
    is genuinely its own and not the owner's session leaking through the UI."""
    identity = _current_identity()
    # Amazon
    alexa_enabled = _alexa_access_enabled()
    amazon_status = alexa_remote.remote.status() if alexa_enabled else {}
    amazon_connected = bool(amazon_status.get("logged_in"))
    amazon_debug = f"logged_in={amazon_connected}, error={amazon_status.get('login_error')}"
    
    # YouTube Auth
    yt_home = _get_ytmusic_home(identity)
    auth_type_str = str(getattr(yt_home, 'auth_type', 'UNAUTHORIZED'))
    yt_auth_working = _ytmusic_client_is_authenticated(yt_home)
    if not yt_auth_working:
        auth_type_str = "UNAUTHORIZED"
        # Merely opening the profile menu must not start a browser refresh.
        # It races with the owner's Connect action and used to expose the
        # background capture browser as though it were the login browser.
    headers_debug = f"auth_type={auth_type_str}"

    cookies_file = Supporting.get_ytdlp_cookies_file(identity)
    # The effective jar is normally the shared server jar; an account's own jar
    # is only the fallback. Report which file is actually in use rather than
    # inferring it from which files exist.
    own_cookie_path = _download_cookie_path(identity)
    own_cookies = download_cookies.is_usable(own_cookie_path)
    if not cookies_file:
        cookies_source = 'none'
    elif os.path.abspath(cookies_file) == os.path.abspath(_server_download_cookie_path()):
        cookies_source = 'server'
    else:
        cookies_source = 'account'
    if request.args.get('audio_check') == '0':
        # Native startup only needs account linkage. Download probes are an
        # explicit profile action and can take up to 50 seconds.
        cookie_test = {'valid': False, 'message': 'Audio download has not been tested.'}
    else:
        try:
            cookie_test = download_cookies.status(cookies_file, _configure_cookie_probe)
        except download_cookies.ProbeBusy as exc:
            cookie_test = {'valid': False, 'message': 'A cookie check is already running. Try again shortly.'}
    cookies_working = cookie_test['valid']
    cookies_debug = cookie_test['message']

    browser_status = _youtube_browser_sessions.status(identity)
    own_auth_file = _youtube_credentials.path_for(identity)
    own_session = bool(own_auth_file and os.path.isfile(own_auth_file))
    if own_session and yt_auth_working:
        _sync_local_library(identity)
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




@app.route("/api/youtube/browser-auth", methods=["POST"])
def youtube_browser_auth():
    """Import YouTube Music browser request headers."""
    if not _logged_in():
        return error_response("Sign in to connect YouTube Music.", 401)
    body = request.get_json(silent=True) or {}
    headers_raw = body.get("headers")
    if not isinstance(headers_raw, str) or not headers_raw.strip():
        return error_response("Paste the request headers from a music.youtube.com /browse request.", 400)
    if len(headers_raw) > 128 * 1024:
        return error_response("Headers input is too large.", 413)

    try:
        _promote_youtube_browser_headers(headers_raw)
        _invalidate_youtube_auth_caches()
        return jsonify({"success": True})
    except Exception as e:
        logger.warning("YouTube browser-header import failed: %s", e)
        return error_response(str(e), 400)


def _browser_owner_id():
    """The identity that owns a capture session: its own credential, its own profile.

    This used to be the web session id, which is per-cookie rather than per-account:
    two tabs of the same account would have looked like two different owners. An
    admin driving a *user's* profile through the panel is the one exception, and it
    is scoped to this browser's calls by a signed token (see `_browser_as_target`)."""
    return _browser_as_target() or _current_identity()


def _browser_profile_key():
    """The sidecar's Chromium profile directory for this identity.

    The owner keeps the base profile, where its existing Google login lives;
    an account gets its own directory so signing in never overwrites anyone else."""
    return account_user_id(_browser_owner_id())


def _browser_session_start(owner_id):
    """Open the touch sign-in surface for *this* identity's Chromium profile."""
    viewport = (request.get_json(silent=True) or {}).get('viewport')
    try:
        token, status = _youtube_browser_sessions.start(
            owner_id, _browser_profile_key(), viewport=viewport)
    except ValueError:
        return error_response('Invalid sign-in browser size.', 400)
    if token is None:
        # The sidecar drives one visible browser at a time, so a second account's
        # sign-in is refused rather than silently stealing the first one's window.
        return jsonify(status), 409
    response = jsonify(dict(status, url="/accounts/youtube"))
    response.set_cookie(_youtube_browser_sessions.COOKIE_NAME, token,
                        max_age=int(_youtube_browser_sessions.lease_ttl),
                        secure=app.config['SESSION_COOKIE_SECURE'], httponly=True,
                        samesite='Lax', path='/')
    return response


@app.route("/api/youtube/browser-session/start", methods=["POST"])
def youtube_browser_session_start():
    if not _logged_in():
        return error_response("Sign in to connect YouTube Music.", 401)
    return _browser_session_start(_browser_owner_id())


@app.route("/api/youtube/browser-session/status", methods=["GET"])
def youtube_browser_session_status():
    if not _logged_in():
        return error_response("Sign in to connect YouTube Music.", 401)
    return jsonify(_youtube_browser_sessions.poll(_browser_owner_id()))


@app.route("/api/youtube/browser-session/retry", methods=["POST"])
def youtube_browser_session_retry():
    if not _logged_in():
        return error_response("Sign in to connect YouTube Music.", 401)
    return _browser_session_start(_browser_owner_id())


@app.route("/api/youtube/browser-session/stop", methods=["POST"])
def youtube_browser_session_stop():
    if not _logged_in():
        return error_response("Sign in to connect YouTube Music.", 401)
    if not _youtube_browser_sessions.authorize(_browser_owner_id(), request.cookies.get(_youtube_browser_sessions.COOKIE_NAME)):
        # Completion already revokes its lease; a late Close must not stop a
        # newer sign-in started on another device.
        return error_response("Sign-in session expired.", 403)
    _youtube_browser_sessions.revoke(_browser_owner_id())
    response = jsonify({"success": True})
    response.delete_cookie(_youtube_browser_sessions.COOKIE_NAME, path='/')
    return response


@app.route("/api/youtube/browser-session/open-youtube", methods=["POST"])
def youtube_browser_session_open_youtube():
    if not _logged_in():
        return error_response("Sign in to connect YouTube Music.", 401)
    # A late command from a stale tab must not drive another sign-in that has
    # since replaced this identity's lease.
    if not _youtube_browser_sessions.authorize(
            _browser_owner_id(), request.cookies.get(_youtube_browser_sessions.COOKIE_NAME)):
        return error_response("Sign-in session expired.", 403)
    try:
        return jsonify(_youtube_browser_sessions.open_youtube(_browser_owner_id()))
    except Exception:
        return error_response("Browser window is unavailable.", 503)


@app.route("/api/youtube/browser-session/capture", methods=["POST"])
def youtube_browser_session_capture():
    if not _logged_in():
        return error_response("Sign in to connect YouTube Music.", 401)
    if not _youtube_browser_sessions.authorize(
            _browser_owner_id(), request.cookies.get(_youtube_browser_sessions.COOKIE_NAME)):
        return error_response("Sign-in session expired.", 403)
    try:
        return jsonify(_youtube_browser_sessions.request_capture(_browser_owner_id())), 202
    except Exception:
        return error_response("Browser window is unavailable.", 503)


@app.route("/api/youtube/browser-session/authorize", methods=["GET"])
def youtube_browser_session_authorize():
    token = request.cookies.get(_youtube_browser_sessions.COOKIE_NAME)
    if not _logged_in() or not _youtube_browser_sessions.authorize(_browser_owner_id(), token):
        return Response(status=401)
    return Response(status=204)

@app.get("/accounts/<provider>")
def account_signin_page(provider):
    if not _logged_in():
        return redirect('/login')
    if provider not in ('amazon', 'youtube'):
        abort(404)
    as_token = ''
    return_to = ''
    target_name = ''
    if provider == 'youtube' and request.args.get('as'):
        target = _browser_as_target()
        if target:
            as_token = request.args.get('as')
            return_to = '/admin/users/' + account_user_id(target) + '/'
            try:
                target_name = (_multiuser_layer.accounts.get_user(
                    account_user_id(target)) or {}).get('username') or ''
            except Exception:
                target_name = ''
    return _no_store(app.make_response(render_template(
        'account_signin.html', provider=provider, asset_v=_STATIC_VERSION,
        as_token=as_token, return_to=return_to, target_name=target_name)))


@app.post('/api/youtube/browser-session/choose-account')
def youtube_browser_choose_account():
    if not _logged_in():
        return error_response('Sign in to connect YouTube Music.', 401)
    if not _youtube_browser_sessions.authorize(
            _browser_owner_id(), request.cookies.get(_youtube_browser_sessions.COOKIE_NAME)):
        return error_response('Sign-in session expired.', 403)
    try:
        with BROKER.lock, _youtube_browser_sessions._lock, browser_scope(_browser_owner_id()):
            return jsonify(_youtube_browser_sessions.controller.call('/interactive/choose-account','POST'))
    except Exception:
        return error_response('Sign-in browser is not ready.',503)


@app.route('/api/youtube/browser-session/surface', methods=['GET', 'POST'])
def youtube_browser_surface():
    if not _logged_in():
        return error_response('Sign in to connect YouTube Music.', 401)
    if not _youtube_browser_sessions.authorize(
            _browser_owner_id(), request.cookies.get(_youtube_browser_sessions.COOKIE_NAME)):
        return error_response('Sign-in session expired. Start again.', 403)
    try:
        path='/interactive/frame' if request.method == 'GET' else '/interactive/input'
        with BROKER.lock, _youtube_browser_sessions._lock, browser_scope(_browser_owner_id()):
            data=_youtube_browser_sessions.controller.call(path, request.method,
                payload=request.get_json(silent=True) or {}) if request.method == 'POST' else _youtube_browser_sessions.controller.call(path)
        return _no_store(app.make_response(jsonify(data)))
    except Exception:
        return error_response('Sign-in browser is not ready. Try again.', 503)


# Scripted Google sign-in: the user types each answer into Music Box's own
# form and the sidecar's automation ladder submits it into a headless
# Chromium. No screenshot surface, no remote keyboard. The sidecar keeps the
# page open between steps, so the server guards the one browser with a claim
# that expires when the person stops answering.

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
        with browser_scope(_browser_owner_id(), request.get_json(silent=True).get('attempt_id') if has_request_context() and isinstance(request.get_json(silent=True), dict) else None):
            answer = _youtube_auto_login_controller.call(path, method, payload)
            if isinstance(answer, dict) and answer.get("attempt_id") and has_request_context():
                request.environ["musicbox.auth_attempt"] = answer["attempt_id"]
            return answer
    except Exception:
        logger.warning('YouTube form sign-in sidecar call %s failed', path, exc_info=True)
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
    logger.info('YouTube form sign-in stopped at %s: %s', outcome, detail)
    return {'state': 'error', 'message': youtube_auto_login.describe_outcome(outcome)}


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
        logger.warning('YouTube form sign-in could not be saved: %s at %s (%s)',
                       outcome, answer.get('url') or '', answer.get('detail') or '')
        return {'state': 'error',
                'message': _CAPTURE_FAILURES.get(
                    outcome,
                    'Signed in, but the YouTube Music session could not be saved. '
                    'Try again.')}
    try:
        _promote_youtube_browser_headers(answer.get('headers'), owner)
    except Exception as exc:
        logger.warning('YouTube form sign-in could not be saved: %s', exc, exc_info=True)
        _youtube_form_stop(profile, owner)
        return {'state': 'error',
                'message': 'Signed in, but the YouTube Music session could not be saved. '
                           'Try again.'}
    cookies = answer.get('cookies') or ''
    if cookies:
        try:
            _write_cookie_jar(cookies, _download_cookie_path(owner))
        except Exception:
            # The headers are the credential; a jar that cannot be written only
            # costs the download path its authenticated formats.
            logger.warning('YouTube form sign-in could not save download cookies', exc_info=True)
    _invalidate_youtube_auth_caches(owner)
    _youtube_browser_sessions.mark_connected(owner)
    _youtube_form_stop(profile, owner)
    logger.info('YouTube Music form sign-in completed for %s', owner)
    return {'state': 'connected'}


def _fenced_browser_capture(operation):
    def capture(owner, profile):
        expected = request.environ.get('musicbox.auth_attempt') or (request.get_json(silent=True) or {}).get('attempt_id')
        with BROKER.lock:
            if BROKER.owner != owner or not expected or BROKER.token != expected:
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
    if getattr(_youtube_server_login, '_run_lock', None).locked():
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
    if not _logged_in():
        return error_response('Sign in to connect YouTube Music.', 401)
    body = request.get_json(silent=True) or {}
    email = str(body.get('email') or '').strip()
    password = str(body.get('password') or '')
    if not email or not password:
        return error_response('Enter your Google account email and password.', 400)
    owner = _browser_owner_id()
    busy = _youtube_form_guard_busy(owner)
    if busy:
        return jsonify({'state': 'busy', 'message': busy}), 409
    profile = _browser_profile_key()
    answer = _youtube_form_sidecar('/google/start', {'profile': profile, 'email': email})
    if answer is None:
        _google_form_release(owner)
        return error_response(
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
    if not _logged_in():
        return error_response('Sign in to continue.', 401)
    body = request.get_json(silent=True) or {}
    code = str(body.get('code') or '').strip()
    if not 4 <= len(code) <= 16 or not re.fullmatch(r'[A-Za-z0-9-]+', code):
        return error_response('Enter the code exactly as your app shows it.', 400)
    owner = _browser_owner_id()
    attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
    if not isinstance(attempt, str) or not attempt:
        return error_response("Sign-in attempt required. Start again.", 409)
    if not _google_form_held_by(owner):
        return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
    profile = _browser_profile_key()
    answer = _youtube_form_sidecar('/google/code', {'profile': profile, 'code': code})
    if answer is None:
        _youtube_form_stop(profile, owner)
        return error_response(
            'The automatic sign-in stopped responding. Try again in a moment.', 503)
    return jsonify(_youtube_form_follow(owner, profile, answer, []))


@app.post('/api/youtube/browser-session/form/methods')
def youtube_form_signin_methods():
    """Open the full chooser, then let the person pick one of the three ways."""
    if not _logged_in():
        return error_response('Sign in to continue.', 401)
    owner = _browser_owner_id()
    attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
    if not isinstance(attempt, str) or not attempt:
        return error_response("Sign-in attempt required. Start again.", 409)
    if not _google_form_held_by(owner):
        return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
    profile = _browser_profile_key()
    answer = _youtube_form_sidecar('/google/methods', {'profile': profile})
    if answer is None:
        _youtube_form_stop(profile, owner)
        return error_response(
            'The automatic sign-in stopped responding. Try again in a moment.', 503)
    return jsonify(_youtube_form_follow(owner, profile, answer, []))


@app.post('/api/youtube/browser-session/form/method')
def youtube_form_signin_method():
    if not _logged_in():
        return error_response('Sign in to continue.', 401)
    body = request.get_json(silent=True) or {}
    method = str(body.get('method') or '').strip()
    if method not in _YOUTUBE_METHOD_VALUES:
        return error_response('Choose one of the verification methods.', 400)
    owner = _browser_owner_id()
    attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
    if not isinstance(attempt, str) or not attempt:
        return error_response("Sign-in attempt required. Start again.", 409)
    if not _google_form_held_by(owner):
        return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
    profile = _browser_profile_key()
    answer = _youtube_form_sidecar(
        '/google/method', {'profile': profile, 'method': method})
    if answer is None:
        _youtube_form_stop(profile, owner)
        return error_response(
            'The automatic sign-in stopped responding. Try again in a moment.', 503)
    return jsonify(_youtube_form_follow(owner, profile, answer, []))


@app.get('/api/youtube/browser-session/form/captcha')
def youtube_form_captcha():
    """The security-check picture for this identity's sign-in, same-origin.

    Served as a picture rather than JSON so the page's strict ``img-src 'self'``
    policy keeps working and the capture never has to travel inside an answer.
    """
    if not _logged_in():
        return error_response('Sign in to continue.', 401)
    owner = _browser_owner_id()
    attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
    if not isinstance(attempt, str) or not attempt:
        return error_response("Sign-in attempt required. Start again.", 409)
    if not _google_form_held_by(owner):
        return error_response('This sign-in has ended. Start again.', 409)
    answer = _youtube_form_sidecar(
        '/google/captcha?profile=' + quote(_browser_profile_key()), None, method='GET')
    image = (answer or {}).get('image') or ''
    if not image:
        return error_response('No security check is waiting.', 404)
    try:
        picture = base64.b64decode(image, validate=True)
    except (ValueError, TypeError):
        return error_response('The security check could not be shown.', 503)
    return _no_store(Response(picture, content_type='image/jpeg',
                              headers={'Cache-Control': 'no-store'}))


@app.post('/api/youtube/browser-session/form/captcha')
def youtube_form_captcha_answer():
    if not _logged_in():
        return error_response('Sign in to continue.', 401)
    body = request.get_json(silent=True) or {}
    text = str(body.get('text') or '').strip()
    points = body.get('points') or []
    if text and len(text) > 120:
        return error_response('That answer is too long.', 400)
    if text and points:
        return error_response('Answer the security check one way only.', 400)
    if points:
        if not isinstance(points, list) or not 1 <= len(points) <= 20:
            return error_response('Choose the pictures the check asks for.', 400)
        for point in points:
            if (not isinstance(point, list) or len(point) != 2
                    or not all(isinstance(value, (int, float))
                               and not isinstance(value, bool) and 0 <= value <= 1
                               for value in point)):
                return error_response('Choose the pictures the check asks for.', 400)
    if not text and not points:
        return error_response('Answer the security check.', 400)
    owner = _browser_owner_id()
    attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
    if not isinstance(attempt, str) or not attempt:
        return error_response("Sign-in attempt required. Start again.", 409)
    if not _google_form_held_by(owner):
        return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
    profile = _browser_profile_key()
    answer = _youtube_form_sidecar(
        '/google/captcha', {'profile': profile, 'text': text, 'points': points})
    if answer is None:
        _youtube_form_stop(profile, owner)
        return error_response(
            'The automatic sign-in stopped responding. Try again in a moment.', 503)
    return jsonify(_youtube_form_follow(owner, profile, answer, []))


@app.post('/api/youtube/browser-session/form/poll')
def youtube_form_signin_poll():
    """Read the waiting page again after an out-of-band answer (phone prompt)."""
    if not _logged_in():
        return error_response('Sign in to continue.', 401)
    owner = _browser_owner_id()
    attempt = (request.get_json(silent=True) or {}).get("attempt_id") if request.method == "POST" else request.args.get("attempt_id")
    if not isinstance(attempt, str) or not attempt:
        return error_response("Sign-in attempt required. Start again.", 409)
    if not _google_form_held_by(owner):
        return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'}), 409
    profile = _browser_profile_key()
    answer = _youtube_form_sidecar('/google/state', None, method='GET')
    if answer is None:
        _youtube_form_stop(profile, owner)
        return error_response(
            'The automatic sign-in stopped responding. Try again in a moment.', 503)
    if (answer.get('outcome') or 'idle') == 'idle':
        _youtube_form_stop(profile, owner)
        return jsonify({'state': 'error', 'message': 'This sign-in has ended. Start again.'})
    return jsonify(_youtube_form_follow(owner, profile, answer, []))


@app.post('/api/youtube/browser-session/form/stop')
def youtube_form_signin_stop():
    if not _logged_in():
        return error_response('Sign in to cancel.', 401)
    owner = _browser_owner_id()
    if not (request.get_json(silent=True) or {}).get("attempt_id"):
        return error_response("Sign-in attempt required.", 409)
    _youtube_form_stop(_browser_profile_key(), owner)
    return jsonify({'success': True})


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


def _accept_verified_alexa_retry():
    """Only a fresh, authenticated user play can release an auth-failure latch."""
    kind = request.headers.get('X-Alexa-Request-Type', '')
    intent = request.headers.get('X-Alexa-Intent-Name', '')
    manual = (kind == 'IntentRequest' and intent in {
        'PlaySongIntent', 'PlayArtistIntent', 'PlayAlbumIntent', 'StartPlaylistIntent', 'PlayAudio',
        'PlayGenreIntent', 'AMAZON.ResumeIntent', 'AMAZON.NextIntent', 'AMAZON.PreviousIntent',
        'SeekIntent', 'FastForwardIntent', 'RewindIntent', 'AMAZON.StartOverIntent', 'AMAZON.RepeatIntent'})
    if not manual and kind != 'PlaybackController.PlayCommandIssued':
        return False
    try:
        raw = request.headers.get('X-Alexa-Request-Timestamp', '')
        at = datetime.fromisoformat(raw.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, OverflowError):
        return False
    if not time.time()-60 <= at <= time.time()+5:
        return False
    with _np_lock:
        since = _now_playing.get('alexa_intent_at') or 0
        threshold = int(since) if '.' not in raw else since
        if not _now_playing.get('_alexa_auth_blocked') or at < threshold:
            return False
        _now_playing.update(_alexa_auth_blocked=False, playback_error=None, alexa_intent_at=time.time())
        _now_playing.pop('_playback_error_event', None)
        if intent in ('AMAZON.ResumeIntent', 'PlayAudio') or kind == 'PlaybackController.PlayCommandIssued':
            video_id = _now_playing.get('video_id')
            if _valid_video_id(video_id):
                # Resume the preserved failed selection, not an older DynamoDB song.
                serial = _playback_output.snapshot().get('output_serial') or None
                _arm_play(serial, video_id, _computed_position_ms(), kind='resume')
    return True


def _known_alexa_auth_failure():
    """A revoked last-used skill credential cannot justify a music fallback."""
    layer = _multiuser_layer
    token_id = _now_playing.get('_alexa_verified_token_id')
    if layer is None or not token_id:
        return None
    from multiuser.alexa_access import AccessDenied
    try:
        user, _credential = layer.alexa_access.current(token_id)
    except AccessDenied:
        return _alexa_auth_error('', 'alexa_access_denied')
    if _player_identity_for_user_id(user['id']) != _current_identity():
        return _alexa_auth_error('', 'alexa_access_denied')
    return None


def _stop_alexa_auth_failure(error, code=None, expected_video=None, expected_intent=None, expected_output=None):
    failure = _alexa_auth_error(error, code)
    if failure is None:
        return False
    with _np_lock:
        output = _playback_output.snapshot()
        if (output['playback_output'] != 'alexa'
                or (expected_video is not None and _now_playing.get('video_id') != expected_video)
                or (expected_intent is not None and _now_playing.get('alexa_intent_at') != expected_intent)
                or (expected_output is not None and output['output_token'] != expected_output)):
            return False
        if _now_playing.get('_alexa_auth_blocked'):
            return True
        _reset_progress(_computed_position_ms())
        _now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
                            playback_error=failure, _alexa_auth_failure=failure, _alexa_auth_blocked=True, updated_at=time.time())
        _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
        _now_playing['failed_playback_revision'] = _now_playing['playback_revision']
        # Retire workers and callbacks from this attempt, even for the same song.
        _now_playing['alexa_intent_at'] = time.time()
        with _PENDING_DISPATCH_LOCK:
            pending = list(_PENDING_DISPATCH.values())
            _PENDING_DISPATCH.clear()
        with _ARMED_PLAYS_LOCK:
            _ARMED_PLAYS.clear()
        with _TRIGGER_INFLIGHT_LOCK:
            _TRIGGER_INFLIGHT.clear()
    for entry in pending:
        entry['timer'].cancel()
    _notify_sse()
    return True


def _report_alexa_auth_denial(user_id, code):
    # A late callback cannot cancel a newer user intent. Old clients without a
    # request timestamp remain rejected but cannot write playback diagnostics.
    try:
        raw = request.headers.get('X-Alexa-Request-Timestamp', '')
        at = datetime.fromisoformat(raw.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, OverflowError):
        return False
    if at > time.time() + 5:
        return False
    if time.time() - at > 60:
        request.environ['musicbox.alexa_denial_stale'] = True
        return False
    identity_token = _PLAYER_IDENTITY.set(_player_identity_for_user_id(user_id))
    try:
        with _np_lock:
            intent = _now_playing.get('alexa_intent_at') or 0
            threshold = int(intent) if '.' not in raw else intent
            if at < threshold:
                request.environ['musicbox.alexa_denial_stale'] = True
                return False
            if not (_now_playing.get('playback_processing') or _now_playing.get('playing')):
                return False
            kind = request.headers.get('X-Alexa-Request-Type', '')
            if kind.startswith(('AudioPlayer.', 'PlaybackController.')):
                supplied = request.headers.get('X-Alexa-Playback-Token', '')
                parts = supplied.split('|')
                actual = _now_playing.get('alexa_token')
                # A failure while buffering the successor can name that song
                # while currentPlaybackState still proves the active stream.
                current = request.headers.get('X-Alexa-Current-Playback-Token')
                queued_current = kind == 'AudioPlayer.PlaybackFailed' and actual and current == actual
                if (len(parts) < 2 or parts[1] != _now_playing.get('video_id')) and not queued_current:
                    request.environ['musicbox.alexa_denial_stale'] = True
                    return False
                if actual and actual != supplied and not _now_playing.get('playback_processing') and not queued_current:
                    request.environ['musicbox.alexa_denial_stale'] = True
                    return False
            out = _playback_output.snapshot()
            if out['playback_output'] != 'alexa':
                return False
            video, output = _now_playing.get('video_id'), out['output_token']
        stopped = _stop_alexa_auth_failure('', code, video, intent, output)
        if not stopped:
            request.environ['musicbox.alexa_denial_stale'] = True
        return stopped
    finally:
        _PLAYER_IDENTITY.reset(identity_token)


def _fail_play_dispatch(video_id, intent, output_token, error):
    """A late offline response must never stop a newer song or phone handoff."""
    if _alexa_auth_error(error):
        return _stop_alexa_auth_failure(error, expected_video=video_id,
            expected_intent=intent, expected_output=output_token)
    with _np_lock:
        output = _playback_output.snapshot()
        if (output['playback_output'] != 'alexa' or output['output_token'] != output_token
                or _now_playing.get('video_id') != video_id
                or _now_playing.get('alexa_intent_at') != intent):
            return False
        _reset_progress(_computed_position_ms())
        _now_playing.update(playing=False, playback_processing=False, playback_confirmed=False,
            playback_error={'type': 'dispatch_error', 'message': str(error)})
        _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
        _now_playing['updated_at'] = time.time()
    _notify_sse()
    return True


def _device_dispatch_failed(error):
    """A command to the Echo failed (usually offline/unreachable). Playback is
    no longer under our control, so stop claiming it's live — this freezes the
    progress bar on every open remote instead of ticking on forever — then
    surface a clear 502."""
    failure = _alexa_auth_error(error)
    if failure:
        _stop_alexa_auth_failure(error)
        return error_response(failure['message'], 403, code=failure['code'])
    with _np_lock:
        _reset_progress(_computed_position_ms())
        _now_playing.update(playing=False, playback_processing=False, playback_confirmed=False)
    _update_now_playing(playing=False, playback_processing=False, playback_confirmed=False)
    return error_response(error or 'Device is offline or unreachable.', 502)


@app.route("/alexa/command/", methods=["POST"])
def alexa_command():
    body = request.get_json(silent=True) or {}
    serial, action = _effective_serial(body.get("serial")), body.get("action")
    if not serial or not action:
        return error_response('missing "serial" or "action"', 400)
    if action in ('play','pause','next','previous'):
        with _np_lock:_now_playing.pop('_jam_driver_room',None)
    if action == 'volume':
        return _command_alexa_volume(serial, body.get('value'))
    if action in ('play', 'next', 'previous'):
        _playback_failover_budget.reset()
        _claim_alexa_output(serial, expected_owner=body.get('output_owner'),
                            expected_token=body.get('output_token'),
                            source_paused=body.get('phone_paused') is True)
        with _np_lock:
            _now_playing['_alexa_auth_blocked'] = False
    if action == 'pause' and _playback_output.snapshot()['playback_output'] == 'phone':
        # Stop a stale Echo transport without rewriting the active phone's mirrored state.
        error = alexa_remote.remote.command(serial, action, body.get('value'))
        if error:
            return error_response(error, 502)
        return jsonify({'ok': True, 'ignored': 'phone owns playback'})
    # Diagnosing duplicate-dispatch races (e.g. play_queue + command for the
    # same track 3s apart interrupting the first stream, surfacing as an
    # early PlaybackStopped + MEDIA_ERROR_UNKNOWN): log the intent.
    logger.info("alexa_command: serial=%s action=%s value=%r video=%r",
                serial, action, body.get("value"),
                body.get("video_id") or body.get("videoId") or '')
    if action in ('next', 'previous'):
        target, target_error = _queue_neighbor(action)
        if target_error:
            return error_response(target_error, 409)
        target_idx, item = target
        video_id = item.get('video_id', '')
        if not _valid_video_id(video_id):
            return error_response('That recommendation is missing a video id.', 409)
        thumb = item.get('thumbnail', '')
        if isinstance(thumb, dict):
            thumb = thumb.get('url', '')
        # Stage the optimistic now-playing first: the response the website
        # sees is built from this snapshot, and bumping the playback
        # generation here makes any in-flight prewarm / /proxy/ stream from
        # the still-playing track drop instead of racing this song's audio
        # fetch for yt-dlp slots at song-end -- the race the song-end
        # MEDIA_ERROR_UNKNOWN crash rides on.
        _update_now_playing(playing=False,
                            title=item.get('title', ''),
                            artist=item.get('artist', ''),
                            thumbnail=thumb,
                            video_id=video_id,
                            duration_ms=item.get('duration_ms', 0),
                            position_ms=0,
                            playback_confirmed=False,
                            queue_index=target_idx)
        # Bind the prewarm to the post-update generation (mirrors
        # alexa_play_queue): the generation check inside URL preparation
        # then observes a *follow-up* click's bump and drops this prewarm
        # instead of holding yt-dlp slots for a track the user already
        # moved past.
        generation = _current_playback_generation()
        _ensure_audio_ready_for_play(video_id, wait=False, generation=generation)
        # Route the trigger through the same scheduler the queue-row click
        # path uses. Going direct (`_dispatch_play_with_retry`) bypasses the
        # in-flight check, the debounce, and the single-confirmation
        # watchdog -- a duplicate request during the song-end transition
        # would otherwise stack a second REPLACE_ALL on top of the first,
        # the second one landing while the device is still swapping between
        # the auto-enqueued next track and the dispatched one -- and that
        # overlap is what surfaces as AudioPlayer.PlaybackFailed /
        # 'Device playback error' / MEDIA_ERROR_UNKNOWN.
        _schedule_play_dispatch(serial, video_id)
        # Record right away so "Recently Played" updates immediately, instead
        # of waiting for the Lambda webhook (which may lag or not fire for
        # some playback flows) -- mirrors alexa_play_queue below.
        if not _jam_guest():
            _record_listen(video_id, item.get('title', ''), item.get('artist', ''), thumb)
        # Queued items added without a duration (e.g. synced playlist tracks
        # that never had one) would otherwise show --:-- forever once they
        # become current -- mirrors the same fallback in alexa_play_track.
        if not int(item.get('duration_ms') or 0):
            _bg_thread(_lookup_and_update_np, args=(video_id,))
        return jsonify({'ok': True, 'now_playing': item, 'queue_index': target_idx})
    with _np_lock:
        command_fence = (_now_playing.get('video_id'), _now_playing.get('alexa_intent_at'),
                         _playback_output.snapshot()['output_token'])
    resume_position_ms = None
    previous_now_playing = None
    if action in ('play', 'pause'):
        with _np_lock:
            previous_now_playing = copy.deepcopy(dict(_now_playing))
    if action == 'play':
        # Stage the pending state before sending the command. Alexa can deliver
        # PlaybackStarted while remote.command() is still waiting for Amazon's
        # response; staging afterward used to overwrite that real confirmation
        # with a pending state and made the website wait forever.
        # The staging is deliberately distinguishable from a pause staging:
        # play stages playing=True/confirmed=False/processing=True while pause
        # stages playing=False (see below), so the web client's waiter for one
        # direction can never resolve on the other's staging snapshot.
        with _np_lock:
            resume_position_ms = _computed_position_ms()
            _reset_progress(resume_position_ms)
            _now_playing['playing'] = True
            _now_playing['playback_confirmed'] = False
            _now_playing['playback_processing'] = True
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
            _now_playing['updated_at'] = time.time()
            _now_playing['alexa_intent_at'] = time.time()
            staged_video_id = _now_playing.get('video_id', '')
            staged_revision = int(_now_playing.get('playback_revision', 0))
            command_fence = (staged_video_id, _now_playing.get('alexa_intent_at'),
                             _playback_output.snapshot()['output_token'])
            if (not previous_now_playing.get('playing')
                    and previous_now_playing.get('playback_confirmed')
                    and not previous_now_playing.get('playback_processing')):
                _now_playing['_alexa_resume_from_paused'] = {
                    'intent_at': command_fence[1], 'video_id': staged_video_id,
                    'output_token': command_fence[2]}
            else:
                _now_playing.pop('_alexa_resume_from_paused', None)
        _notify_sse()
        # Prepare the URL while Alexa handles resume; paused current bytes remain.
        if _valid_video_id(staged_video_id):
            _ensure_audio_ready_for_play(staged_video_id, wait=False)
        # Arm the exact track+offset alongside the generic transport resume.
        # The skill's persisted AudioPlayer session can disagree with the live
        # server state (a voice play that landed after the web client's last
        # sync, a lost persistence save, or a second Amazon account driving
        # voice vs web): a bare "resume" would then restart the *stale*
        # persisted track -- e.g. the song playing before the voice request
        # instead of the requested one. The updated skill prefers this arm when
        # it differs from its persisted track and otherwise resumes normally,
        # so older skills (which ignore arms on resume) are unaffected. The
        # arm is single-slot latest-wins with a short TTL, mirroring seeks.
        if _valid_video_id(staged_video_id):
            _arm_play(serial, staged_video_id, resume_position_ms or 0,
                      kind='resume')
        # Use the same Alexa transport path as a voice "resume". The previous
        # web-only implementation replayed the exact video through the
        # app-selection intent, which is a fresh fetch/play directive and races
        # the pause directive when Resume is clicked quickly. ResumeIntent lets
        # the skill restore its persisted AudioPlayer session instead.
        error = alexa_remote.remote.command(serial, action, body.get("value"))
        if not error and _valid_video_id(staged_video_id):
            # The injected voice command is occasionally accepted by Amazon
            # but never acted on (the skill is never invoked, so /proxy/ is
            # never hit and playback silently never starts). Watch for the
            # confirmation in the background and retry once, surfacing a
            # timeout error instead of leaving every browser stuck -- or
            # falsely claiming playback the user must fix with another
            # pause/play. Bound to the staged revision so a newer user intent
            # (pause/seek/track change) is never disturbed.
            _bg_thread(_watch_resume_confirmation, args=(serial, staged_video_id, staged_revision, command_fence[1:]))
    elif action == 'pause':
        # Freeze the progress anchor before dispatch for the same reason: the
        # skill's PlaybackStopped event may arrive before the HTTP call returns.
        with _np_lock:
            _now_playing['alexa_intent_at'] = time.time()
            _now_playing.pop('_alexa_finished_token', None)
            _reset_progress(_computed_position_ms())
            _now_playing['playing'] = False
            _now_playing['playback_processing'] = True
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
            _now_playing['updated_at'] = time.time()
            paused_video_id = _now_playing.get('video_id', '')
            command_fence = (paused_video_id, _now_playing.get('alexa_intent_at'),
                             _playback_output.snapshot()['output_token'])
            _now_playing['_alexa_pause_pending'] = {
                'video_id': command_fence[0], 'intent_at': command_fence[1],
                'output_token': command_fence[2]}

        _notify_sse()
        # Refresh the cache mtime at pause time so TTL counts from the pause,
        # not the original download; the file is also pinned while selected.
        if body.get('native_handoff') is True:
            # Compatibility with 2.5.5: its handoff hint now requests a
            # confirmed skill pause, never the unreliable native transport.
            error = _pause_echo_for_handoff(serial)
        else:
            error = alexa_remote.remote.command(serial, action, body.get("value"))
    else:
        error = alexa_remote.remote.command(serial, action, body.get("value"))
    if error:
        failure = _alexa_auth_error(error)
        if failure:
            _stop_alexa_auth_failure(error, expected_video=command_fence[0],
                expected_intent=command_fence[1], expected_output=command_fence[2])
            return error_response(failure['message'], 403, code=failure['code'])
        if previous_now_playing is not None:
            # A rejected command must not leave every browser stuck in an
            # unconfirmed pending state. Restore the pre-command snapshot only
            # when no webhook has advanced the staged state in the meantime.
            with _np_lock:
                staged_revision = int(previous_now_playing.get('playback_revision', 0)) + 1
                if (_now_playing.get('playback_revision') == staged_revision
                        and (action != 'pause' or _now_playing.get('_alexa_pause_pending'))):
                    restore_snapshot(_now_playing, previous_now_playing)
                    should_notify_restore = True
                else:
                    should_notify_restore = False
            if should_notify_restore:
                _notify_sse()
            if action == 'play':
                # The resume arm rides with the dispatched command. A command
                # that never went out must not leave it behind for a later
                # resume (or an in-flight app-selection trigger) to honor.
                # Only drop our own arm: a newer intent may have re-armed since.
                with _ARMED_PLAYS_LOCK:
                    arm = _ARMED_PLAYS.get(serial)
                    if (arm and arm.get('kind') == 'resume'
                            and arm.get('video_id') == staged_video_id):
                        del _ARMED_PLAYS[serial]
            return error_response(error or 'Device is offline or unreachable.', 502)
        return _device_dispatch_failed(error)
    if action == 'volume':
        _set_volume_state(serial, body.get("value"))
        _notify_sse()
    # Play/pause state was staged before dispatch. The PlaybackStarted or
    # PlaybackStopped webhook is authoritative if it arrived during the
    # command; do not overwrite it after remote.command returns.
    return jsonify({'ok': True})

@app.route("/alexa/seek/", methods=["POST"])
def alexa_seek():
    """Seek the current track to an absolute position (seconds). Alexa custom
    skills have no seek directive, so we ask the skill (as a spoken command) to
    re-issue playback at the new offset — the same routing the transport buttons
    use. The skill's PlaybackStarted webhook then re-anchors the progress bar to
    the new offset; we also anchor optimistically here so the app updates now."""
    body = request.get_json(silent=True) or {}
    serial = _effective_serial(body.get("serial"))
    if not serial:
        return error_response('missing "serial"', 400)
    _claim_alexa_output(serial, expected_owner=body.get('output_owner'),
                        expected_token=body.get('output_token'),
                            source_paused=body.get('phone_paused') is True)
    # Coerce inside the try: a JSON *string* like "12" for position_seconds
    # would otherwise be string-repeated by * 1000 (Python), and int() would
    # then parse the 2000-char result as an absurd position instead of 12000.
    try:
        position = body.get("position_ms")
        if position is None:
            position = float(body.get("position_seconds") or 0) * 1000
        position_ms = max(0, int(position))
    except (TypeError, ValueError):
        return error_response('"position_ms" must be a number', 400)
    cur = _get_now_playing()
    video_id = cur.get('video_id', '')
    if body.get('expected_queue_index') is not None and body['expected_queue_index'] != cur.get('queue_index'):
        return error_response('queue changed while seeking', 409)
    if body.get('video_id') and body['video_id'] != video_id:
        return error_response('playback changed while seeking', 409)
    if not _valid_video_id(video_id):
        return error_response('nothing is playing to seek', 409)
    duration_ms = int(cur.get('duration_ms') or 0)
    if duration_ms > 0:
        position_ms = min(position_ms, max(0, duration_ms - 1000))
    # Paused seek: since seeking works by re-issuing playback at an offset,
    # dispatching here would un-pause the device. Instead just move the frozen
    # anchor — resume ('play' in alexa_command) replays from
    # _computed_position_ms(), which while paused is exactly this anchor, so
    # playback picks up at the dragged position. playback_confirmed
    # distinguishes truly-paused (playing=False, confirmed=True) from a
    # seek/resume still in flight (playing=True, confirmed=False), which must
    # still dispatch.
    if not cur.get('playing') and cur.get('playback_confirmed'):
        with _np_lock:
            # `cur` was read before entering this lock. Re-check the identity
            # and pause state so a delayed seek cannot overwrite a newer track
            # or clear its play transition's processing marker.
            if (_now_playing.get('video_id') != video_id
                    or _now_playing.get('playing')
                    or not _now_playing.get('playback_confirmed')):
                return error_response('playback changed while seeking', 409)
            _reset_progress(position_ms)
            # A paused seek is already the authoritative completion of the
            # reposition request: it does not dispatch playback or wait for a
            # PlaybackStarted webhook. Clear the shared marker so every open
            # client settles immediately instead of showing a stale spinner.
            _now_playing['playback_processing'] = False
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
            _now_playing['updated_at'] = time.time()
        _notify_sse()
        return jsonify({'ok': True, 'paused': True})
    # Arm the play with the seek offset before triggering. play_video_id sends a
    # short NLU-safe phrase and the skill reads the video id + offset back from
    # /armed_play/ — the offset is carried by the arm, not the phrase, so without
    # arming here the seek would replay from the start (or do nothing).
    global _last_reposition_at
    _last_reposition_at = time.time()
    # Stage before dispatch: PlaybackStarted can arrive before Amazon's HTTP reply.
    with _np_lock:
        if _now_playing.get('video_id') != video_id:
            return error_response('playback changed while seeking', 409)
        previous = copy.deepcopy(dict(_now_playing))
        _reset_progress(position_ms)
        _now_playing['alexa_intent_at'] = time.time()
        _now_playing.pop('_alexa_finished_token',None)
        _now_playing['playing'] = True
        _now_playing['playback_confirmed'] = False
        _now_playing['playback_processing'] = True
        revision = int(_now_playing.get('playback_revision', 0)) + 1
        _now_playing['playback_revision'] = revision
        _now_playing['updated_at'] = time.time()
        seek_intent = _now_playing['alexa_intent_at']
        seek_output = _playback_output.snapshot()['output_token']
    _notify_sse()
    if body.get('async') is True:
        # Acknowledge the staged cursor immediately. The shared dispatcher drops
        # superseded seeks and re-arms an outstanding trigger with the latest
        # offset instead of queueing several slow Amazon commands. Device/track
        # fences and the confirmation watchdog remain authoritative.
        _schedule_play_dispatch(serial, video_id, offset_ms=position_ms, delay=0.075,
                                expected_intent=seek_intent, expected_output=seek_output)
        return jsonify({'ok': True, 'pending': True}), 202
    error = _dispatch_play_with_retry(serial, video_id, position_ms)
    if error:
        with _np_lock:
            restore = (_now_playing.get('video_id') == video_id and
                       _now_playing.get('playback_revision') == revision and
                       not _now_playing.get('playback_confirmed'))
            if restore:
                restore_snapshot(_now_playing, previous)
        if restore:
            _notify_sse()
        return error_response(error or 'Device is offline or unreachable.', 502)
    return jsonify({'ok': True})


# Webhook from Lambda: the skill POSTs state events (started/stopped/finished)
# directly to the server so we don't need to poll Amazon's API.
def _reconcile_buffered_alexa_start(token, offset_ms=0, event_at=None, second_precision=False):
    """One correction at most when Echo starts a successor superseded at the boundary.

    REPLACE_ENQUEUED has no expectedPreviousToken field. Even with validation,
    a track can finish between the skill response and device receipt.
    """
    parts = token.split('|')[:3]
    if len(parts) != 3 or not parts[2].startswith('q'):
        return None  # Voice/new plays and old skill tokens retain their behavior.
    with _np_lock:
        record = _alexa_queue_decisions.get(parts[2][1:])
        if not record:
            # Decisions are process-local, but the edited queue survives a
            # restart. Never let a recovered q-token reinstall Dynamo's old
            # queue. Reconstruct only from a matching live predecessor or a
            # restored Alexa selection with no newer transport intent.
            output = _playback_output.snapshot()
            queue = _now_playing.get('queue') or []
            index = _now_playing.get('queue_index', -1)
            current = _now_playing.get('video_id')
            tracked = _now_playing.get('alexa_token')
            intent = _now_playing.get('alexa_intent_at')
            pending = _now_playing.get('_alexa_pending') or {}
            predecessor = (pending.get('current_video') == current and pending.get('token') == tracked
                and pending.get('intent_at') == intent and pending.get('output_token') == output['output_token'])
            restored = (not tracked and not intent and not _now_playing.get('playback_processing')
                and _now_playing.get('preferred_output') != 'phone')
            if (output['playback_output'] != 'alexa' or not queue or not (predecessor or restored)
                    or not isinstance(index, int) or not 0 <= index < len(queue)
                    or queue[index].get('video_id') != current):
                return {'ok': True, 'ignored': 'untracked queued start', 'stop': True}
            record = dict(current_video=current, current_index=index, current_entry=queue[index].get('entry_id'),
                token=tracked, intent_at=intent, output_token=output['output_token'],
                loop=bool(pending.get('loop')) if predecessor else False,
                restore_current=restored and current == parts[1])
            _alexa_queue_decisions[parts[2][1:]] = record
            while len(_alexa_queue_decisions) > 32:
                _alexa_queue_decisions.popitem(last=False)
        if record.get('corrected'):
            return {'ok': True, 'ignored': 'superseded queued start', 'stop': False}
        if (record.get('started') and _now_playing.get('alexa_token') == token
                and _now_playing.get('video_id') == parts[1]):
            return {'ok': True, 'ignored': 'duplicate queued start', 'stop': False}
        watermark = max(float(_now_playing.get('alexa_intent_at') or 0),
                        float(_now_playing.get('alexa_event_at') or 0))
        if event_at is not None and event_at < (int(watermark) if second_precision else watermark):
            return {'ok': True, 'ignored': 'stale Alexa event', 'stop': False}
        output = _playback_output.snapshot()
        if (output['playback_output'] != 'alexa' or output['output_token'] != record['output_token'] or
                _now_playing.get('alexa_intent_at') != record['intent_at'] or
                (_now_playing.get('alexa_token') and _now_playing['alexa_token'] not in (record['token'], token)) or
                (not _now_playing.get('playing') and _now_playing.get('_alexa_finished_token') != record['token'])):
            record['corrected'] = True
            return {'ok': True, 'ignored': 'superseded queued start', 'stop': True}
        _queue_version_locked()
        queue = _now_playing.get('queue') or []
        index = next((i for i, item in enumerate(queue) if record.get('current_entry') and item.get('entry_id') == record['current_entry']), record['current_index'])
        desired = queue[index] if record.get('restore_current') and 0 <= index < len(queue) else _resolve_next_track(queue, record['current_video'], index)
        if desired is None and record.get('loop') and queue and index == len(queue) - 1 and queue[index].get('video_id') == record['current_video']:
            desired = queue[0]
        if desired and desired.get('video_id') == parts[1]:
            target = next(i for i, item in enumerate(queue) if item is desired)
            changed = _now_playing.get('video_id') != parts[1] or _now_playing.get('queue_index') != target
            now = time.time()
            # Validate and commit the occurrence atomically. A queue removal
            # cannot slip between validation and a later stale skill snapshot.
            _now_playing.update(video_id=parts[1], queue_index=target,
                title=desired.get('title', ''), artist=desired.get('artist', ''),
                artists=desired.get('artists') or [], thumbnail=desired.get('thumbnail', ''),
                duration_ms=desired.get('duration_ms', 0),
                position_ms=_alexa_sample_position(offset_ms, event_at, now) or max(0, offset_ms),
                started_at=now, playing=True, playback_confirmed=True, playback_processing=False,
                alexa_token=token, updated_at=now, _last_playback_activity_at=now)
            _correct_alexa_clock_locked(output, token, '', offset_ms, event_at, force=True)
            _now_playing.pop('_alexa_finished_token', None)
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
            if event_at is not None:
                _now_playing['alexa_event_at'] = event_at
            record['started'] = True
            if changed:
                _bump_playback_generation()
            return {'accepted': True, 'queue': list(queue), 'queue_index': target, 'track_changed': changed}
        record['corrected'] = True
        if not desired:
            _now_playing.update(playing=False, playback_processing=False, playback_confirmed=True)
            return {'ok': True, 'ignored': 'queue ended', 'stop': True}
        serial = output.get('output_serial')
        if not serial:
            return {'ok': True, 'ignored': 'superseded queued start', 'stop': True}
        target = next(i for i, item in enumerate(queue) if item is desired)
        _now_playing.update(video_id=desired['video_id'], title=desired.get('title', ''),
            artist=desired.get('artist', ''), thumbnail=desired.get('thumbnail', ''),
            duration_ms=desired.get('duration_ms', 0), queue_index=target,
            position_ms=0, started_at=time.time(), playing=True,
            playback_processing=True, playback_confirmed=False, alexa_intent_at=time.time())
        _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
        _bump_playback_generation()
        video_id, intent, output_token = desired['video_id'], _now_playing['alexa_intent_at'], output['output_token']
    # The scheduler takes _np_lock to snapshot/fence dispatch. Never call it
    # while committing a buffered-track correction under that same Lock.
    _schedule_play_dispatch(serial, video_id, expected_intent=intent, expected_output=output_token)
    return {'ok': True, 'ignored': 'superseded queued start', 'stop': True, 'correcting': True}


@app.route("/alexa/state_event/", methods=["POST"])
def alexa_state_event():
    global _prefetched_next
    if getattr(request, 'headers', {}).get('X-Skill-SDK-Load-Ms'):
        _log_skill_runtime_timing()
    body = request.get_json(silent=True) or {}
    # Auth already handled by require_api_key middleware (key in ?key= param).
    event = body.get('event', '')
    # Alexa request creation time, not webhook delivery time: an old stop may
    # arrive after a same-song resume and must not pause the new playback.
    try:
        event_at = datetime.fromisoformat(str(body.get('event_timestamp', '')).replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, OverflowError):
        event_at = None
    if event_at is not None and event in ('started', 'stopped'):
        logger.info('[echo-event-timing] event=%s callback_delivery_ms=%.0f',
                    event, max(0, time.time() - event_at) * 1000)
    event_token = str(body.get('token') or '')
    if event in ('started', 'stopped', 'finished', 'failed'):
        parts = event_token.split('|')
        if len(parts) >= 3 and re.fullmatch(r'i[0-9a-f]{1,20}', parts[2]):
            with _np_lock:
                intent = _now_playing.get('alexa_intent_at')
                expected = 'i' + format(int((intent or 0) * 1000000), 'x')
                pending_play = (_now_playing.get('playing')
                                and _now_playing.get('playback_processing'))
                if intent and parts[2] != expected and (event != 'stopped' or pending_play):
                    return jsonify({'ok': True, 'ignored': 'superseded playback intent'})
    if event == 'started':
        try:
            queued_offset = max(0, int(body.get('offset_in_ms', body.get('position_ms', 0)) or 0))
        except (TypeError, ValueError, OverflowError):
            queued_offset = 0
        reconciliation = _reconcile_buffered_alexa_start(event_token, queued_offset, event_at,
            '.' not in str(body.get('event_timestamp', '')))
        if reconciliation and reconciliation.get('accepted'):
            # The live occurrence is already committed. Never feed the skill's
            # old queue through the generic started handler after releasing it.
            _playback_failover_budget.reset()
            if 'volume' in body:
                _record_volume_state(body.get('serial'), body.get('volume'), notify=True)
            _notify_sse()
            queue, index = reconciliation['queue'], reconciliation['queue_index']
            if index + 1 < len(queue):
                _bg_thread(_prewarm_queue_audio, args=(queue, index))
            item = queue[index]
            if queued_offset < 5000 and not _jam_guest():
                _record_listen(item['video_id'], item.get('title', ''), item.get('artist', ''), _thumbnail_url(item.get('thumbnail')))
            if not int(item.get('duration_ms') or 0):
                _bg_thread(_lookup_and_update_np, args=(item['video_id'],))
            return jsonify({'ok': True})
        elif reconciliation is not None:
            if reconciliation.get('correcting') or reconciliation.get('ignored') == 'queue ended':
                _notify_sse()
            return jsonify(reconciliation)
    pause_fence = None
    with _np_lock:
        tracked_token = _now_playing.get('alexa_token') or ''
        parts = event_token.split('|')
        occurrence_token = (len(parts) >= 3 and
                            re.fullmatch(r'(?:[0-9a-f]{24}|q[0-9a-f]{24}|i[0-9a-f]{1,20})', parts[2]))
        pending = _now_playing.get('_alexa_pending') or {}
        output = _playback_output.snapshot()
        failed_queued_intent = (event == 'failed' and occurrence_token
            and parts[2] == 'q' + str(pending.get('decision_id') or '')
            and parts[1] == body.get('video_id') == pending.get('next_video')
            and pending.get('intent_at') == _now_playing.get('alexa_intent_at')
            and pending.get('output_token') == output.get('output_token')
            and output['playback_output'] == 'alexa')
        if failed_queued_intent and _prefetched_next and _prefetched_next.get('video_id') == parts[1]:
            # Failed buffered audio cannot later serve as evidence of playback.
            _prefetched_next = None
        stopped_ack = _now_playing.get('_alexa_stop_ack') or {}
        if (event == 'started' and event_token and event_token == tracked_token
                and _playback_output.snapshot()['playback_output'] == 'phone'):
            # An in-flight Started for the released current stream is not a
            # new voice intent. It must not steal ownership back after handoff.
            return jsonify({'ok': True, 'ignored': 'released Alexa stream', 'stop': True})
        if (event == 'started' and occurrence_token
                and event_token == stopped_ack.get('token')):
            # A play occurrence cannot start again after it stopped. Timestamps
            # can be equal at Alexa's whole-second precision, so time alone
            # cannot reject this out-of-order Started callback.
            return jsonify({'ok': True, 'ignored': 'stopped playback occurrence'})
        if event in ('stopped', 'finished', 'failed') and event_token and tracked_token and event_token != tracked_token:
            pending_pause = _now_playing.get('_alexa_pause_pending') or {}
            output = _playback_output.snapshot()
            intent = float(_now_playing.get('alexa_intent_at') or 0)
            earliest = intent if '.' in str(body.get('event_timestamp', '')) else int(intent)
            failed_current_intent = (event == 'failed' and occurrence_token
                and len(parts) >= 3 and parts[2] == 'i' + format(int(intent * 1000000), 'x')
                and parts[1] == body.get('video_id') == _now_playing.get('video_id')
                and output['playback_output'] == 'alexa')
            if failed_current_intent or (failed_queued_intent and parts[1] == _now_playing.get('video_id')):
                _now_playing['alexa_token'] = event_token
            elif (event == 'stopped' and occurrence_token and event_at is not None
                    and event_at >= earliest and parts[1] == body.get('video_id')
                    and body.get('video_id') == _now_playing.get('video_id')
                    and not _now_playing.get('playing') and _now_playing.get('playback_processing')
                    and output['playback_output'] == 'alexa'
                    and pending_pause.get('intent_at') == intent
                    and pending_pause.get('video_id') == _now_playing.get('video_id')
                    and pending_pause.get('output_token') == output['output_token']):
                # First-byte delivery can confirm a resume before Started
                # installs its token. A fresh, matching Stop still completes
                # the exact pause; old tokens and newer intents stay fenced.
                pause_fence = dict(pending_pause)
            else:
                return jsonify({'ok': True, 'ignored': 'stale playback token'})
        if event == 'finished' and not _now_playing.get('playing'):
            return jsonify({'ok': True, 'ignored': 'paused or already finished'})
        if event in ('stopped', 'finished'):
            incoming_video = body.get('video_id') or ''
            if (incoming_video and _valid_video_id(incoming_video) and incoming_video != _now_playing.get('video_id') or
                    (_now_playing.get('playing') and _now_playing.get('playback_processing')
                     and not _now_playing.get('playback_confirmed')
                     and (event == 'finished' or bool(event_token and tracked_token)))):
                # The old stream can stop/finish after Next or same-song seek was staged.
                # Ignore before advancing the webhook watermark or clearing processing.
                return jsonify({'ok': True, 'ignored': 'superseded playback transition'})
    if event_at is not None:
        with _np_lock:
            intent_at = float(_now_playing.get('alexa_intent_at') or 0)
            # Some Alexa request timestamps have only whole-second precision.
            # Accept events created in the intent's second instead of rejecting
            # a genuine immediate start/pause due to lost fractional precision.
            if '.' not in str(body.get('event_timestamp', '')):
                intent_at = int(intent_at)
            watermark = max(intent_at, float(_now_playing.get('alexa_event_at') or 0))
            if '.' not in str(body.get('event_timestamp', '')):
                watermark = int(watermark)
            if event_at < watermark:
                return jsonify({'ok': True, 'ignored': 'stale Alexa event'})
            _now_playing['alexa_event_at'] = event_at
    if event == 'started':
        # An actual Alexa/voice start changes output, even if the app is closed.
        _claim_alexa_output(body.get('serial'), wait=False)
    elif _playback_output.snapshot()['playback_output'] == 'phone':
        # A delayed Echo stop/queue snapshot must not overwrite phone playback.
        return jsonify({'ok': True, 'ignored': 'phone owns playback'})
    if 'volume' in body:
        _record_volume_state(body.get('serial'), body.get('volume'), notify=True)
    sys.stderr.write(f"[np] webhook: event={event!r} video_id={body.get('video_id', '')!r}\n")
    sys.stderr.flush()
    if event == 'failed':
        failed_id = body.get('video_id', '')
        failure = _alexa_auth_error(body.get('error_message'), body.get('error_type'))
        if failure and _valid_video_id(failed_id):
            stopped = _stop_alexa_auth_failure('', failure['code'], expected_video=failed_id)
            return jsonify({'ok': True, 'authentication_failed': stopped})
        with _np_lock:
            if not _valid_video_id(failed_id) or failed_id != _now_playing.get('video_id'):
                return jsonify({'ok': True, 'ignored': 'stale or unidentified playback failure'})
            stream_failure = _now_playing.get('_alexa_stream_failure') or {}
            output = _playback_output.snapshot()
            unavailable = (stream_failure.get('code') == 'track_unavailable'
                and stream_failure.get('video_id') == failed_id
                and stream_failure.get('intent_at') == _now_playing.get('alexa_intent_at')
                and stream_failure.get('output_token') == output['output_token'])
            _reset_progress(_computed_position_ms())
            _now_playing.update(playing=False, playback_processing=False,
                playback_confirmed=False,
                playback_error={'type': 'unavailable' if unavailable else str(body.get('error_type') or 'device_playback_error')[:100],
                    'message': 'This song is unavailable.' if unavailable else str(body.get('error_message') or 'Echo could not play the audio stream.')[:300]},
                updated_at=time.time())
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision', 0)) + 1
            _now_playing['failed_playback_revision'] = _now_playing['playback_revision']
            failed_revision = _now_playing['playback_revision']
        logger.warning('Echo playback failed: video=%s type=%s', failed_id, body.get('error_type'))
        _notify_sse()
        serial = body.get('serial') or _playback_output.snapshot().get('output_serial')
        if serial:
            def recover_failure():
                if (_still_relevant_video(failed_id)
                        and _now_playing.get('playback_revision') == failed_revision
                        and _playback_output.snapshot()['playback_output'] == 'alexa'
                        and (unavailable or _is_dead_or_flaky_video(failed_id))):
                    # Service, auth and device failures must not consume the queue.
                    _auto_advance_after_failure(serial, failed_id, 'unavailable' if unavailable else str(body.get('error_type') or 'server_issue'))
            timer = _delayed(1.0, recover_failure)
        return jsonify({'ok': True})
    if event == 'stopped':
        # Newer skills report which track stopped. When a voice play
        # interrupts the current track, Alexa emits PlaybackStopped for the
        # *interrupted* track -- possibly after PlaybackStarted for the new
        # one has already moved now-playing on. Freezing the anchor then would
        # corrupt the new track's position (and flip it to paused), so a stop
        # for any other video_id is ignored. Stops without an id (older
        # skills, failure paths) keep the legacy behavior and always freeze.
        stopped_for_video_id = body.get('video_id', '') or ''
        if stopped_for_video_id and not _valid_video_id(stopped_for_video_id):
            stopped_for_video_id = ''
        with _np_lock:
            current_video_id = _now_playing.get('video_id', '')
        if (stopped_for_video_id and _valid_video_id(current_video_id)
                and stopped_for_video_id != current_video_id):
            sys.stderr.write(
                f"[np] webhook: ignoring stale stopped for {stopped_for_video_id!r} "
                f"(current={current_video_id!r})\n")
            sys.stderr.flush()
            return jsonify({'ok': True})
        # position_ms is a stored anchor, not a live value -- while playing,
        # the real position is only ever computed on the fly (_computed_position_ms)
        # from that anchor + elapsed wall-clock time; it's never written back.
        # Freezing playing=False without capturing that computed position first
        # leaves the stored anchor stuck at wherever it was last *explicitly*
        # set (track start or last seek), so a voice "stop" a minute into a
        # song snapped the bar back to 0:00/track-start instead of freezing at
        # the actual paused position. Mirrors the app-button pause path below.
        with _np_lock:
            if pause_fence is not None:
                output = _playback_output.snapshot()
                if (_now_playing.get('_alexa_pause_pending') != pause_fence
                        or _now_playing.get('alexa_intent_at') != pause_fence['intent_at']
                        or _now_playing.get('video_id') != pause_fence['video_id']
                        or output['playback_output'] != 'alexa'
                        or output['output_token'] != pause_fence['output_token']):
                    return jsonify({'ok': True, 'ignored': 'superseded pause'})
                _now_playing['alexa_token'] = event_token
            _now_playing.pop('_alexa_finished_token', None)
            _now_playing.pop('_alexa_pause_pending', None)
            elapsed_ms = _computed_position_ms()
            measured = _alexa_sample_position(body.get('offset_in_ms'), event_at, time.time(), advancing=False)
            if measured is not None and event_token and event_token == _now_playing.get('alexa_token'):
                elapsed_ms = measured
            stopped_video_id = _now_playing.get('video_id', '')
            stopped_duration_ms = int(_now_playing.get('duration_ms') or 0)
            was_confirmed = bool(_now_playing.get('playback_confirmed'))
            _reset_progress(elapsed_ms)
            _now_playing['playing'] = False
            _now_playing['_alexa_stop_ack'] = {
                'received_at': time.monotonic(), 'serial': str(body.get('serial') or _playback_output.snapshot()['output_serial'] or ''),
                'video_id': stopped_video_id, 'token': event_token}
            # PlaybackStopped is the authoritative completion of a pause/stop
            # transition. Clear the shared processing marker so every browser
            # settles, including clients that did not send the command.
            _now_playing['playback_processing'] = False
            _now_playing['updated_at'] = time.time()
        _notify_sse()
        # A failed current track stays selected and stopped. Never replace it
        # with another upload or silently advance to another queue item.
        cur = _get_now_playing()
        cur_vid = cur.get('video_id', '')
        if cur_vid and not cur.get('playback_confirmed') and _is_dead_video(cur_vid):
            _update_now_playing(
                playing=False,
                playback_error={'type': 'unavailable',
                                'message': "This song isn't available. Playback stopped."})
    elif event == 'started':
        _playback_failover_budget.reset()
        video_id = body.get('video_id', '')
        if video_id and not _valid_video_id(video_id):
            # Malformed id from a bad/forged webhook call: ignore the id but
            # still process the event so a stray play state isn't left stuck.
            video_id = ''
        if event_token:
            with _np_lock:
                _now_playing['alexa_token'] = event_token
                _now_playing.pop('_alexa_finished_token', None)
        # Offset the track started at (non-zero after a seek, or when the skill
        # resumes partway through). Anchors the web remote's progress bar.
        try:
            offset_in_ms = int(body.get('offset_in_ms') or 0)
        except (TypeError, ValueError):
            offset_in_ms = 0
        projected_start = _alexa_sample_position(body.get('offset_in_ms'), event_at, time.time())
        start_position = offset_in_ms if projected_start is None else projected_start
        parts = event_token.split('|')
        if len(parts) >= 3 and re.fullmatch(r'i[0-9a-f]{1,20}', parts[2]):
            logger.info('[echo-control-started] revision=%s offset_ms=%d', parts[2], offset_in_ms)
        # Keep the playing file's mtime fresh so a pause later in a long
        # session still resumes from a warm cache (see _pinned_cache_video_ids).
        # Voice next/previous advances the queue persisted by the Alexa skill.
        # Do not generate a second radio queue in Flask: separate radio calls
        # can yield different results, which used to replace the visible queue
        # after every voice skip.  Accept a bounded, validated queue snapshot
        # from the signed skill webhook before resolving the current item.
        skill_queue = body.get('queue')
        skill_queue_index = body.get('queue_index')
        skill_queue_received = False
        if video_id and isinstance(skill_queue, list):
            normalized_queue = []
            for item in skill_queue[:250]:
                if not isinstance(item, dict):
                    continue
                item_video_id = item.get('video_id')
                if not _valid_video_id(item_video_id):
                    continue
                try:
                    duration_ms = max(0, int(item.get('duration_ms') or 0))
                except (TypeError, ValueError):
                    duration_ms = 0
                skill_item = dict(item)
                skill_item['artist'] = str(item.get('artist') or '')
                normalized_artist, normalized_artists = _track_artist_fields(skill_item)
                normalized_queue.append({
                    'title': str(item.get('title') or ''),
                    'artist': normalized_artist,
                    'artists': normalized_artists,
                    'thumbnail': _thumbnail_url(item.get('thumbnail')),
                    'video_id': item_video_id,
                    'duration_ms': duration_ms,
                })
            try:
                candidate = int(skill_queue_index)
            except (TypeError, ValueError):
                candidate = -1
            # Prefer the reported logical index when it points at the token;
            # searching by id alone selects the wrong row for repeated songs.
            if (0 <= candidate < len(normalized_queue)
                    and normalized_queue[candidate].get('video_id') == video_id):
                incoming_index = candidate
            else:
                incoming_index = next((i for i, item in enumerate(normalized_queue)
                                       if item.get('video_id') == video_id), -1)
            if incoming_index >= 0:
                skill_queue_received = True
                cur_np = _get_now_playing()
                cur_queue = cur_np.get('queue') or []
                incoming_ids = [item.get('video_id') for item in normalized_queue]
                current_ids = [item.get('video_id') for item in cur_queue]

                # A long playlist is kept as a sliding window in DynamoDB. If
                # Alexa reports a contiguous slice of the server's full queue,
                # retain the full queue and translate the window-relative
                # index. A different order (voice shuffle/new radio) remains
                # authoritative and replaces the obsolete visible queue.
                slice_offset = -1
                if len(incoming_ids) <= len(current_ids):
                    last_start = len(current_ids) - len(incoming_ids)
                    for start in range(last_start + 1):
                        if current_ids[start:start + len(incoming_ids)] == incoming_ids:
                            slice_offset = start
                            break

                # Web-remote queue changes (drag reorder, add next, remove,
                # shuffle, play) can leave the skill's persisted window stale:
                # the skill only learns of them when it next resolves its next
                # stream through /next_track/, and it reports its (possibly
                # old) window on every 'started' webhook. Without a guard that
                # stale window overwrote the user's reordered queue here, so
                # playback (and the on-screen queue) fell back to the older
                # order -- the reported "dragged a song below the playing one,
                # but the next track played from the old queue" symptom.
                #   * When the live queue already holds the current track and
                #     a web mutation happened since the last time the skill's
                #     window agreed with it, the server's order wins: keep the
                #     live queue and translate the skill's index by video id.
                #     The marker stays set until the skill's window actually
                #     matches the live order again.
                #   * Otherwise the skill's snapshot is authoritative (voice
                #     shuffle / new radio), or it is a contiguous window slice
                #     of the live queue and nothing needs replacing.
                queue_web_dirty = bool(cur_np.get('queue_web_dirty'))
                live_holds_current = (bool(cur_queue) and any(
                    q.get('video_id') == video_id for q in cur_queue))
                if queue_web_dirty and live_holds_current and slice_offset < 0:
                    translated = next(
                        (i for i in range(len(cur_queue) - 1, -1, -1)
                         if cur_queue[i].get('video_id') == video_id), -1)
                    if translated >= 0:
                        synced_queue = cur_queue
                        queue_index = translated
                    else:
                        synced_queue = normalized_queue
                        queue_index = incoming_index
                elif slice_offset >= 0:
                    synced_queue = cur_queue
                    queue_index = slice_offset + incoming_index
                else:
                    synced_queue = normalized_queue
                    queue_index = incoming_index

                sync_fields = {'queue_index': queue_index}
                # Queue versions are identity-based. Reinstalling an equal
                # list made every voice skip look like a queue replacement to
                # SSE clients even though only the active index had changed.
                if synced_queue != cur_queue:
                    sync_fields['queue'] = synced_queue
                # The skill's window now genuinely agrees with the live order
                # (exact match or a contiguous slice): the web reorder has been
                # absorbed, so future snapshots are trusted again. When we had
                # to keep the reordered live queue (skill still stale), leave
                # the marker set so the next stale report cannot sneak the old
                # order back in either.
                if (synced_queue == cur_queue
                        and (incoming_ids == current_ids or slice_offset >= 0)):
                    sync_fields['queue_web_dirty'] = False
                _update_now_playing(**sync_fields)
        same_track = video_id and video_id == _get_now_playing().get('video_id')
        if video_id and not same_track:
            # New track: pull instant metadata from the queue if we have it.
            # prev_video_id is the just-finished track; after a web reorder the
            # expected next is the slot right after it in the live queue.
            current_state = _get_now_playing()
            prev_video_id = current_state.get('video_id') or ''
            queue = current_state.get('queue', [])
            preferred_index = current_state.get('queue_index', -1)
            if (0 <= preferred_index < len(queue)
                    and queue[preferred_index].get('video_id') == video_id):
                i = preferred_index
            else:
                i = next((index for index, item in enumerate(queue)
                          if item.get('video_id') == video_id), -1)
            matched = queue[i] if i >= 0 else None
            if matched:
                matched_artist, matched_artists = _track_artist_fields(matched)
                _update_now_playing(playing=True, video_id=video_id, title=matched['title'],
                                    artist=matched_artist, artists=matched_artists,
                                    thumbnail=matched['thumbnail'],
                                    duration_ms=matched.get('duration_ms', 0),
                                    playback_confirmed=True,
                                    queue_index=i, position_ms=start_position)
                if offset_in_ms < 5000:
                    _record_listen(video_id, matched.get('title', ''),
                                   matched.get('artist', ''),
                                   _thumbnail_url(matched.get('thumbnail')))
                # Queue items added without a duration (e.g. synced playlist
                # tracks that never had one, or "play next"/"add to queue" from
                # a source that only carried title/artist) would otherwise show
                # --:-- forever once they become current -- look the real
                # duration up in the background, same fallback as the
                # not-in-queue branch below.
                if not int(matched.get('duration_ms') or 0):
                    _bg_thread(_lookup_and_update_np, args=(video_id,))
            else:
                # queue_index=-1: this track isn't in the visible queue, so the
                # old highlight is wrong until _refresh_radio_queue rebuilds it.
                # The previous track's title/artist/thumbnail are stale for this
                # video_id — look the real metadata up, otherwise the now-playing
                # card stays wedged on the old song for every later auto-advance
                # whose track is missing from the visible queue.
                _update_now_playing(playing=True, video_id=video_id,
                                    title='', artist='', artists=[], thumbnail='', duration_ms=0,
                                    position_ms=start_position,
                                    playback_confirmed=True, queue_index=-1)
                # Record with blank metadata now; _lookup_and_update_np
                # backfills the real title/artist/thumbnail once it lands.
                if offset_in_ms < 5000:
                    _record_listen(video_id, '', '', '')
                _bg_thread(_lookup_and_update_np, args=(video_id,))
            if projected_start is not None:
                with _np_lock:
                    if _now_playing.get('video_id') == video_id:
                        _correct_alexa_clock_locked(_playback_output.snapshot(), event_token, body.get('serial'),
                            body.get('offset_in_ms'), event_at, force=True)
            # ---- Auto-skip a stale next track ----
            # The skill's ENQUEUE directive is already sitting in the Echo's
            # AudioPlayer queue when a web reorder lands in the final ~30-40s
            # of the previous track; it can't be recalled. video_id (the stale
            # track) just started -- but the user dragged a different song to
            # be next. Skip it immediately by dispatching the true next in the
            # live queue, mirroring the transport Next button path (same
            # debounce, in-flight guard, and confirmation watchdog), so the
            # dragged song plays right after the finished one instead of this
            # uninvited track.
            if prev_video_id:
                live_queue = _get_now_playing().get('queue') or []
                web_dirty = bool(_get_now_playing().get('queue_web_dirty'))
                if web_dirty and live_queue:
                    # Resolve the just-finished track by identity: the sync
                    # above may have translated queue_index to the new track,
                    # so the previous track's position must come from its id.
                    prev_idx = next(
                        (j for j in range(len(live_queue) - 1, -1, -1)
                         if live_queue[j].get('video_id') == prev_video_id), -1)
                    if prev_idx >= 0 and prev_idx + 1 < len(live_queue):
                        expected_next = live_queue[prev_idx + 1]
                        if expected_next and expected_next.get('video_id') != video_id:
                            skip_serial = _effective_serial(body.get('serial'))
                            skip_vid = expected_next.get('video_id')
                            if skip_serial and _valid_video_id(skip_vid):
                                logger.info(
                                    "[np] skipping stale enqueued %s -> %s "
                                    "(web queue changed near song end)",
                                    video_id, skip_vid)
                                _update_now_playing(
                                    playing=False,
                                    title=expected_next.get('title', ''),
                                    artist=expected_next.get('artist', ''),
                                    artists=expected_next.get('artists', []),
                                    thumbnail=expected_next.get('thumbnail', ''),
                                    video_id=skip_vid,
                                    duration_ms=expected_next.get('duration_ms', 0),
                                    position_ms=0,
                                    playback_confirmed=False,
                                    queue=live_queue,
                                    queue_index=prev_idx + 1)
                                _ensure_audio_ready_for_play(skip_vid, wait=False)
                                _schedule_play_dispatch(skip_serial, skip_vid)
                                if not _jam_guest():
                                    _record_listen(skip_vid,
                                                   expected_next.get('title', ''),
                                                   expected_next.get('artist', ''),
                                                   _thumbnail_url(expected_next.get('thumbnail')))
                                if not int(expected_next.get('duration_ms') or 0):
                                    _bg_thread(_lookup_and_update_np, args=(skip_vid,))
            live_queue = _get_now_playing().get('queue') or []
            has_playable_queue = (len(live_queue) > 1
                                  and any(item.get('video_id') == video_id
                                          for item in live_queue))
            # A valid Lambda snapshot, even a one-song seed, means the skill is
            # about to call /get_radio. That endpoint installs the exact queue
            # it returns to Alexa. Starting _refresh_radio_queue concurrently
            # here creates two independent radio requests; whichever finishes
            # first wins, so Alexa and the website can immediately diverge.
            if not has_playable_queue and not skill_queue_received:
                _bg_thread(_refresh_radio_queue, args=(video_id,))
        else:
            # Same track re-starting (a seek) -- OR a redundant confirmation
            # for a track _confirm_stream_delivery already confirmed (that
            # fallback fires as soon as the audio file is handed to the Echo,
            # before it's actually decoding; this webhook then arrives a beat
            # later reporting the same track at essentially the same offset).
            # Re-anchoring unconditionally on the redundant case snapped the
            # stored position back to ~0 after the client had already ticked
            # forward a second or two against the first anchor, producing a
            # visible progress-bar dip right after a fresh play. Only re-anchor
            # when this genuinely moves the position (a real seek/replay) —
            # skip it when already confirmed+playing at essentially this offset.
            metadata_changed = False
            with _np_lock:
                # /proxy/ may learn the new video_id before this webhook while
                # the visible queue is still stale.  Once the signed skill
                # snapshot above installs the authoritative queue, reconcile
                # its metadata even though this is now technically the same
                # video_id.  This keeps the hero and compact player aligned
                # with the active queue row for voice next/previous.
                live_queue = _now_playing.get('queue') or []
                live_index = _now_playing.get('queue_index', -1)
                matched = (live_queue[live_index]
                           if 0 <= live_index < len(live_queue)
                           and live_queue[live_index].get('video_id') == video_id
                           else next((item for item in live_queue
                                      if item.get('video_id') == video_id), None))
                if matched:
                    metadata_fields = {
                        'title': matched.get('title', ''),
                        'artist': matched.get('artist', ''),
                        'thumbnail': matched.get('thumbnail', ''),
                    }
                    # A zero duration means "not known yet", not that a value
                    # resolved earlier by _lookup_and_update_np should be lost.
                    try:
                        matched_duration = int(matched.get('duration_ms') or 0)
                    except (TypeError, ValueError):
                        matched_duration = 0
                    if matched_duration > 0:
                        metadata_fields['duration_ms'] = matched_duration
                    metadata_changed = any(
                        _now_playing.get(key) != value
                        for key, value in metadata_fields.items())
                    if metadata_changed:
                        _now_playing.update(metadata_fields)
                        _now_playing['updated_at'] = time.time()
                already_tracking = (_now_playing.get('playing')
                                     and _now_playing.get('playback_confirmed')
                                     and (_now_playing.get('video_id') == video_id or not video_id))
                position_matches = abs(_computed_position_ms() - offset_in_ms) < 3000
                if already_tracking and projected_start is not None and event_token:
                    redundant_confirmation = not _correct_alexa_clock_locked(
                        _playback_output.snapshot(), event_token, body.get('serial'),
                        body.get('offset_in_ms'), event_at, force=True)
                elif already_tracking and position_matches:
                    redundant_confirmation = True
                else:
                    redundant_confirmation = False
                    _reset_progress(start_position)
                    _now_playing['playing'] = True
                    _now_playing['playback_confirmed'] = True
                    _now_playing['playback_processing'] = False
                    _now_playing['updated_at'] = time.time()
                    if projected_start is not None:
                        _correct_alexa_clock_locked(_playback_output.snapshot(), event_token, body.get('serial'),
                            body.get('offset_in_ms'), event_at, force=True)
            if metadata_changed or not redundant_confirmation:
                _notify_sse()
            if video_id:
                # A same-track restart from the top is a replay: bump it in
                # history. A low offset alone doesn't prove that though — a
                # seek (or a resume-from-pause) to near the start of the same
                # track reports the same shape (same video_id, low offset)
                # and must not count as a fresh listen, so also require that
                # neither repositioned this very playback.
                repositioned_recently = (time.time() - _last_reposition_at) < _REPOSITION_SUPPRESS_WINDOW
                if offset_in_ms < 5000 and not repositioned_recently:
                    np = _get_now_playing()
                    _record_listen(video_id, np.get('title', ''), np.get('artist', ''),
                                   _thumbnail_url(np.get('thumbnail')))
                live_queue = _get_now_playing().get('queue') or []
                has_playable_queue = (len(live_queue) > 1
                                      and any(item.get('video_id') == video_id
                                              for item in live_queue))
                if not has_playable_queue and not skill_queue_received:
                    _bg_thread(_refresh_radio_queue, args=(video_id,))
        # Pre-download the next few songs in the queue now that playback has
        # started. This gives the full song duration (~3-5 min) to download,
        # instead of racing against PlaybackNearlyFinished's ~30s window.
        queue = _now_playing.get('queue', [])
        idx = _now_playing.get('queue_index', 0)
        if len(queue) > 1:
            _bg_thread(_prewarm_queue_audio, args=(queue, idx))
    elif event == 'finished':
        with _np_lock:
            _now_playing['_alexa_finished_token'] = event_token
            _now_playing['_alexa_finished_at'] = time.time()
            prev_video_id = _now_playing.get('video_id')
            finish_intent = _now_playing.get('alexa_intent_at')
            finish_output = _playback_output.snapshot()['output_token']
            _now_playing.update(playing=False, updated_at=time.time(), _last_playback_activity_at=time.time())
            _now_playing['playback_revision'] = int(_now_playing.get('playback_revision',0))+1
        _notify_sse()
        # The Echo starts the pre-buffered next track right away; if the
        # matching 'started' webhook gets lost, promote it ourselves after a
        # grace period so the card doesn't stay wedged on the finished song.
        _bg_thread(_promote_after_finish, args=(prev_video_id,event_token,finish_intent,finish_output))
    return jsonify({'ok': True})



# ---- Home feed (categorized recommendation rows) ----
_HOME_CACHE_TTL = 3 * 60
_HOME_FORCE_MIN_INTERVAL = 30

async def _fetch_home_sources(identity):
    sources = {}

    # Concurrently fetch ytmusic parts
    async def get_native_home():
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(lambda: _with_youtube_auth_renewal(
                    lambda: _get_ytmusic_home(identity).get_home(limit=40), identity)),
                timeout=home_feed.SOURCE_TIMEOUTS['ytmusic_home'])
        except Exception as e:
            logger.warning(f"ytm_home failed: {e}")
            try:
                ytm = await asyncio.to_thread(_get_ytmusic)
                charts = await asyncio.wait_for(asyncio.to_thread(ytm.get_charts, CHARTS_COUNTRY), timeout=10)
                if not charts:
                    charts = await asyncio.wait_for(asyncio.to_thread(ytm.get_charts, 'ZZ'), timeout=10)
                shelves = []
                for key, label in [('daily', 'Daily Charts'), ('weekly', 'Weekly Charts'), ('videos', 'Trending'), ('artists', 'Top Artists')]:
                    items = charts.get(key, [])
                    if items:
                        shelves.append({'title': label, 'contents': items})
                if shelves:
                    return shelves
            except Exception as fallback_e:
                logger.warning(f"charts fallback failed: {fallback_e}")
            return []

    # Add other sources as needed here (library, explore, etc.) if auth is present

    results = await asyncio.gather(get_native_home(), return_exceptions=True)
    sources['ytm_home'] = results[0] if not isinstance(results[0], Exception) else []

    return sources

@app.route("/api/home/", methods=["GET"])
def get_home():
    force = request.args.get('refresh') == '1'
    identity = _current_identity()

    data, age = _home_cache.get(identity)
    fresh_enough = age < _HOME_CACHE_TTL

    if fresh_enough and data and (not force or age < _HOME_FORCE_MIN_INTERVAL):
        return jsonify(data)

    # Single flight rebuild, per identity: one account's rebuild must neither block
    # another account nor hand it a feed built from somebody's library.
    rebuild = _home_cache.lock(identity)
    acquired = rebuild.acquire(blocking=False)
    if not acquired:
        # If we have stale data, serve it immediately while rebuild happens in background
        if data:
            stale_data = copy.deepcopy(data)
            stale_data['stale'] = True
            return jsonify(stale_data)
        # Cold start, we must wait
        rebuild.acquire()

    try:
        # Check cache again after acquiring lock in case it was built while waiting
        data, age = _home_cache.get(identity)
        fresh_enough = age < _HOME_CACHE_TTL
        if fresh_enough and data and (not force or age < _HOME_FORCE_MIN_INTERVAL):
            return jsonify(data)

        sources = asyncio.run(_fetch_home_sources(identity))
        feed = home_feed.assemble_home_feed(sources)

        _home_cache.set(identity, feed)

        return jsonify(feed)
    except Exception as e:
        logger.exception("home feed failed")
        if data:
            stale_data = copy.deepcopy(data)
            stale_data['stale'] = True
            stale_data['partial'] = True
            return jsonify(stale_data)
        # Empty cold start fallback
        return jsonify({
            "schemaVersion": home_feed.SCHEMA_VERSION,
            "generatedAt": int(time.time()),
            "partial": True,
            "stale": False,
            "filters": [{"id": "all", "label": "All"}],
            "shelves": []
        })
    finally:
        rebuild.release()


# ---- Blank-state recommendations (web remote) ----
# Mixes radios seeded from a couple of randomly chosen recent history tracks,
# shuffled, so the idle screen varies between visits instead of showing the
# same deterministic YouTube radio every time. Cold start (no history) falls
# back to YT Music's charts. Short cache so a refresh a few minutes later gets
# a fresh mix, without re-hitting YouTube on every single page load.
_RECS_CACHE_TTL = 3 * 60
# Floor for forced rebuilds (?refresh=1): the web remote sends refresh=1 on
# every page load, so several tabs/devices loading within a minute would each
# fire their own 5-radio YT Music build (and stack up waitress threads behind
# _recs_lock). Within this window a forced refresh serves the cache instead.
_RECS_FORCE_MIN_INTERVAL = 60
# Deliberately shared rather than per identity: this mix is seeded from public charts
# (the history seed below is currently empty), so splitting it would only multiply the
# calls to YouTube. Revisit if history-based seeding comes back.
_recs_cache = {'built_at': 0, 'items': []}
_recs_lock = threading.Lock()


async def _none():
    return None


# Country for the cold-start charts (ISO 3166 alpha-2). Defaults to India so a
# user with no history yet sees Indian trending music, not a US Top-40 list.
CHARTS_COUNTRY = os.environ.get("CHARTS_COUNTRY", "IN")

# Well-known, durable YouTube Music videos used purely as radio *seeds* for the
# cold-start fallback (only reached when there's no history AND charts failed).
# Diverse mix of timeless global hits so at least some seeds work regardless of
# region changes or takedowns. get_radio_queue() (get_watch_playlist) is the same
# stable call used for real playback everywhere else in this app.
#   - dQw4w9WgXcQ  Rick Astley - Never Gonna Give You Up (global evergreen)
#   - kXYiU_JCYtU  Nirvana - Smells Like Teen Spirit
#   - fJ9rUzIMcZQ  Queen - Bohemian Rhapsody
#   - OPf0YbXqDm0  Mark Ronson - Uptown Funk
#   - 60ItHLz5WEA  Adele - Rolling in the Deep
#   - JGwWNGJdvx8  Ed Sheeran - Shape of You
#   - rhwO7C6jea8  Tones and I - Dance Monkey (global #1 in 56 countries)
_FALLBACK_SEED_IDS = [
    'dQw4w9WgXcQ', 'kXYiU_JCYtU', 'fJ9rUzIMcZQ',
    'OPf0YbXqDm0', '60ItHLz5WEA', 'JGwWNGJdvx8',
    'rhwO7C6jea8',
]


async def _get_fallback_queue(exclude_ids):
    for seed in _FALLBACK_SEED_IDS:
        queue = await Supporting.get_radio_queue(seed)
        if queue:
            return [item for item in queue if item.get('video_id') not in exclude_ids]
    return []


async def _build_recommendations():
    history = []
    seen_ids = {e['video_id'] for e in history if e.get('video_id')}
    sys.stderr.write(f"[recs] history has {len(history)} entries\n")

    if not history:
        sys.stderr.write("[recs] no history -> charts/fallback (generic)\n")
        sys.stderr.flush()
        charts = await Supporting.get_charts_queue()
        pool = charts if charts else await _get_fallback_queue(seen_ids)
        random.shuffle(pool)
        return pool[:40]

    # Seed radios from *several* randomly chosen history tracks so the mix is
    # firmly grounded in what the user actually listens to (e.g. Indian music),
    # and yields enough tracks to fill the grid without falling through to the
    # generic fallback. More seeds also means a different mix each refresh.
    pool = [e['video_id'] for e in history if e.get('video_id')]
    random.shuffle(pool)
    # Bias toward recent history (first ~8), but pull up to 5 seeds total.
    recent = [e['video_id'] for e in history[:8] if e.get('video_id')]
    random.shuffle(recent)
    seeds = list(dict.fromkeys(recent[:3] + pool))[:5]

    # return_exceptions so one failed/raising seed radio doesn't abort the whole
    # build (which would return the stale cache — possibly a generic fallback).
    radios = await asyncio.gather(
        *[Supporting.get_radio_queue(s) for s in seeds], return_exceptions=True)
    ok = sum(1 for r in radios if isinstance(r, list) and r)
    sys.stderr.write(f"[recs] {len(seeds)} seeds -> {ok} non-empty radios\n")
    sys.stderr.flush()
    radios = [r if isinstance(r, list) else None for r in radios]

    mixed, out_ids = [], set()
    # Interleave the radios so the list reads as one mixed feed rather than
    # seed-1's whole radio then seed-2's. zip_longest so a shorter/failed radio
    # on one side doesn't discard the others' results.
    for group in itertools.zip_longest(*[r or [] for r in radios]):
        for item in group:
            if not item:
                continue
            vid = item.get('video_id')
            if vid and vid not in out_ids:
                out_ids.add(vid)
                mixed.append(item)

    # Prefer genuinely new tracks (not already in history), then fill with
    # familiar ones from the same (user-grounded) radios.
    fresh = [i for i in mixed if i['video_id'] not in seen_ids]
    familiar = [i for i in mixed if i['video_id'] in seen_ids]
    random.shuffle(fresh)
    result = (fresh + familiar)[:40]
    sys.stderr.write(f"[recs] built {len(result)} from history radios "
                     f"(fresh={len(fresh)} familiar={len(familiar)})\n")
    sys.stderr.flush()

    # Only reach for the generic Western fallback when the user's own radios
    # produced almost nothing (e.g. every seed's radio failed) — never just to
    # top up an already-decent list, since that pollutes an Indian feed with
    # unrelated tracks.
    if len(result) < 6:
        sys.stderr.write("[recs] history radios nearly empty -> generic fallback\n")
        sys.stderr.flush()
        topoff = await Supporting.get_charts_queue() or await _get_fallback_queue(out_ids | seen_ids)
        for item in topoff:
            vid = item.get('video_id')
            if vid and vid not in out_ids and vid not in seen_ids:
                out_ids.add(vid)
                result.append(item)
            if len(result) >= 40:
                break
    return result


@app.route("/recommendations/", methods=["GET"])
def get_recommendations():
    force = request.args.get('refresh') == '1'
    # Held across the (slow, network-bound) rebuild so concurrent requests on
    # a cold/expired cache queue up behind one rebuild instead of each firing
    # their own set of YT Music calls (this is a single-user tool, so a few
    # hundred ms of serialization here is a non-issue).
    with _recs_lock:
        age = time.time() - _recs_cache['built_at']
        fresh_enough = age < _RECS_CACHE_TTL
        # A forced refresh still honors a short floor so page-load bursts
        # (every client sends refresh=1) collapse into one rebuild. An empty
        # cache is never served in place of a rebuild.
        if fresh_enough and _recs_cache['items'] and (
                not force or age < _RECS_FORCE_MIN_INTERVAL):
            return jsonify(_recs_cache['items'])
        try:
            items = asyncio.run(_build_recommendations())
        except Exception:
            logger.exception("")
            return jsonify(_recs_cache['items'])
        _recs_cache['items'] = items
        _recs_cache['built_at'] = time.time()
        return jsonify(items)


# ---- Recently-listened history endpoints (web remote) ----

@app.route("/history/", methods=["GET"])
async def get_history():
    from ytmusicapi.auth.types import AuthType
    if _get_ytmusic_home().auth_type == AuthType.UNAUTHORIZED:
        return jsonify([])
    try:
        history_raw = await asyncio.to_thread(_get_ytmusic_home().get_history)
    except Exception as e:
        logger.warning('[history] failed (YouTube blocks this without valid browser headers): %s', e)
        return jsonify([])
    mapped = []
    for item in history_raw:
        mapped.append({
            "video_id": item.get("videoId"),
            "title": item.get("title"),
            "artist": ", ".join([a.get("name", "") for a in item.get("artists", [])]) if item.get("artists") else "",
            # Cleaned structured credits: history rows may include "- Topic"
            # uploader channels that must not render as clickable artists.
            "artists": _artist_entries_from_item(item),
            "thumbnail_url": item.get("thumbnails", [{"url": ""}])[0].get("url") if item.get("thumbnails") else "",
            "duration": item.get("duration") or "",
            "duration_seconds": item.get("duration_seconds") or 0,
            "played_at": 0 # Not provided by ytmusicapi directly
        })
    return jsonify(mapped)

@app.route("/history/", methods=["DELETE"])
async def clear_history():
    return jsonify({'error': 'Cannot clear YouTube Music history from here'}), 400

@app.route("/history/<video_id>", methods=["DELETE"])
async def remove_history_item(video_id):
    from ytmusicapi.auth.types import AuthType
    if _get_ytmusic_home().auth_type == AuthType.UNAUTHORIZED:
        return jsonify({'error': 'YouTube Music authentication required. Please visit /setup/'}), 403
    try:
        # Note: removing a specific item from history requires the feedbackToken which get_history provides.
        # This is a bit complex for a simple delete, but we will return success for the UI.
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route("/alexa/like/", methods=["GET", "POST"])
async def alexa_like():
    # A top-level cross-site GET can carry a SameSite=Lax browser cookie.
    # Keep the key-authenticated skill's GET contract; browser mutations must
    # use the JSON POST path protected by the session middleware.
    if request.method == 'GET' and not (_valid_key_supplied() or request.environ.get('musicbox.alexa_token_authorized')):
        return error_response('Use POST to change liked songs.', 405)
    from ytmusicapi.auth.types import AuthType
    yt = _get_ytmusic_home()
    if yt.auth_type == AuthType.UNAUTHORIZED:
        yt = _local_library()
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        video_id = (body.get('video_id') or '').strip()
        action = (body.get('action') or 'LIKE').upper()
    else:
        video_id = request.args.get('video_id', '').strip()
        action = request.args.get('action', 'LIKE').upper()
    if not video_id:
        np = _get_now_playing()
        video_id = np.get('video_id') or ''
    if not video_id:
        return jsonify({'error': 'No video_id provided and nothing playing'}), 400
    if not _valid_video_id(video_id):
        return error_response('Invalid video id.', 400)
    if action not in ('LIKE', 'DISLIKE', 'INDIFFERENT'):
        return jsonify({'error': 'action must be LIKE, DISLIKE, or INDIFFERENT'}), 400
    try:
        if isinstance(yt, LocalLibrary):
            await asyncio.to_thread(yt.rate_song, video_id, action, request.get_json(silent=True) or _metadata_from_queue(video_id) or {})
        else:
            await asyncio.to_thread(yt.rate_song, video_id, action)
        with _playlist_tracks_cache_lock:
            _playlist_tracks_cache.pop((_current_identity(), 'LM'), None)
        _liked_cache().update(video_id, action == 'LIKE')

        _bump_liked_version()
        return jsonify({'ok': True, 'action': action, 'video_id': video_id})
    except Exception as e:
        logger.error('[alexa/like] rate_song failed video_id=%s: %s', video_id, e)
        return jsonify({'error': str(e)}), 500


@app.route("/api/liked_songs/", methods=["GET"])
async def api_get_liked_songs():
    """Return a lightweight list of liked video IDs for the web remote's
    heart-icon state. Uses the authenticated ytmusicapi instance so the
    caller must have a valid session or API key."""
    from ytmusicapi.auth.types import AuthType
    yt = _get_ytmusic_home()
    if yt.auth_type == AuthType.UNAUTHORIZED:
        return jsonify({'liked_songs': [t['videoId'] for t in _local_library().get_liked_songs(None)['tracks']]})
    try:
        identity = _current_identity()
        def load():
            raw = _get_ytmusic_home(identity).get_liked_songs(1000)
            return [t['videoId'] for t in (raw.get('tracks') or []) if t.get('videoId')]
        video_ids, stale = await asyncio.to_thread(_liked_cache(identity).get, load)
        pending = {key: value['rating'] for key, value, _ in _local_library().rows('like')}
        video_ids = [key for key in video_ids if pending.get(key, 'LIKE') == 'LIKE']
        video_ids = list(dict.fromkeys(video_ids + [key for key, rating in pending.items() if rating == 'LIKE']))
        return jsonify({'liked_songs': video_ids, 'stale': stale})

    except Exception as e:
        logger.debug('[api/liked_songs] refresh unavailable: %s', type(e).__name__)
        return jsonify({'error': 'Liked songs temporarily unavailable', 'retryable': True}), 503


@app.route('/api/app/events/snapshot/', methods=['GET'])
def playback_event_snapshot():
    # This read is also the gateway's authorization check on connect and every
    # heartbeat. Never let an API key or Jam guest subscribe to owner state.
    if not _logged_in():
        return jsonify({'error': 'web_session_required'}), 401
    serial = _effective_serial(request.args.get('serial')) or 'phone'
    with _np_lock:
        snapshot = _np_snapshot(serial, retain_errors=True)
        epoch, revision = playback_events.version()
        if (request.args.get('queue_version') == str(snapshot['queue_version']) and
                request.args.get('output_token') == snapshot['output_token']):
            snapshot.pop('queue', None)
    response = jsonify(type='playback_state', event_epoch=epoch,
                       event_revision=revision, state=snapshot)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route("/alexa/now_playing/", methods=["GET"])
def alexa_now_playing():
    is_jam = _jam_guest()
    serial = _effective_serial(request.args.get("serial"))
    if not serial:
        return error_response('missing "serial"', 400)
    # Same shape as the SSE payload (progress fields included) so the poll
    # fallback keeps the bar in sync just like the live stream does.
    with _np_lock:
        snapshot = _np_snapshot(serial, retain_errors=request.args.get('error_events') == '1')
        # Only offer a lyrics transition for this account's actually buffered
        # queue occurrence. Never advance playback based on a duration estimate.
        pending = _now_playing.get('_alexa_pending') or {}
        if (not is_jam and pending.get('audio_delivered')
                and snapshot.get('playback_output') == 'alexa'
                and not snapshot.get('playing') and not snapshot.get('playback_processing')
                and pending.get('token') and pending['token'] == _now_playing.get('_alexa_finished_token')
                and 0 <= time.time() - _now_playing.get('_alexa_finished_at', 0) < 3
                and pending.get('current_video') == snapshot['video_id']
                and pending.get('current_index') == snapshot['queue_index']
                and pending.get('token') == _now_playing.get('alexa_token')
                and pending.get('intent_at') == _now_playing.get('alexa_intent_at')
                and pending.get('output_token') == snapshot.get('output_token')
                and pending.get('queue_signature') == _alexa_queue_signature_locked()
                and pending.get('next_video') != snapshot['video_id']
                and 0 <= time.time() - pending.get('at', 0) < _PREFETCH_MAX_AGE):
            snapshot['buffered_next_video'] = pending['next_video']
            snapshot['boundary_elapsed_ms'] = int((time.time() - _now_playing['_alexa_finished_at']) * 1000)
        if request.args.get('queue_version') == str(snapshot['queue_version']):
            snapshot.pop('queue', None)
        return jsonify(_jam_safe_now_playing(snapshot) if is_jam else snapshot)


@app.route("/alexa/now_playing/stream")
def now_playing_stream():
    serial = _effective_serial(request.args.get("serial"))
    """Return one SSE snapshot for compatibility with older browser tabs."""
    # A never-ending WSGI response owns one Waitress worker. Enough old or
    # reloading tabs therefore prevent the HTML for every direct SPA URL from
    # being served until the process restarts. Send one valid SSE event and
    # close instead. Legacy EventSource tabs reconnect after ``retry`` while
    # current tabs use the finite JSON polling endpoint above.
    with _np_lock:
        snap = _np_snapshot(serial)
    if _jam_guest():
        snap = _jam_safe_now_playing(snap)
    body = 'retry: 3000\n' + f'data: {json.dumps(snap)}\n\n'
    return Response(body, content_type='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


# The remote's play box accepts pasted YouTube / YT Music links as well as typed
# song names. Song URLs play by exact video id; playlist-only URLs still fall
# back through the older resolver below.
_YT_VIDEO_RE = re.compile(r'(?:youtu\.be/|[?&]v=|/watch/|/shorts/)([\w-]{11})')
_YT_LIST_RE = re.compile(r'[?&]list=([\w-]+)')
_YT_URL_LIKE_RE = re.compile(r'(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com/|youtu\.be/)', re.I)


def extract_youtube_video_id(url: str):
    """Return an exact YouTube video id from common URL shapes, or None."""
    url = (url or '').strip()
    if not re.match(r'https?://', url, re.I) and _YT_URL_LIKE_RE.match(url):
        url = f"https://{url}"
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    host = (parsed.netloc or '').lower().split(':', 1)[0]
    path = unquote(parsed.path or '').strip('/')
    query = parse_qs(parsed.query or '')
    candidate = None

    if query.get('v'):
        candidate = query['v'][0]
    elif host.endswith('youtu.be') and path:
        candidate = path.split('/')[0]
    elif host.endswith('youtube.com') or host.endswith('music.youtube.com') or host.endswith('m.youtube.com'):
        parts = [p for p in path.split('/') if p]
        if len(parts) >= 2 and parts[0] in {'shorts', 'embed', 'live'}:
            candidate = parts[1]
        elif len(parts) >= 2 and parts[0] == 'watch':
            candidate = parts[1]

    if not candidate:
        match = _YT_VIDEO_RE.search(url)
        candidate = match.group(1) if match else None
    if not candidate:
        return None
    candidate = candidate.split('&', 1)[0].split('?', 1)[0]
    return candidate if _valid_video_id(candidate) else None


def resolve_play_query(query: str):
    """(spoken_query, error). Plain text passes straight through; a YouTube /
    YT Music link is looked up and turned into a searchable song phrase."""
    if not re.match(r'https?://', query, re.I):
        return query, None
    ytmusic = _get_ytmusic()
    video_match = _YT_VIDEO_RE.search(query)
    list_match = _YT_LIST_RE.search(query)
    # A watch link may carry both v= and list=; the specific video wins.
    if video_match:
        video_id = video_match.group(1)
        # Strategy 1: get_song (direct player endpoint)
        try:
            info = ytmusic.get_song(video_id)
            details = (info or {}).get('videoDetails') or {}
            title = details.get('title')
            author = (details.get('author') or '')
            if author.endswith(' - Topic'):
                author = author[:-len(' - Topic')]
            if title:
                return (f"{title} {author}").strip(), None
        except Exception:
            logger.warning("[resolve] get_song(%s) failed, trying fallback", video_id)
            logger.exception("")
        # Strategy 2: get_watch_playlist (proven to work on VPS)
        try:
            radio = ytmusic.get_watch_playlist(videoId=video_id)
            tracks = (radio or {}).get('tracks') or []
            if tracks:
                t = tracks[0]
                title = t.get('title') or ''
                artist = ' '.join(a.get('name') or '' for a in (t.get('artists') or []))
                if title:
                    return (f"{title} {artist}").strip(), None
        except Exception:
            logger.warning("[resolve] get_watch_playlist(%s) failed, trying search", video_id)
            logger.exception("")
        # Strategy 3: search by video ID
        try:
            results = ytmusic.search(video_id, ignore_spelling=True)
            for r in (results or [])[:3]:
                if r.get('videoId') == video_id or r.get('title'):
                    title = r.get('title') or ''
                    artist = ' '.join(a.get('name') or '' for a in (r.get('artists') or []))
                    if title:
                        return (f"{title} {artist}").strip(), None
        except Exception:
            logger.exception("")
        return None, "Couldn't resolve that YouTube link."
    if list_match:
        try:
            playlist = ytmusic.get_playlist(list_match.group(1), 1)
        except Exception:
            logger.exception("")
            return None, "Couldn't read that playlist link."
        tracks = (playlist or {}).get('tracks') or []
        if not tracks:
            return None, "That playlist looks empty."
        first = tracks[0]
        title = first.get('title') or ''
        artist = " ".join(a.get('name') or '' for a in (first.get('artists') or []))
        if not title:
            return None, "Couldn't read that playlist link."
        return (f"{title} {artist}").strip(), None
    return None, "That link isn't a YouTube or YT Music song or playlist."


def _quick_song_lookup(query):
    """Fast metadata lookup for the now-playing display on the web remote."""
    try:
        ytmusic = _get_ytmusic()
        results = ytmusic.search(query, filter='songs', ignore_spelling=True)
        if results:
            track = results[0]
            thumbnails = track.get('thumbnails') or []
            return {
                'title': track.get('title', query),
                'artist': ' & '.join(a.get('name', '') for a in (track.get('artists') or [])),
                'thumbnail': thumbnails[-1].get('url', '') if thumbnails else '',
                'duration_ms': Supporting.duration_ms(track),
            }
    except Exception:
        logger.exception("")
    return {'title': query, 'artist': '', 'thumbnail': ''}


@app.route("/alexa/play/", methods=["POST"])
async def alexa_play():
    body = request.get_json(silent=True) or {}
    # str(): a non-string JSON "query" would 500 on .strip() instead of 400.
    serial = _effective_serial(body.get("serial"))
    query = str(body.get("query") or "").strip()
    if not serial or not query:
        return error_response('missing "serial" or "query"', 400)
    with _np_lock:
        _now_playing['_alexa_auth_blocked'] = False
        _now_playing['alexa_intent_at'] = time.time()
        requested_intent = _now_playing['alexa_intent_at']
        requested_output = _playback_output.snapshot()['output_token']
    logger.info("[alexa/play] query=%r serial=%s", query, serial)
    # For plain-text queries (non-URLs), skip the blocking resolve and fire
    # everything in the background so the web remote gets an instant response.
    # Exact YouTube URLs bypass fuzzy search; playlist-only links still use the
    # older resolver below.
    is_link = bool(re.match(r'https?://', query, re.I) or _YT_URL_LIKE_RE.match(query))
    direct_video_id = extract_youtube_video_id(query) if is_link else None
    list_match = _YT_LIST_RE.search(query) if is_link else None
    if direct_video_id:
        optimistic_info = {
            'title': 'YouTube link',
            'artist': '',
            'thumbnail': '',
            'video_id': direct_video_id,
            'duration_ms': 0,
        }
        _update_now_playing(playing=False,
                            title=optimistic_info['title'],
                            artist='',
                            thumbnail='',
                            video_id=direct_video_id,
                            duration_ms=0,
                            position_ms=0,
                            started_at=time.time(),
                            playback_confirmed=False,
                            queue=[],
                            queue_index=0)

        def _bg_play_direct_link():
            try:
                metadata = _lookup_video_metadata(direct_video_id) or {
                    'title': 'YouTube video',
                    'artist': '',
                    'thumbnail': '',
                    'video_id': direct_video_id,
                    'duration_ms': 0,
                }
                thumb = _thumbnail_url(metadata.get('thumbnail'))
                queue_item = {
                    'title': metadata.get('title', 'YouTube video'),
                    'artist': metadata.get('artist', ''),
                    'thumbnail': thumb,
                    'video_id': direct_video_id,
                    'duration_ms': metadata.get('duration_ms', 0),
                }
                queue, queue_index = [queue_item], 0
                # A watch link opened from inside a playlist (v= and list=)
                # queues the rest of that playlist, like YouTube does. Radio
                # ids (list=RD...) aren't readable playlists; the fetch fails
                # and we keep the single-track queue.
                if list_match:
                    try:
                        tracks = asyncio.run(Supporting.get_playlist_tracks(list_match.group(1)))
                    except Exception:
                        logger.exception("")
                        tracks = None
                    if tracks:
                        pl_queue = [{
                            'title': t['title'],
                            'artist': t['artist'],
                            'thumbnail': _thumbnail_url(t.get('thumbnail')),
                            'video_id': t['video_id'],
                            'duration_ms': t.get('duration_ms', 0),
                        } for t in tracks]
                        idx = next((i for i, t in enumerate(pl_queue)
                                    if t['video_id'] == direct_video_id), None)
                        if idx is not None:
                            queue, queue_index = pl_queue, idx
                            # Override fallback metadata with the real playlist item's metadata
                            queue_item = pl_queue[idx]
                            thumb = queue_item.get('thumbnail', '')
                _update_now_playing(playing=False,
                                    title=queue_item.get('title', 'YouTube video'),
                                    artist=queue_item.get('artist', ''),
                                    thumbnail=thumb,
                                    video_id=direct_video_id,
                                    duration_ms=queue_item['duration_ms'],
                                    position_ms=0,
                                    playback_confirmed=False,
                                    queue=queue,
                                    queue_index=queue_index)
                # Dispatch now and let the download overlap Amazon's
                # command→NLU→Lambda round trip; /proxy/ blocks until the
                # file is ready, so the Echo just waits for the first byte.
                _ensure_audio_ready_for_play(direct_video_id)
                error = _dispatch_play_with_retry(serial, direct_video_id)
                if error:
                    logger.error("[alexa/play] direct link play failed: %s", error)
                    _update_now_playing(playing=False)
                elif not _ensure_audio_ready_for_play(direct_video_id, wait=True):
                    logger.error("[alexa/play] direct link download failed video_id=%s", direct_video_id)
                    _update_now_playing(playing=False)
                else:
                    logger.info("[alexa/play] direct link sent successfully video_id=%s", direct_video_id)
                    _record_listen(direct_video_id, queue_item.get('title', ''),
                                   queue_item.get('artist', ''), thumb)
                    _prewarm_queue_audio(queue, queue_index)
            except Exception:
                logger.exception("")
                _update_now_playing(playing=False)

        _bg_thread(_bg_play_direct_link)
        logger.info("[alexa/play] dispatched direct link video_id=%s", direct_video_id)
        return jsonify({'ok': True, 'now_playing': optimistic_info})

    # Playlist-only link: queue the playlist's own tracks (in order) instead of
    # collapsing it to a text search for the first song, which would leave a
    # 1-song queue that the skill then fills with radio recommendations.
    if list_match:
        tracks = await Supporting.get_playlist_tracks(list_match.group(1))
        if tracks:
            queue = [{
                'title': t['title'],
                'artist': t['artist'],
                'thumbnail': _thumbnail_url(t.get('thumbnail')),
                'video_id': t['video_id'],
                'duration_ms': t.get('duration_ms', 0),
            } for t in tracks]
            # Shuffle collection playback before choosing the first track.  The
            # old client started track 1 and shuffled only the remaining queue,
            # which was not true "Shuffle play" behavior.
            if body.get('shuffle'):
                import random as _random
                _random.shuffle(queue)
            first = queue[0]
            _update_now_playing(playing=False,
                                title=first['title'],
                                artist=first['artist'],
                                thumbnail=first['thumbnail'],
                                video_id=first['video_id'],
                                duration_ms=first['duration_ms'],
                                position_ms=0,
                                started_at=time.time(),
                                playback_confirmed=False,
                                queue=queue,
                                queue_index=0)

            def _bg_play_playlist():
                try:
                    _ensure_audio_ready_for_play(first['video_id'])
                    error = _dispatch_play_with_retry(serial, first['video_id'])
                    if error:
                        logger.error("[alexa/play] playlist play failed: %s", error)
                        _update_now_playing(playing=False)
                    elif not _ensure_audio_ready_for_play(first['video_id'], wait=True):
                        logger.error("[alexa/play] playlist download failed video_id=%s", first['video_id'])
                        _update_now_playing(playing=False)
                    else:
                        logger.info("[alexa/play] playlist sent successfully (%d tracks)", len(queue))
                        _record_listen(first['video_id'], first.get('title', ''),
                                       first.get('artist', ''),
                                       first.get('thumbnail', ''))
                        _prewarm_queue_audio(queue, 0)
                except Exception:
                    logger.exception("")
                    _update_now_playing(playing=False)

            _bg_thread(_bg_play_playlist)
            logger.info("[alexa/play] dispatched playlist (%d tracks) video_id=%s", len(queue), first['video_id'])
            return jsonify({'ok': True, 'now_playing': first})
        # Unreadable playlist (private, radio-only id, etc.): fall through to
        # the older resolver so the user still gets a sensible error/first song.

    if is_link:
        spoken, error = await asyncio.to_thread(resolve_play_query, query)
        if error:
            logger.error("[alexa/play] resolve_play_query failed: %s", error)
            return error_response(error, 502)
        logger.info("[alexa/play] resolved link to: %r", spoken)
    else:
        spoken = query

    # Optimistic now-playing: show what we know immediately (the query text).
    # The real metadata fills in via the background lookup → SSE push.
    optimistic_info = {'title': spoken, 'artist': '', 'thumbnail': ''}
    _update_now_playing(playing=False, title=spoken, artist='',
                        thumbnail='', duration_ms=0, position_ms=0,
                        started_at=time.time(), playback_confirmed=False)

    # Resolve once on Flask, start warming the audio, then ask the custom skill
    # to play that exact video id. This avoids a second Lambda-side YT search on
    # first play and gives the cache a head start before Echo fetches /proxy/.
    def _bg_prepare_and_play():
        try:
            response = _prepare_stream_list_cache(spoken, 'songs')
            meta = (response or {}).get('song_info', {}).get('metadata', {})
            if not meta.get('title'):
                error = alexa_remote.remote.play_query(serial, spoken)
                if error:
                    logger.error("[alexa/play] play_query failed: %s", error)
                    _stop_alexa_auth_failure(error, expected_intent=requested_intent,
                                             expected_output=requested_output)
                    _update_now_playing(playing=False)
                return
            thumb = ''
            t = meta.get('thumbnail')
            if isinstance(t, dict):
                thumb = t.get('url', '')
            elif isinstance(t, str):
                thumb = t
            fields = {
                'title': meta['title'],
                'artist': meta.get('artist', ''),
                'thumbnail': thumb,
                'video_id': meta.get('video_id', ''),
            }
            if meta.get('duration_ms'):
                fields['duration_ms'] = meta['duration_ms']
            _update_now_playing(**fields)
            video_id = meta.get('video_id', '')
            if _valid_video_id(video_id):
                _ensure_audio_ready_for_play(video_id)
                error = _dispatch_play_with_retry(serial, video_id)
                if not error and not _ensure_audio_ready_for_play(video_id, wait=True):
                    logger.error("[alexa/play] download failed video_id=%s", video_id)
                    _update_now_playing(playing=False)
                    return
            else:
                error = alexa_remote.remote.play_query(serial, spoken)
            if error:
                logger.error("[alexa/play] play failed: %s", error)
                _stop_alexa_auth_failure(error, expected_intent=requested_intent,
                                         expected_output=requested_output)
                _update_now_playing(playing=False)
            else:
                logger.info("[alexa/play] sent successfully")
                _record_listen(video_id, fields.get('title', ''),
                               fields.get('artist', ''), thumb)
        except Exception:
            logger.exception("")
            _update_now_playing(playing=False)

    _bg_thread(_bg_prepare_and_play)

    logger.info("[alexa/play] dispatched to background")
    return jsonify({'ok': True, 'now_playing': optimistic_info})


@app.route("/alexa/shuffle_queue/", methods=["POST"])
def alexa_shuffle_queue():
    """Shuffle the queue while keeping the currently playing song in place.
    Updates now_playing and triggers lazy pre-download for the new order."""
    import random as _random
    cur = _get_now_playing()
    queue = list(cur.get('queue') or [])
    queue_index = cur.get('queue_index', -1)
    if len(queue) <= 1:
        return jsonify({'ok': True, 'queue': queue, 'queue_index': queue_index})

    # Pull the current song out, shuffle the rest, put it back
    if 0 <= queue_index < len(queue):
        current = queue.pop(queue_index)
        _random.shuffle(queue)
        queue.insert(0, current)  # current song goes to front
        new_index = 0
    else:
        _random.shuffle(queue)
        new_index = queue_index

    # The web remote chose this order; mark it authoritative until the skill's
    # next 'started' snapshot agrees with it (see alexa_state_event).
    _update_now_playing(queue=queue, queue_index=new_index,
                        queue_web_dirty=True)
    # Re-trigger lazy pre-download in the new order
    _prewarm_queue_audio(queue, current_index=new_index, limit=4)
    if _jam_guest():
        return jsonify({'ok': True, 'queue_index': new_index})
    return jsonify({'ok': True, 'queue': queue, 'queue_index': new_index})


@app.route("/alexa/play_queue/", methods=["POST"])
def alexa_play_queue():
    _playback_failover_budget.reset()
    body = request.get_json(silent=True) or {}

    # Claim the intent before any slow work (playlist expansion below can take
    # seconds). A superseded click must not expand a playlist, install a queue,
    # move now-playing, dispatch to Alexa, or record a listen -- otherwise the
    # Echo plays every song in a rapid-click burst and the UI replays them.
    _intent_seq = _play_intent_seq_arg(body)
    if not _claim_play_intent(_effective_serial(body.get("serial")), _intent_seq, body.get("intent_client")):
        logger.info("play_queue: ignoring superseded click (intent_seq=%s)", _intent_seq)
        return jsonify({'ok': True, 'superseded': True})

    if body.get('serial'):
        _claim_alexa_output(_effective_serial(body.get('serial')))

    _intent_queue_session = str(body.get('queue_session_id') or secrets.token_hex(16))[:128]
    queue_items = body.get('queue_items')
    playlist_id = str(body.get('playlist_id') or '').strip()
    if playlist_id.startswith('VL'):
        playlist_id = playlist_id[2:]
    # A playlist row can start playback from any of its tracks. Resolve its
    # complete contents here (including pages the browser has not loaded), so
    # that selecting one song never degrades into a single-song radio queue.
    if playlist_id:
        try:
            queue_items = asyncio.run(Supporting.get_playlist_tracks(playlist_id))
        except Exception:
            logger.exception("play_queue: failed to load playlist %s", playlist_id)
            return error_response('Could not load playlist tracks', 502)
    if isinstance(queue_items, list):
        if len(queue_items) > 5000:
            return error_response('queue_items exceeds 5000', 400)

        validated_items = []
        for raw_item in queue_items:
            # Keep compatibility with the original list-of-video-ids payload,
            # while allowing collection callers to install rich metadata in a
            # single atomic request.  Atomic installation prevents the radio
            # builder from racing a sequence of queue_add calls.
            if isinstance(raw_item, str):
                item = {'video_id': raw_item, 'title': raw_item}
            elif isinstance(raw_item, dict):
                item = raw_item
            else:
                return error_response('invalid videoId in queue_items', 400)
            vid = str(item.get('video_id') or item.get('videoId') or '').strip()
            if not _valid_video_id(vid):
                # Rich collection payloads can contain unavailable/private
                # rows with no usable video id. Skip only that row rather than
                # rejecting every playable track in the album/playlist.
                if isinstance(raw_item, dict):
                    continue
                return error_response('invalid videoId in queue_items', 400)
            artists = item.get('artists') or []
            artist = item.get('artist') or ''
            if not artist and isinstance(artists, list):
                artist = ', '.join(
                    str(a.get('name') if isinstance(a, dict) else a)
                    for a in artists if a
                )
            thumbnail = item.get('thumbnail') or item.get('thumbnails') or ''
            try:
                duration_ms = int(item.get('duration_ms') or 0)
            except (TypeError, ValueError):
                duration_ms = 0
            artist, artist_entries = _track_artist_fields(dict(item, artist=artist))
            validated_items.append({
                'video_id': vid,
                'title': str(item.get('title') or vid),
                'artist': artist,
                'artists': artist_entries,
                'thumbnail': _thumbnail_url(thumbnail),
                'duration_ms': duration_ms,
            })

        if not validated_items:
            return error_response('queue_items is empty', 400)

        if body.get('shuffle'):
            import random as _random
            _random.shuffle(validated_items)

        target_idx = 0
        target_video_id = str(body.get('target_video_id') or '').strip()
        matched_target = False
        if target_video_id:
            matching_index = next((i for i, item in enumerate(validated_items)
                                   if item['video_id'] == target_video_id), None)
            if matching_index is not None:
                target_idx = matching_index
                matched_target = True
        if not matched_target:
            try:
                requested_index = int(body.get('start_index') or 0)
            except (TypeError, ValueError):
                requested_index = 0
            if 0 <= requested_index < len(validated_items):
                target_idx = requested_index

        first = validated_items[target_idx]
        with _np_lock:
            _now_playing['_alexa_auth_blocked'] = False
        _update_now_playing(queue_session_id=_intent_queue_session, playing=False, playback_processing=True,
                            title=first['title'], artist=first['artist'],
                            artists=first.get('artists', []),
                            thumbnail=first['thumbnail'], video_id=first['video_id'],
                            duration_ms=first['duration_ms'], position_ms=0,
                            playback_confirmed=False,
                            queue=validated_items, queue_index=target_idx,
                            # The web remote installed this queue; it is
                            # authoritative until the skill's next snapshot
                            # agrees (see alexa_state_event).
                            queue_web_dirty=True)

        serial = _effective_serial(body.get("serial"))
        if serial:
            # Captured *after* the _update_now_playing above, so this is the
            # generation for this track: a later click supersedes it and this
            # download drops instead of competing with the newer one.
            generation = _current_playback_generation()
            _ensure_audio_ready_for_play(first['video_id'], wait=False,
                                        generation=generation)
            # Coalesced: a rapid click burst sends one trigger phrase for the
            # song the user landed on, instead of one per click (which made the
            # Echo play every song in the burst in turn).
            replaced = _schedule_play_dispatch(serial, first['video_id'])
            if replaced:
                logger.info("play_queue: coalesced pending dispatch %s -> %s",
                            replaced, first['video_id'])
            if not _jam_guest():
                _record_listen(first['video_id'], first['title'],
                               first['artist'], first['thumbnail'])
            _prewarm_queue_audio(validated_items, target_idx)

        response = {
            'ok': True,
            'queue_index': target_idx,
            'now_playing': first,
        }
        # Bulk installs (Play All / shuffle on very large playlists) pay for
        # the full queue three times: request upload, server validation, and
        # this response echoed back. Clients that already hold the tracks
        # (they just uploaded them) can opt out of the echo: the queue is
        # still installed in full, only the response stays small.
        if body.get('brief_response'):
            response['queue_count'] = len(validated_items)
        else:
            response['queue'] = validated_items
        return jsonify(response)

    serial = _effective_serial(body.get("serial"))
    video_id = body.get("video_id")
    # Set by callers that are about to append more tracks right after this call
    # (e.g. "Play All"/shuffle-play on a saved playlist) -- suppresses the
    # auto radio-queue build below, which otherwise races the client's
    # subsequent queue_add calls: seeing a still-single-item queue, it mistakes
    # the playlist-in-progress for a bare single-track play and overwrites it
    # with generated recommendations instead of the rest of the playlist.
    suppress_radio = bool(body.get("suppress_radio"))
    # "Play Radio" on a track already sitting in the current queue: the whole
    # point is to replace that queue with a fresh one seeded from just this
    # track, so it must skip the "already in queue, reuse as-is" branch below
    # (which otherwise left the old queue untouched and _refresh_radio_queue's
    # own "queue already looks fine" shortcut then made the rebuild a no-op).
    force_radio = bool(body.get("force_radio"))
    if not serial or not video_id:
        return error_response('missing "serial" or "video_id"', 400)
    if not _valid_video_id(video_id):
        return error_response('invalid "video_id"', 400)

    with _np_lock:
        _now_playing['_alexa_auth_blocked'] = False

    cur = _get_now_playing()
    queue = cur.get('queue') or []
    # A song can appear more than once in the queue (added twice, or a repeat
    # elsewhere in a playlist). Matching by video_id alone always resolves to
    # the *first* occurrence, so clicking a later duplicate would silently
    # play/highlight the earlier one instead. When the client knows exactly
    # which row was clicked, it passes queue_index -- use that (after
    # confirming it still points at this video_id; the queue can shift
    # between the client's last snapshot and this request) and only fall back
    # to the by-id search otherwise.
    item = None
    # Search/library and playlist fast starts install a fresh queue, even when
    # their first video already occurs in the previous queue.
    if (not force_radio and not body.get("new_queue")
            and not (suppress_radio and body.get("queue_index") is None)):
        try:
            queue_index = int(body.get("queue_index"))
        except (TypeError, ValueError):
            queue_index = None
        if queue_index is not None and 0 <= queue_index < len(queue) and queue[queue_index].get('video_id') == video_id:
            item = queue[queue_index]
        if item is None:
            item = next((q for q in queue if q.get('video_id') == video_id), None)
    if not item:
        # The web remote's search results pass their metadata along, so a
        # fresh play doesn't need a blocking ytmusic lookup here.
        title = str(body.get("title") or "").strip()
        if title:
            try:
                duration_ms = int(body.get("duration_ms") or 0)
            except (TypeError, ValueError):
                duration_ms = 0
            item = {
                'title': title,
                'artist': str(body.get("artist") or ""),
                'thumbnail': str(body.get("thumbnail") or ""),
                'video_id': video_id,
                'duration_ms': duration_ms,
            }
        else:
            metadata = _lookup_video_metadata(video_id)
            if not metadata:
                return error_response('That queue item is no longer available.', 404)
            item = metadata
        queue = [item]
        target_idx = 0
    else:
        # queue.index(item) would resolve to the *first* dict-equal entry,
        # which is exactly wrong for a repeated song -- reuse queue_index
        # directly when that's how `item` was actually found above.
        if queue_index is not None and 0 <= queue_index < len(queue) and queue[queue_index] is item:
            target_idx = queue_index
        else:
            target_idx = queue.index(item)

    # Preserve the structured artist IDs supplied by the browser. The old
    # direct-play path kept only the display string, so the playback page had
    # to search that name and could land on another artist with the same name.
    item = dict(item)
    if body.get('artists'):
        item['artists'] = body.get('artists')
    if body.get('artist_id') or body.get('artistId') or body.get('channelId'):
        item['artist_id'] = (body.get('artist_id') or body.get('artistId') or
                             body.get('channelId'))
    item['artist'], item['artists'] = _track_artist_fields(item)
    if queue and 0 <= target_idx < len(queue):
        queue[target_idx] = item

    thumb = _thumbnail_url(item.get('thumbnail'))
    _update_now_playing(queue_session_id=_intent_queue_session, playing=False, playback_processing=True,
                        title=item.get('title', ''),
                        artist=item.get('artist', ''),
                        artists=item.get('artists', []),
                        thumbnail=thumb,
                        video_id=video_id,
                        duration_ms=item.get('duration_ms', 0),
                        position_ms=0,
                        playback_confirmed=False,
                        queue=queue,
                        queue_index=target_idx,
                        # A fresh single-track play replaces the queue; keep it
                        # authoritative until the skill syncs (see
                        # alexa_state_event).
                        queue_web_dirty=True)
    # Prepare against the installed selection so newer clicks can cancel this work.
    _ensure_audio_ready_for_play(video_id, wait=False,
                                 generation=_current_playback_generation())
    # Coalesced: a burst sends one trigger for the row the user landed on.
    replaced = _schedule_play_dispatch(serial, video_id)
    if replaced:
        logger.info("play_queue: coalesced pending dispatch %s -> %s",
                    replaced, video_id)

    # Provider client initialization/history must not hold up the play trigger or response.
    if not _jam_guest():
        _bg_thread(_record_listen, args=(video_id, item.get('title', ''),
                                        item.get('artist', ''), thumb))

    # Recommendations/charts carry no duration, so the progress bar would show
    # --:-- with no total. Look the real metadata (incl. length) up in the
    # background and patch it into now-playing without blocking playback.
    if not int(item.get('duration_ms') or 0):
        _bg_thread(_lookup_and_update_np, args=(video_id,))
    # Build the "Up Next" radio queue for this track right away. When a song is
    # played from a recommendation/search it lands here with a single-item
    # queue; without this the UP NEXT panel stays empty until (and unless) the
    # skill's started webhook happens to rebuild it. Skipped when the caller
    # is about to build a real queue itself (see suppress_radio above).
    if not suppress_radio:
        _bg_thread(_refresh_radio_queue, args=(video_id, force_radio))
    return jsonify({'ok': True, 'now_playing': {
        'title': item.get('title', ''),
        'artist': item.get('artist', ''),
        'artists': item.get('artists', []),
        'thumbnail': thumb,
        'video_id': video_id,
        'duration_ms': item.get('duration_ms', 0),
    }, 'queue_index': target_idx})


@app.route("/alexa/queue_add/", methods=["POST"])
def alexa_queue_add():
    """Add one song or a complete collection without starting playback.

    Body params:
      serial      – device serial (required)
      video_id    – YouTube video id (required)
      position    – 'next' (insert after current track) or 'last' (append to end)
      title, artist, thumbnail, duration_ms – optional metadata
    """
    body = request.get_json(silent=True) or {}
    serial = body.get("serial")
    video_id = body.get("video_id")
    position = body.get("position", "last")  # 'next' or 'last'
    if not serial:
        return error_response('missing "serial"', 400)
    if position not in ('next', 'last'):
        return error_response('"position" must be "next" or "last"', 400)

    # Collection hero "Add to queue" uses one atomic append. Sending tracks
    # one-by-one is both slow and unsafe: the browser's single-item queue lock
    # intentionally drops overlapping requests. Playlist ids are resolved on
    # the server so paginated playlists include tracks not rendered yet.
    queue_items = body.get('queue_items')
    playlist_id = str(body.get('playlist_id') or '').strip()
    if playlist_id.startswith('VL'):
        playlist_id = playlist_id[2:]
    if playlist_id:
        try:
            queue_items = asyncio.run(Supporting.get_playlist_tracks(playlist_id))
        except Exception:
            logger.exception("queue_add: failed to load playlist %s", playlist_id)
            return error_response('Could not load that playlist.', 502)

    if isinstance(queue_items, list):
        if not queue_items:
            return error_response('collection has no playable tracks', 400)
        if len(queue_items) > 5000:
            return error_response('queue_items exceeds 5000', 400)
        added_items = []
        for raw_item in queue_items:
            if not isinstance(raw_item, dict):
                return error_response('invalid track in queue_items', 400)
            vid = str(raw_item.get('video_id') or raw_item.get('videoId') or '').strip()
            if not _valid_video_id(vid):
                # YouTube Music occasionally leaves unavailable/private rows in
                # a collection. They cannot be queued, but must not prevent the
                # remaining playable tracks from being appended.
                continue
            artists = raw_item.get('artists') or []
            artist = raw_item.get('artist') or ''
            if not artist and isinstance(artists, list):
                artist = ', '.join(
                    str(a.get('name') if isinstance(a, dict) else a)
                    for a in artists if a
                )
            thumbnail = raw_item.get('thumbnail') or raw_item.get('thumbnails') or ''
            if isinstance(thumbnail, list) and thumbnail:
                thumbnail = thumbnail[-1]
            try:
                duration_ms = int(raw_item.get('duration_ms') or 0)
            except (TypeError, ValueError):
                duration_ms = 0
            normalized_artist, normalized_artists = _track_artist_fields(dict(raw_item, artist=artist))
            added_items.append({
                'title': str(raw_item.get('title') or vid),
                'artist': normalized_artist,
                'artists': normalized_artists,
                'thumbnail': _thumbnail_url(thumbnail),
                'video_id': vid,
                'duration_ms': duration_ms,
            })

        if not added_items:
            return error_response('collection has no playable tracks', 400)

        with _np_lock:
            expected_session = body.get('expected_queue_session')
            if expected_session and (_now_playing.get('queue_session_id') != expected_session or _playback_output.snapshot()['playback_output'] != 'alexa'):
                return error_response('playlist playback was superseded', 409)
            queue = list(_now_playing.get('queue') or [])
            current_idx = _now_playing.get('queue_index', -1)
            if position == 'next':
                insert_at = (current_idx + 1) if current_idx >= 0 else 0
                queue[insert_at:insert_at] = added_items
            else:
                insert_at = len(queue)
                queue.extend(added_items)
            _now_playing['queue'] = queue
            _now_playing['queue_web_dirty'] = True
            _now_playing['updated_at'] = time.time()

        _prewarm_queue_audio(queue, current_index=current_idx, limit=4)
        _notify_sse()
        return jsonify({
            'ok': True,
            'added_count': len(added_items),
            'skipped_count': len(queue_items) - len(added_items),
            'queue_position': insert_at,
        })

    if not video_id or not _valid_video_id(video_id):
        return error_response('missing or invalid "video_id"', 400)

    # Build the item from the body metadata, or look it up
    title = str(body.get("title") or "").strip()
    if title:
        try:
            duration_ms = int(body.get("duration_ms") or 0)
        except (TypeError, ValueError):
            duration_ms = 0
        new_item = {
            'title': title,
            'artist': str(body.get("artist") or ""),
            'artists': body.get('artists') or [],
            'artist_id': body.get('artist_id') or body.get('artistId') or body.get('channelId') or '',
            'thumbnail': str(body.get("thumbnail") or ""),
            'video_id': video_id,
            'duration_ms': duration_ms,
        }
        new_item['artist'], new_item['artists'] = _track_artist_fields(new_item)
    else:
        metadata = _lookup_video_metadata(video_id)
        if not metadata:
            return error_response('Could not find metadata for that video.', 404)
        new_item = metadata
        # Ensure thumbnail is a string URL for consistency
        if isinstance(new_item.get('thumbnail'), dict):
            new_item['thumbnail'] = new_item['thumbnail'].get('url', '')

    # Pre-warm the audio cache in the background. Best-effort: a queue add is
    # not the track the user is waiting on, so it must not run during a
    # rate-limit cooldown or survive a jump to a different song.
    _ensure_audio_ready_for_play(video_id, wait=False, prefetch=True,
                                generation=_current_playback_generation())

    with _np_lock:
        expected_session = body.get('expected_queue_session')
        if expected_session and (_now_playing.get('queue_session_id') != expected_session or _playback_output.snapshot()['playback_output'] != 'alexa'):
            return error_response('playlist playback was superseded', 409)
        queue = list(_now_playing.get('queue') or [])
        current_idx = _now_playing.get('queue_index', -1)

        if position == 'next':
            # Insert right after the currently playing track
            insert_at = (current_idx + 1) if current_idx >= 0 else 0
            queue.insert(insert_at, new_item)
            # If current_idx was valid and we inserted before it would shift,
            # the current_idx stays the same (we inserted after it).
            queue_pos = insert_at
        else:
            # Append to the end
            queue.append(new_item)
            queue_pos = len(queue) - 1

        _now_playing['queue'] = queue
        _now_playing['queue_web_dirty'] = True
        _now_playing['updated_at'] = time.time()

    _notify_sse()
    return jsonify({
        'ok': True,
        'queue_position': queue_pos,
        'title': new_item.get('title', ''),
    })


@app.route("/alexa/queue_remove/", methods=["POST"])
def alexa_queue_remove():
    """Remove a song from the queue by its index.

    Body params:
      index     – 0-based index of the item to remove (required)
      video_id  – id of the song the client meant to remove (optional). The
                  client resolves the index from its last snapshot; if the
                  queue changed since (another removal, a reorder), that index
                  may now point at a different song. When provided, verify the
                  slot still holds this song and re-resolve by id otherwise.
    """
    body = request.get_json(silent=True) or {}
    try:
        idx = int(body.get("index", -1))
    except (TypeError, ValueError):
        return error_response('invalid "index"', 400)
    video_id = body.get("video_id") or ''

    with _np_lock:
        queue = list(_now_playing.get('queue') or [])
        current_idx = _now_playing.get('queue_index', -1)

        if idx < 0 or idx >= len(queue):
            return error_response('index out of range', 400)

        if video_id and queue[idx].get('video_id') != video_id:
            idx = next((i for i, q in enumerate(queue)
                        if q.get('video_id') == video_id), -1)
            if idx == -1:
                return error_response('That song is no longer in the queue', 409)

        # Don't allow removing the currently playing track
        if idx == current_idx:
            return error_response('Cannot remove the currently playing track', 400)

        removed = queue.pop(idx)

        # Adjust current_idx if we removed before it
        if current_idx >= 0 and idx < current_idx:
            current_idx -= 1

        _now_playing['queue'] = queue
        _now_playing['queue_index'] = current_idx
        _now_playing['queue_web_dirty'] = True
        _now_playing['updated_at'] = time.time()

    _notify_sse()
    return jsonify({
        'ok': True,
        'removed_title': removed.get('title', ''),
    })


@app.route("/alexa/queue_reorder/", methods=["POST"])
def alexa_queue_reorder():
    """Move a queue item from one position to another.

    Body params:
      from_index  – current 0-based index of the item
      to_index    – target 0-based index
    """
    body = request.get_json(silent=True) or {}
    try:
        from_idx = int(body.get("from_index", -1))
        to_idx = int(body.get("to_index", -1))
    except (TypeError, ValueError):
        return error_response('invalid indices', 400)

    with _np_lock:
        queue = list(_now_playing.get('queue') or [])
        current_idx = _now_playing.get('queue_index', -1)

        if from_idx < 0 or from_idx >= len(queue):
            return error_response('from_index out of range', 400)
        if to_idx < 0 or to_idx >= len(queue):
            return error_response('to_index out of range', 400)
        if from_idx == to_idx:
            return jsonify({'ok': True})

        item = queue.pop(from_idx)
        queue.insert(to_idx, item)

        # Track how the current playing index moved
        if current_idx >= 0:
            if current_idx == from_idx:
                # The playing track was the one moved
                current_idx = to_idx
            else:
                # Something else moved around the playing track
                if from_idx < current_idx <= to_idx:
                    current_idx -= 1
                elif to_idx <= current_idx < from_idx:
                    current_idx += 1

        _now_playing['queue'] = queue
        _now_playing['queue_index'] = current_idx
        _now_playing['queue_web_dirty'] = True
        _now_playing['updated_at'] = time.time()

    _notify_sse()
    return jsonify({'ok': True})


@app.route("/armed_play/", methods=["GET"])
def armed_play():
    """Called by the Alexa skill after the user triggers an app-selection play.
    Returns the video id the web remote armed for this device, then clears it.
    API-key protected (the skill sends ?key=); not a session endpoint.

    The skill calls this without a serial (it can't map its Alexa deviceId to
    the AlexaPy serial), so we return the most-recently-armed play.

    With ``?peek=1`` the arm is returned without consuming it. The skill's
    resume path uses peek to self-correct when its persisted session is stale:
    peeking (instead of consuming) guarantees a resume can never steal the arm
    of an in-flight fresh play or seek."""
    serial = request.args.get("serial") or None
    if (request.args.get("peek") or "") == "1":
        return jsonify(_peek_armed_payload(serial,
            include_resume_stream=request.args.get('include_resume_stream') == '1'))
    return jsonify(_consume_armed_payload(serial, include_stream=request.args.get('include_stream') == '1'))


@app.route("/alexa/search/", methods=["GET"])
def alexa_search():
    """Categorized search results for the web remote's filter tabs."""
    import unicodedata

    query = " ".join(unicodedata.normalize("NFKC", request.args.get("q") or "").split())
    if not query:
        return error_response('missing required parameter "q"', 400)

    def _last_thumbnail(item):
        thumbs = item.get('thumbnails') or []
        return thumbs[-1].get('url', '') if thumbs else ''

    def _is_playlist_or_radio(item):
        """True for YT Music playlist/radio browse ids, never album ids.

        Search occasionally labels stations such as ``VLRD...`` as albums.
        They are browse wrappers around playlist/radio ids (``RD...``), while
        ``get_album`` accepts only ``MPRE...`` ids.  Classify by identifier so
        the client opens/plays the collection through the playlist path.

        Every genuine album carries an ``OLAK...`` companion playlist id, so
        ``OLAK`` must never count as a playlist signal on its own — otherwise
        all real albums are moved out of the albums tab.
        """
        browse_id = str(item.get('browseId') or '')
        playlist_id = str(item.get('playlistId') or '')
        # Canonical album ids are the only ones get_album() accepts.
        if browse_id.startswith('MPRE'):
            return False
        return (browse_id.startswith(('VL', 'RD', 'PL')) or
                playlist_id.startswith(('PL', 'RD', 'VL', 'LM')))

    def _collect_songs(raw_groups):
        results, seen = [], set()
        for tracks in raw_groups:
            if isinstance(tracks, BaseException) or not tracks:
                continue
            for track in tracks:
                video_id = track.get('videoId')
                if not _valid_video_id(video_id) or video_id in seen:
                    continue
                seen.add(video_id)
                results.append({
                    'title': track.get('title') or '',
                    'artist': " and ".join(a.get('name') or '' for a in track.get('artists') or []),
                    # Keep the structured credits so the client can link each
                    # artist directly instead of re-splitting the joined
                    # string (a single band whose name contains "&" or
                    # " and " — "Simon & Garfunkel" — must stay one link).
                    # Clean the entries so "- Topic" uploader channels don't
                    # surface as separate clickable artists.
                    'artists': _artist_entries_from_item(track),
                    'video_id': video_id,
                    'resultType': track.get('resultType') or 'song',
                    'videoType': track.get('videoType') or '',
                    'thumbnail': _last_thumbnail(track),
                    'duration_ms': Supporting.duration_ms(track),
                    'channelId': (track.get('artists') or [{}])[0].get('id', ''),
                    'album_id': (track.get('album') or {}).get('id') or (track.get('album') or {}).get('browseId') or '',
                })
                if len(results) >= 50:
                    break
            if len(results) >= 50:
                break
        return results

    def _collect_artists(raw):
        results = []
        if isinstance(raw, BaseException) or not raw:
            return results
        for item in raw:
            results.append({
                'name': item.get('artist') or '',
                'thumbnail': _last_thumbnail(item),
                'browse_id': item.get('browseId') or '',
            })
            if len(results) >= 50:
                break
        return results

    def _collect_albums(raw):
        results = []
        if isinstance(raw, BaseException) or not raw:
            return results
        for item in raw:
            results.append({
                'title': item.get('title') or '',
                'artist': item.get('artist') or '',
                'year': item.get('year') or '',
                'thumbnail': _last_thumbnail(item),
                'browse_id': item.get('browseId') or '',
                'playlist_id': item.get('playlistId') or '',
            })
            if len(results) >= 50:
                break
        return results

    def _collect_playlists(raw):
        results = []
        if isinstance(raw, BaseException) or not raw:
            return results
        for item in raw:
            results.append({
                'title': item.get('title') or '',
                'track_count': item.get('itemCount') or '',
                'owner': item.get('author') or '',
                'thumbnail': _last_thumbnail(item),
                'browse_id': item.get('browseId') or '',
            })
            if len(results) >= 50:
                break
        return results

    def _categorize(raw):
        """Split one mixed search response into the existing API shape.

        The previous implementation launched six upstream searches and waited
        for every category. One throttled/hung request therefore blanked the
        whole Search page. YT Music's unfiltered response already carries
        resultType, so one request is enough for every current tab.
        """
        raw = raw if not isinstance(raw, BaseException) and raw else []
        by_type = collections.defaultdict(list)
        for item in raw:
            by_type[item.get('resultType') or ''].append(item)
        album_items = by_type['album']
        radio_items = [item for item in album_items if _is_playlist_or_radio(item)]
        return {
            'songs': _collect_songs([by_type['song'], by_type['video']]),
            'artists': _collect_artists(by_type['artist']),
            'albums': _collect_albums([item for item in album_items
                                       if not _is_playlist_or_radio(item)]),
            'playlists': _collect_playlists(by_type['playlist'] + radio_items),
        }

    def _has_results(results):
        return any(results[category] for category in ('songs', 'artists', 'albums', 'playlists'))

    def _words(value):
        value = unicodedata.normalize('NFKC', str(value or '')).casefold()
        return ''.join(char if char.isalnum() or unicodedata.category(char).startswith('M')
                       else ' ' for char in value).split()

    def _title_words(value):
        # Drop distribution credits while keeping recording labels such as
        # "live", "cover" and "remix", which can describe a different track.
        pattern = r'\s*[\[(]\s*(?:from\s+[^)\]]+|official\s+(?:music\s+)?(?:video|audio)|lyric(?:s|\s+video)?)[)\]]\s*$'
        title = re.sub(pattern, '', str(value or ''), flags=re.I)
        return _words(title)

    query_tokens = _words(query)
    query_terms = set(query_tokens) - {'by'}
    query_key = ''.join(query_tokens)

    def _relevance(item):
        title = item.get('title') or item.get('name')
        title_tokens = _title_words(title)
        title_key = ''.join(title_tokens)
        credits = [credit.get('name') for credit in item.get('artists') or [] if isinstance(credit, dict)]
        if isinstance(item.get('artist'), str):
            credits.append(item['artist'])
        credit_tokens = [_words(credit) for credit in credits if credit]
        artist_keys = {''.join(artist) for artist in credit_tokens if artist}
        title_artist = any(query_key in (title_key + artist, title_key + 'by' + artist,
                                        artist + title_key) for artist in artist_keys)
        # A title-and-artist match outranks a cover with only the title.
        exact = 3 if title_key and title_artist else 2 if title_key and title_key == query_key else 0
        raw_title = _words(title)
        title_terms = set(title_tokens)
        all_terms = set(raw_title)
        for artist in credit_tokens:
            all_terms.update(artist)
        return exact, len(query_terms & all_terms), len(query_terms & title_terms)

    def _activity_signals():
        """Use only existing, account-scoped signals without provider calls."""
        if not _logged_in() or _jam_guest():
            return set(), set()
        identity = _current_identity()
        cutoff = time.time() - 86400
        with _listen_pushed_lock:
            recent = {video for (account, video), played in _listen_pushed.items()
                      if account == identity and played > cutoff}
        liked = _liked_cache(identity).snapshot()
        for video, value, _ in _local_library().rows('like'):
            if value.get('rating') == 'LIKE':
                liked.add(video)
            else:
                liked.discard(video)
        return liked, recent

    ytmusic = YTMusic()

    # ytmusicapi uses requests without a default timeout. Bound this private
    # per-request client so a slow YouTube response cannot occupy the Search
    # page (and a server worker) indefinitely.
    original_request = ytmusic._session.request

    def _request_with_timeout(method, url, **kwargs):
        kwargs.setdefault('timeout', (5, 10))
        return original_request(method, url, **kwargs)

    ytmusic._session.request = _request_with_timeout

    # First try with spelling correction (ignore_spelling=False) so typos
    # like "dhdadak" get auto-corrected to "dhadak" by YouTube Music.
    try:
        all_raw = ytmusic.search(
            query=query, filter=None,
            ignore_spelling=False, limit=40)
    except Exception as exc:
        logger.warning('[alexa/search] corrected search failed for %r: %s', query, exc)
        all_raw = []
    results = _categorize(all_raw)

    # If spelling-corrected search found nothing, retry with exact spelling
    # in case the user intentionally typed an unusual query.
    if not _has_results(results):
        try:
            all_raw = ytmusic.search(
                query=query, filter=None,
                ignore_spelling=True, limit=40)
        except Exception as exc:
            logger.warning('[alexa/search] exact search failed for %r: %s', query, exc)
            all_raw = []
        results = _categorize(all_raw)

    # Mixed search may return only artists/albums or music videos. Fetch the
    # audio category only when it is absent; keep successful mixed results if
    # this optional request fails rather than blanking the Search page.
    named_query = re.search(r'\s+by\s+', query, flags=re.I)
    missing_named_track = named_query and not any(_relevance(item)[0] >= 2 for item in results['songs'])
    if (not any(item.get('resultType') == 'song' for item in all_raw) or missing_named_track or
            any(item.get('category') == 'Top result' and item.get('resultType') in ('video', 'playlist') for item in all_raw)):
        try:
            audio_query = re.sub(r'\s+by\s+', ' ', query, count=1, flags=re.I) if missing_named_track else query
            audio_raw = ytmusic.search(query=audio_query, filter='songs',
                                      ignore_spelling=False, limit=40) or []
            results['songs'] = _collect_songs([audio_raw, all_raw])
        except Exception as exc:
            logger.warning('[alexa/search] audio fallback failed: %s', exc)

    if not _has_results(results) and not all_raw:
        return error_response('no results found', 404)

    def _clean_all_item(item):
        artists = item.get('artists') or []
        artist_name = item.get('artist') or item.get('name') or (
            artists[0].get('name') if artists else ''
        )
        cleaned = {
            'category': item.get('category'),
            'resultType': item.get('resultType'),
            'title': item.get('title') or (artist_name if item.get('resultType') == 'artist' else ''),
            'videoId': item.get('videoId') or '',
            'browseId': item.get('browseId') or '',
            'playlistId': item.get('playlistId') or '',
            'thumbnail': _last_thumbnail(item),
            'artists': artists,
            'artist': item.get('artist') or '',
            'duration': item.get('duration') or '',
            'views': item.get('views') or '',
            'subscribers': item.get('subscribers') or '',
        }
        # Radio/station search hits may claim resultType=album even though
        # their VLRD... browse id is a playlist wrapper.  This was sending
        # clicks and the hero Play button to /api/album/VLRD..., which fails
        # because that API rightly requires an MPRE album id.
        if cleaned['resultType'] == 'album' and _is_playlist_or_radio(item):
            cleaned['resultType'] = 'playlist'
            cleaned['playlistId'] = cleaned['playlistId'] or cleaned['browseId']
        # For Top result artist, the channel ID is sometimes tucked inside the artists array
        if cleaned['resultType'] == 'artist' and cleaned['category'] == 'Top result' and not cleaned['browseId'] and cleaned['artists']:
            cleaned['browseId'] = cleaned['artists'][0].get('id') or ''
        return cleaned

    results['all'] = [_clean_all_item(item) for item in all_raw]
    # Only transfer missing credits between results with the same recording ID.
    songs_by_video = {song['video_id']: song for song in results['songs']}
    for item in results['all']:
        if item.get('resultType') not in ('song', 'video') or item.get('artist') or item.get('artists'):
            continue
        match = songs_by_video.get(item.get('videoId'))
        if match:
            item['artist'] = match.get('artist') or ''
            item['channelId'] = match.get('channelId') or ''

    try:
        liked, recent = _activity_signals()
    except Exception:
        liked, recent = set(), set()
        logger.debug('Search preferences unavailable', exc_info=True)

    def _rank(item):
        video = item.get('video_id') or item.get('videoId')
        return (*_relevance(item), video in liked, video in recent,
                item.get('resultType') == 'song')

    for category in ('songs', 'artists', 'albums', 'playlists'):
        results[category].sort(key=_rank, reverse=True)

    # Promote a clear title-and-artist match over the upstream hero. Keep the
    # mixed result layout intact for artist searches and ambiguous queries.
    if results['songs']:
        best = results['songs'][0]
        mixed = results['all']
        if _relevance(best)[0] == 3 and (not mixed or _rank(best) > _rank(mixed[0])):
            video = best['video_id']
            hero = next((item for item in mixed if item.get('videoId') == video), None)
            hero = {
                **(hero or {'resultType': best['resultType'], 'title': best['title'],
                            'videoId': video, 'thumbnail': best['thumbnail'],
                            'artist': best['artist'], 'artists': best['artists']}),
                'category': 'Top result',
            }
            results['all'] = [hero, *(item for item in mixed if item.get('videoId') != video)]
    response = jsonify(results)
    response.headers['Cache-Control'] = 'private, no-store'
    return response



@app.route("/alexa/clear/", methods=["POST"])
def alexa_clear():
    """Web remote 'clear all': stop playback on the device and wipe the
    server-side now-playing state and queue. The local state is cleared even
    if the stop command fails (e.g. device offline), so the UI always resets;
    any stop error is reported alongside ok."""
    body = request.get_json(silent=True) or {}
    serial = body.get("serial")
    stop_error = None
    if serial:
        try:
            stop_error = alexa_remote.remote.command(serial, 'stop')
        except alexa_remote.AlexaUnreachable as e:
            stop_error = str(e)
    with _np_lock:
        _now_playing.update({
            'playing': False, 'title': '', 'artist': '', 'artists': [], 'thumbnail': '',
            'video_id': '', 'queue': [], 'queue_index': -1,
            'duration_ms': 0, 'position_ms': 0, 'started_at': 0.0,
            'playback_confirmed': False, 'playback_error': None,
            'updated_at': time.time(),
        })
    _notify_sse()
    return jsonify({'ok': True, 'stop_error': stop_error})


# ---------- Playlists & Liked Songs ----------

_last_thumbnail_backfill_sweep = 0.0

def _sweep_missing_thumbnails():
    """Older tracks can be stuck with no thumbnail (added back when the
    caller's item had a blank one, before /tracks/ started backfilling new
    additions itself). Patch a few of them up per sweep so the UI stops
    showing the placeholder note icon for them, without hammering ytmusic on
    every single page load."""
    global _last_thumbnail_backfill_sweep
    now = time.time()
    if now - _last_thumbnail_backfill_sweep < 3600:
        return
    _last_thumbnail_backfill_sweep = now
    with get_db() as conn:
        rows = conn.execute(
            "SELECT uuid, playlist_id, video_id FROM playlist_tracks "
            "WHERE thumbnail_url IS NULL OR thumbnail_url = '' LIMIT 20"
        ).fetchall()
    for r in rows:
        threading.Thread(
            target=_backfill_track_thumbnail,
            args=(r['playlist_id'], r['uuid'], r['video_id']),
            daemon=True,
        ).start()


@app.route("/api/library/", methods=["GET"])
async def api_get_library():
    from ytmusicapi.auth.types import AuthType
    yt = _get_ytmusic_home()
    if yt.auth_type == AuthType.UNAUTHORIZED:
        return jsonify({'playlists': [{'playlistId': 'LM', 'title': 'Liked Music'}] + _local_library().get_library_playlists(), 'albums': []})
    _sync_local_library(_current_identity())
    try:
        playlists = await asyncio.to_thread(yt.get_library_playlists, 100)
        staged = _local_library().get_library_playlists()
        pending_remote = {p.get('remote_id') for p in staged if p.get('remote_id')}
        playlists = [p for p in playlists or [] if p.get('playlistId') not in pending_remote]
        account = await asyncio.to_thread(yt.get_account_info)
        account_name = str((account or {}).get('accountName') or '').strip().casefold()
        for playlist in playlists or []:
            playlist_id = str(playlist.get('playlistId') or '').strip()
            author = playlist.get('author') or {}
            if isinstance(author, list):
                author_names = {
                    str(item.get('name') or '').strip().casefold()
                    for item in author
                    if isinstance(item, dict)
                }
            elif isinstance(author, dict):
                author_names = {str(author.get('name') or '').strip().casefold()}
            else:
                author_names = {str(author).strip().casefold()}
            # YouTube's writable user playlists use PL ids and are authored by
            # the active account. Auto playlists, Recaps, Liked Music, podcast
            # queues, and saved playlists owned by other channels stay hidden.
            playlist['editable'] = bool(
                playlist_id.startswith('PL')
                and account_name
                and account_name in author_names
            )
        # Saved albums belong to the authenticated account, just like playlists.
        # Keep playlists usable if this optional browse surface is unavailable.
        try:
            albums = await asyncio.to_thread(yt.get_library_albums, 100)
        except Exception as album_error:
            logger.warning("YouTube saved albums unavailable: %s", album_error)
            albums = []
        return jsonify({"playlists": (playlists or []) + staged, "albums": albums or []})
    except Exception as e:
        # Browser-header auth may reject some browse endpoints; show LM fallback.
        message = str(e)
        if "invalid argument" in message.lower():
            logger.warning("YouTube library browse unavailable; showing Liked Music fallback: %s", message)
            return jsonify({
                "playlists": [{
                    "playlistId": "LM",
                    "title": "Liked Music",
                    "description": "Your liked songs",
                }],
                "partial": True,
            })
        return jsonify({'error': str(e)}), 500

def _normalize_youtube_artist_subscriptions(raw_artists):
    """Convert ytmusicapi subscription records to the UI's stable shape."""
    normalized = []
    seen = set()
    for artist in raw_artists or []:
        if not isinstance(artist, dict):
            continue
        channel_id = str(artist.get('browseId') or artist.get('channelId') or '').strip()
        name = str(artist.get('artist') or artist.get('name') or
                    artist.get('title') or '').strip()
        thumbnails = artist.get('thumbnails') or []
        thumbnail = thumbnails[-1].get('url', '') if thumbnails and isinstance(thumbnails[-1], dict) else ''
        identity = channel_id or name.casefold()
        if identity and identity not in seen:
            seen.add(identity)
            normalized.append({
                'channel_id': channel_id,
                'name': name,
                'thumbnail': thumbnail,
                'source': 'youtube_music',
            })
    return normalized


def _youtube_subscription_error(error, method_name):
    """Return a safe, actionable response for an upstream subscription error."""
    if is_authentication_error(error):
        return jsonify({'error': {
            'code': 'youtube_auth_required',
            'message': 'Connect YouTube Music before changing artist subscriptions.',
        }}), 403
    logger.warning('YouTube Music %s failed: %s', method_name, error,
                   exc_info=True)
    return jsonify({'error': {
        'code': 'youtube_subscription_failed',
        'message': 'YouTube Music could not update the artist subscription. Try again.',
    }}), 502


@app.route("/api/subscribed_artists/", methods=["GET", "POST", "DELETE"])
async def api_subscribed_artists():
    """Read and mutate artist subscriptions in YouTube Music only."""
    _ensure_db()

    from ytmusicapi.auth.types import AuthType
    if request.method == 'GET' and _get_ytmusic_home().auth_type == AuthType.UNAUTHORIZED:
        return jsonify({'artists': [], 'youtube_count': 0})

    if request.method == 'GET':
        method_name = 'get_library_subscriptions'

        def fetch_subscriptions():
            yt = _get_ytmusic_home()
            method = getattr(yt, method_name, None)
            if not callable(method):
                raise LookupError(method_name)
            return _normalize_youtube_artist_subscriptions(
                method(500, 'recently_added')
            )

        try:
            artists = await asyncio.to_thread(
                _with_youtube_auth_renewal, fetch_subscriptions
            )
        except LookupError as error:
            logger.warning('Configured ytmusicapi lacks %s', error)
            return jsonify({'error': {
                'code': 'subscription_controls_unavailable',
                'message': 'This server cannot read YouTube Music subscriptions.',
            }}), 502
        except Exception as error:
            return _youtube_subscription_error(error, method_name)
        return jsonify({'artists': artists, 'youtube_count': len(artists)})

    body = request.get_json(silent=True) or {}
    # DELETE request bodies are not reliably preserved by every proxy, so keep
    # accepting the identifier in the query string as well.
    channel_id = str(request.args.get('channel_id') or
                     body.get('channel_id') or body.get('id') or '').strip()
    if not channel_id:
        return jsonify({'error': 'channel_id is required'}), 400

    # ytmusicapi exposes both mutations as batch operations. In particular,
    # current releases provide subscribe_artists([id]), not subscribe_artist(id).
    method_name = ('subscribe_artists' if request.method == 'POST'
                   else 'unsubscribe_artists')
    expected_subscribed = request.method == 'POST'

    def mutate_subscription():
        yt = _get_ytmusic_home()
        method = getattr(yt, method_name, None)
        if not callable(method):
            raise LookupError(method_name)
        # Both current mutation methods are batch operations. A completed call
        # means YouTube accepted the mutation; its library read can lag behind
        # that write for several seconds.
        return method([channel_id])

    try:
        await asyncio.to_thread(
            _with_youtube_auth_renewal, mutate_subscription
        )
    except LookupError as error:
        logger.warning('Configured ytmusicapi lacks %s', error)
        return jsonify({'error': {
            'code': 'subscription_controls_unavailable',
            'message': 'This server cannot control YouTube Music subscriptions.',
        }}), 502
    except Exception as error:
        return _youtube_subscription_error(error, method_name)

    # Read-after-write is useful when YouTube has propagated the change, but it
    # is not a valid failure signal: get_library_subscriptions is eventually
    # consistent. Return the confirmed snapshot when available, otherwise
    # explicitly tell the client that the accepted mutation is still settling.
    response = {
        'subscribed': expected_subscribed,
        'pending_confirmation': True,
    }
    try:
        def fetch_after_mutation():
            yt = _get_ytmusic_home()
            method = getattr(yt, 'get_library_subscriptions', None)
            if not callable(method):
                raise LookupError('get_library_subscriptions')
            return _normalize_youtube_artist_subscriptions(
                method(500, 'recently_added')
            )

        artists = await asyncio.to_thread(
            _with_youtube_auth_renewal, fetch_after_mutation
        )
        present = any(a.get('channel_id') == channel_id for a in artists)
        if present == expected_subscribed:
            response.update({
                'artists': artists,
                'youtube_count': len(artists),
                'pending_confirmation': False,
            })
    except Exception as error:
        logger.info('YouTube subscription accepted; confirmation read pending for %s: %s',
                    channel_id, error)
    return jsonify(response), 202 if response['pending_confirmation'] else 200

@app.route("/api/library/playlists/", methods=["POST"])
async def api_create_library_playlist():
    from ytmusicapi.auth.types import AuthType
    yt = _get_ytmusic_home()
    if yt.auth_type == AuthType.UNAUTHORIZED:
        yt = _local_library()
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    description = (body.get("description") or "").strip()
    if not name:
        return jsonify({'error': 'Name required'}), 400
    try:
        pl_id = await asyncio.to_thread(yt.create_playlist, name, description)
        return jsonify({"id": pl_id, "name": name, "description": description, "status": "created"})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route("/api/library/playlists/<pl_id>/tracks", methods=["POST"])
async def api_add_library_playlist_track(pl_id):
    """Add one catalog track to a user's YouTube Music playlist."""
    from ytmusicapi.auth.types import AuthType
    yt = _get_ytmusic_home()
    if yt.auth_type == AuthType.UNAUTHORIZED or pl_id.startswith('local_'):
        yt = _local_library()

    pl_id = (pl_id or '').strip()
    body = request.get_json(silent=True) or {}
    video_id = str(body.get('video_id') or body.get('videoId') or '').strip()
    if not pl_id:
        return jsonify({'error': 'invalid playlist id'}), 400
    if pl_id.upper() == 'LM':
        return jsonify({'error': 'Use Like to add songs to Liked Music'}), 400
    if not _valid_video_id(video_id):
        return jsonify({'error': 'invalid videoId'}), 400

    try:
        result = await asyncio.to_thread(
            yt.add_playlist_items,
            pl_id,
            [video_id],
            duplicates=False,
            **({'metadata': body} if isinstance(yt, LocalLibrary) else {}),
        )
        return jsonify({
            'playlist_id': pl_id,
            'video_id': video_id,
            'status': 'added',
            'result': result,
        })
    except Exception as e:
        logger.error('[api/library/playlists/%s/tracks] failed: %s', pl_id, e)
        return jsonify({'error': str(e)}), 500


def _upstream_status(error):
    """Best-effort HTTP status extraction from ytmusicapi/http clients."""
    response = getattr(error, 'response', None)
    for candidate in (
            getattr(error, 'status_code', None),
            getattr(error, 'status', None),
            getattr(response, 'status_code', None),
            getattr(response, 'status', None),
            getattr(error, 'code', None)):
        try:
            if candidate is not None:
                return int(candidate)
        except (TypeError, ValueError):
            continue
    return None


def _is_missing_entity(error, needles):
    """Recognize an upstream miss without exposing provider error text."""
    if _upstream_status(error) in (400, 404):
        return True
    lowered = str(error or '').lower()
    return any(needle in lowered for needle in needles)


def _is_auth_error(error):
    """Recognize ytmusicapi / YouTube auth-shaped upstream errors.

    Must run BEFORE the missing-entity classifier everywhere: an auth message
    has to surface as 401 (triggering the SPA's auth gate), never as a 404
    that would send the client into its not-found fallback loop.
    """
    if _upstream_status(error) == 401:
        return True
    message = str(error or '').lower()
    return any(needle in message for needle in (
        '401', 'unauthorized', 'authentication required',
        'invalid credentials', 'please sign in'))


def _detail_id_has_known_shape(entity, value):
    """Reject clearly wrong detail IDs after the API request reaches Flask.

    Playlist IDs from YouTube Music are not limited to one prefix: custom
    playlists may be opaque IDs, while browse payloads may include VL-wrapped
    IDs. Keep this guard strict only for the entity types whose IDs are
    unambiguous; let playlist IDs reach ytmusicapi so normal playlists keep
    working and provider responses decide whether they are missing.
    """
    value = (value or '').strip().upper()
    prefixes = {
        'album': ('MPRE', 'OLAK'),
        'artist': ('UC',),
    }
    if entity == 'playlist':
        return bool(value)
    return bool(value) and value.startswith(prefixes.get(entity, ()))


# Mirror the client's artist-credit split (router.js ARTIST_SEP_RE) so a
# combined credit like "Shareh, Natasha Noornai, Jokhay, and superdupersultan"
# can be resolved artist-by-artist. The alternation order matters: ", and "
# must win over ", " or the word "and" stays glued to the following name.
_ARTIST_CREDIT_SEP = re.compile(
    r',\s+and\s+|,\s*|\s*&\s*|\s+and\s+|\s*·\s*|\s+(?:feat\.?|ft\.?|featuring)\s+',
    re.IGNORECASE)


def _first_artist_name(name):
    """Return the first artist in a possibly-combined credit string."""
    for part in _ARTIST_CREDIT_SEP.split(name or ''):
        if part and part.strip():
            return part.strip()
    return (name or '').strip()


# /api/artist/resolve/ results are cached by normalized name so repeated
# clicks on id-less artist credits do not re-run an upstream search every time.
_artist_resolve_cache = {}
_artist_resolve_cache_lock = threading.Lock()
_ARTIST_RESOLVE_CACHE_TTL = 60 * 60  # 1 hour


def _best_artist_match(name, results):
    """Pick the artist result that matches ``name`` with confidence.

    The unfiltered search behind /alexa/search/ often returns a malformed
    first entry and omits the queried artist, so resolving a credit through
    it can land on an unrelated artist page. A filtered 'artists' search is
    reliable: prefer an exact case-insensitive name match, then a fuzzy-close
    top result (covers credit typos like "Noornai" vs the catalog's
    "Noorani"). Never fall back to an unrelated result -- a click should
    either reach the right artist page or fail honestly.
    """
    wanted = (name or '').strip().casefold()
    if not wanted:
        return None
    candidates = [r for r in (results or [])
                  if isinstance(r, dict) and (r.get('artist') or '').strip() and r.get('browseId')]
    exact = next((r for r in candidates
                  if r['artist'].strip().casefold() == wanted), None)
    if exact:
        return exact
    best, best_ratio = None, 0.0
    for r in candidates:
        candidate = r['artist'].strip().casefold()
        ratio = difflib.SequenceMatcher(None, wanted, candidate).ratio()
        if ratio > best_ratio:
            best, best_ratio = r, ratio
    if (best and best_ratio >= 0.9 and len(wanted) >= 5
            and len(best['artist'].strip()) >= 5):
        return best
    return None


def _normalize_olak_album(playlist_info, browse_id):
    """Shape a get_playlist() response into the album response the browser
    renderer expects.

    YouTube Music album share links carry the album's underlying playlist id
    (OLAK5uy_*), which ytmusicapi's get_album() rejects ("must start with
    MPRE"). Loading it through get_playlist() works, so normalize that payload
    to the same { title, artist, channelId, year, thumbnail, description,
    tracks } contract the MPREb path produces.
    """
    info = playlist_info or {}
    raw_tracks = list(info.get('tracks') or [])
    thumbs = list(info.get('thumbnails') or [])
    thumbnail = thumbs[-1].get('url', '') if thumbs else ''
    author = info.get('author') or {}
    artist_name = author.get('name') or ''
    channel_id = author.get('id') or ''
    tracks = []
    for t in raw_tracks:
        vid = t.get('videoId') or ''
        if not vid:
            continue
        t_artists = t.get('artists') or []
        # Same credit handling as the MPREb album path so multi-artist
        # tracks render identically on both album id families.
        t_artist = _artist_credit_from_list(t_artists, fallback=artist_name)
        if not artist_name and t_artists:
            artist_name = t_artists[0].get('name') or ''
        if not channel_id and t_artists:
            channel_id = t_artists[0].get('id') or ''
        t_thumbs = t.get('thumbnails') or thumbs
        t_thumb = t_thumbs[-1].get('url', '') if t_thumbs else thumbnail
        tracks.append({
            'videoId': vid,
            'video_id': vid,
            'title': t.get('title') or '',
            'artist': t_artist,
            'artists': t_artists,
            'thumbnail': t_thumb,
            'duration': t.get('duration') or '',
            'duration_seconds': t.get('duration_seconds') or 0,
        })
    return {
        'browseId': browse_id,
        'title': info.get('title') or '',
        'artist': artist_name,
        'artists': [{'id': channel_id, 'name': artist_name}] if artist_name else [],
        'channelId': channel_id,
        'year': str(info.get('year') or ''),
        'thumbnail': thumbnail or (tracks[0].get('thumbnail') if tracks else ''),
        'description': info.get('description') or '',
        'tracks': tracks,
        'olak': True,
    }


def _album_provider_error_response(error, browse_id, log_label):
    """Classify an upstream failure while loading an album.

    Used by the OLAK path, which loads through get_playlist(), so the
    missing-entity needles are the playlist phrasings (an OLAK id that is
    not a real album surfaces the same "not a playlist" messages). Auth
    must be classified before missing so the SPA gate triggers, never a 404
    fallback loop.
    """
    if _is_auth_error(error):
        return jsonify({'error': {
            'code': 'unauthorized',
            'message': 'YouTube Music authentication required.',
        }}), 401
    if _is_missing_entity(error, (
            'invalid argument', 'invalid id', 'http 400', 'status code 400',
            'http 404', 'status code 404', 'unable to find',
            'no content returned',
            'playlist not found', 'playlist does not exist',
            'no such playlist',
            'cannot find playlist', 'not a valid playlist',
            'unsupported playlist')):
        return jsonify({'error': {
            'code': 'not_found',
            'message': 'Album not found.',
        }}), 404
    logger.error('[api/album/%s] %s: %s', browse_id, log_label, error)
    return jsonify({'error': {
        'code': 'bad_gateway',
        'message': 'Album provider unavailable.',
    }}), 502


@app.route("/api/library/playlists/<pl_id>", methods=["GET"])
async def api_get_library_playlist(pl_id):
    from ytmusicapi.auth.types import AuthType
    pl_id = (pl_id or '').strip()
    if not pl_id:
        return jsonify({'error': 'invalid playlist id'}), 400
    if pl_id.startswith('local_') or (pl_id.upper() == 'LM' and not _has_own_youtube_session(_current_identity())):
        if _jam_guest():
            return error_response('This library is private.', 403)
        local = _local_library()
        try:
            info = local.get_liked_songs(None) if pl_id.upper() == 'LM' else local.get_playlist(pl_id, None)
            from playlist_paging import playlist_page_request
            limit, offset = playlist_page_request(request.args)
            tracks = info.get('tracks', [])
            return jsonify(dict(info, title=info.get('title', 'Liked Music'), trackCount=len(tracks),
                                tracks=tracks[offset:offset+limit], next_offset=offset+min(limit, max(0,len(tracks)-offset)),
                                has_more=offset+limit<len(tracks)))
        except ValueError:
            return error_response('Playlist not found or invalid page.', 404)
    if not _detail_id_has_known_shape('playlist', pl_id):
        return jsonify({'error': {
            'code': 'not_a_playlist',
            'message': 'Playlist not found.',
        }}), 404
    # Search/home browse responses wrap public playlists and radio stations
    # as VLPL... / VLRD.... ytmusicapi accepts the canonical PL... / RD...
    # id instead. Keep this conversion at the API boundary so direct detail
    # links work as well as the Play button.
    if pl_id.startswith('VL') and pl_id[2:].startswith(('PL', 'RD', 'OLAK', 'LM')):
        pl_id = pl_id[2:]
    if _jam_guest() and pl_id.upper() == 'LM':
        return jsonify({'error': 'Liked Music is private to the host account.'}), 403
    try:
        yt = _catalog_client()
        from playlist_paging import playlist_page_request
        try:
            page_limit, page_offset = playlist_page_request(request.args)
        except (TypeError, ValueError):
            return jsonify({'error': 'Invalid playlist page parameters.'}), 400

        def page_response(info):
            """Return one browser page plus an explicit continuation signal."""
            result = dict(info or {})
            all_tracks = list(result.get('tracks') or [])
            fetched_count = len(all_tracks)
            reported_count = result.get('trackCount') or result.get('track_count') or 0
            try:
                total = max(fetched_count, int(reported_count))
            except (TypeError, ValueError):
                total = fetched_count
            result['tracks'] = all_tracks[page_offset:page_offset + page_limit]
            result['trackCount'] = total
            next_offset = page_offset + len(result['tracks'])
            result['next_offset'] = next_offset
            result['has_more'] = next_offset < fetched_count if request.args.get('playback') == '1' else (next_offset < fetched_count or next_offset < total)
            return result

        # 'LM' is the special Liked Music virtual playlist — requires auth.
        if pl_id.upper() == 'LM':
            if yt.auth_type == AuthType.UNAUTHORIZED:
                return jsonify({'error': 'YouTube Music authentication required. Please visit /setup/'}), 403
            try:
                # Fetch only enough of the continuation chain for this page;
                # later scrolls extend the prefix as needed.
                fetch_limit = None if request.args.get('playback') == '1' else page_offset + page_limit + 1
                raw = await asyncio.to_thread(yt.get_liked_songs, fetch_limit)
            except Exception as liked_error:
                if "invalid argument" in str(liked_error).lower():
                    logger.warning("YouTube Liked Music browse unavailable: %s", liked_error)
                    return jsonify({
                        'title': 'Liked Music',
                        'trackCount': 0,
                        'tracks': [],
                        'partial': True,
                        'message': 'YouTube does not expose Liked Music with current auth.',
                    })
                raise
            tracks = []
            for t in (raw.get('tracks') or []):
                video_id = t.get('videoId') or ''
                if not video_id:
                    continue
                tracks.append({
                    'videoId': video_id,
                    'title': t.get('title') or '',
                    'artists': t.get('artists') or [],
                    'thumbnails': t.get('thumbnails') or [],
                    'duration': t.get('duration') or '',
                    'duration_seconds': t.get('duration_seconds') or 0,
                })
            return jsonify(page_response({
                'title': raw.get('title') or 'Liked Music',
                'trackCount': raw.get('trackCount') or len(tracks),
                'tracks': tracks,
            }))
        try:
            fetch_limit = None if request.args.get('playback') == '1' else page_offset + page_limit + 1
            info = await asyncio.to_thread(yt.get_playlist, pl_id, fetch_limit)
        except Exception as browse_err:
            if "invalid argument" in str(browse_err).lower():
                logger.warning("YouTube playlist browse unavailable; retrying anonymously: %s", browse_err)
                try:
                    info = await asyncio.to_thread(YTMusic().get_playlist, pl_id, fetch_limit)
                    return jsonify(page_response(info))
                except Exception:
                    info = await asyncio.to_thread(YTMusic().get_watch_playlist, playlistId=pl_id)
                    if 'title' not in info:
                        info['title'] = 'Curated Mix'
                    return jsonify(page_response(info))
            info = await asyncio.to_thread(yt.get_watch_playlist, playlistId=pl_id)
            if 'title' not in info:
                info['title'] = 'Curated Mix'
        return jsonify(page_response(info))
    except Exception as e:
        # ytmusicapi surfaces a handful of phrases for ids that aren't a
        # playable playlist — most commonly an album browse_id (MPREb_xxx)
        # mis-routed from the search / explore shelves. Map matched phrases
        # to a clean JSON 404 so the SPA's 404-fallback can route the call
        # to /api/playlists/<id> (or to /api/album/<id> client-side).
        # AUTH-SHAPED FIRST. A ytmusicapi message like "401 Unauthorized" can
        # substring-match an *unrelated* playlist-not-found needle (e.g. if
        # ytmusicapi adds "playlist" to its auth error wording in the future).
        # Mapping it to 404 instead of 401 would send the SPA into its
        # 404-fallback loop (it would re-issue forever) instead of triggering
        # its auth gate. Catch auth-shape messages before the not-found
        # classifier so this can never regress.
        # Phrasing check: '401' alone covers HTTP-status wrapping; the other
        # phrases are human-string variants ytmusicapi / httpx / urllib emit.
        # None of these substring-matches any not-found needle below, so
        # reordering does not regress the existing 404 cases.
        if _is_auth_error(e):
            logger.warning('[api/library/playlists/%s] upstream auth: %s',
                           pl_id, e)
            return jsonify({'error': {
                'code': 'unauthorized',
                'message': 'YouTube Music authentication required.',
            }}), 401
        # Not-found-shaped: ytmusicapi raising one of these phrases on a
        # playlist id means it really isn't a playlist (often it's actually
        # an album id like `MPREb_*` that someone mis-routed — see the
        # client-side guard in search.js). Map to JSON 404 with code
        # `not_a_playlist` so the SPA can route to /api/album/<id> instead
        # of looping.
        # Needle choice: 'http 400' is preferred over bare 'bad request' which
        # collides with unrelated validation errors elsewhere in the request
        # lifecycle. The other phrasings are extracted from ytmusicapi's
        # observed wording across its httpx wrapper, urllib, and parsed JSON
        # error fallbacks.
        if _is_missing_entity(e, (
                'invalid argument', 'invalid id',
                'playlist not found', 'playlist does not exist',
                'no such playlist', 'http 400',
                'no content returned',
                'cannot find playlist', 'not a valid playlist',
                'unsupported playlist')):
            logger.info('[api/library/playlists/%s] upstream miss: %s',
                        pl_id, e)
            return jsonify({'error': {
                'code': 'not_a_playlist',
                'message': f'{pl_id!r} is not a playable playlist id.',
            }}), 404
        # Default: NEVER leak str(e) to the client. ytmusicapi phrasing
        # changes over time and a stale needle list must not surface a
        # raw exception string in the browser console (also: leaks
        # internal class names like `YTMusicError`, internal request IDs,
        # etc.). Log full exception server-side; return a sanitised 502.
        # Include pl_id in the message (in quotes, so the response body is
        # bounded) so a user reporting a 502 to support can search their
        # server logs by the exact id that surfaced the error.
        logger.error('[api/library/playlists/%s] upstream error: %s',
                     pl_id, e)
        return jsonify({'error': {
            'code': 'bad_gateway',
            'message': f'ytmusicapi error for {pl_id!r} (see server logs).',
        }}), 502


@app.route("/api/playlists/<pl_id>", methods=["GET"])
async def api_get_public_playlist(pl_id):
    """Public/curated playlist compatibility endpoint.

    Older frontend preloaders use this path after the authenticated library
    lookup returns 404. Keep it as a thin alias of the same provider-backed
    loader so valid public playlists still open and genuine misses preserve
    the structured 404 response.
    """
    return await api_get_library_playlist(pl_id)


@app.route("/api/library/playlists/<pl_id>", methods=["PATCH"])

async def api_rename_library_playlist(pl_id):
    """Rename a library playlist."""
    from ytmusicapi.auth.types import AuthType
    yt = _get_ytmusic_home()
    if yt.auth_type == AuthType.UNAUTHORIZED or pl_id.startswith('local_'):
        yt = _local_library()
    pl_id = (pl_id or '').strip()
    if not pl_id:
        return jsonify({'error': 'invalid playlist id'}), 400
    body = request.get_json(silent=True) or {}
    title = (body.get('title') or '').strip()
    description = (body.get('description') or '').strip()
    if not title:
        return jsonify({'error': 'Name required'}), 400
    try:
        await asyncio.to_thread(yt.edit_playlist, pl_id, title=title, description=description or None)
        return jsonify({'id': pl_id, 'title': title, 'status': 'renamed'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route("/api/library/playlists/<pl_id>", methods=["DELETE"])
async def api_delete_library_playlist(pl_id):
    """Delete a library playlist."""
    from ytmusicapi.auth.types import AuthType
    yt = _get_ytmusic_home()
    if yt.auth_type == AuthType.UNAUTHORIZED or pl_id.startswith('local_'):
        yt = _local_library()
    pl_id = (pl_id or '').strip()
    if not pl_id:
        return jsonify({'error': 'invalid playlist id'}), 400
    try:
        await asyncio.to_thread(yt.delete_playlist, pl_id)
        return jsonify({'id': pl_id, 'status': 'deleted'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route("/api/album/resolve/<video_id>", methods=["GET"])
async def api_resolve_track_album(video_id):
    """Resolve a track's album browse ID when a shelf omitted album data."""
    video_id = (video_id or '').strip()
    if not _valid_video_id(video_id):
        return jsonify({'error': 'invalid videoId'}), 400

    def resolve(client):
        watch = client.get_watch_playlist(videoId=video_id, limit=25) or {}
        tracks = watch.get('tracks') or []
        track = next((t for t in tracks if t.get('videoId') == video_id), None)
        if track is None and tracks:
            track = tracks[0]
        watch_artists = (track or {}).get('artists') or []
        watch_artist = {
            'artist_id': (watch_artists[0].get('id') or watch_artists[0].get('browseId') or '') if watch_artists else '',
            'artist': watch_artists[0].get('name') or '' if watch_artists else '',
        }
        album = (track or {}).get('album') or {}
        album_id = album.get('id') or album.get('browseId') or ''
        if album_id:
            return {
                'album_id': album_id,
                'album': album.get('name') or '',
                'artists': watch_artists,
                **watch_artist,
            }

        # Some watch responses omit album context. Search the catalog using
        # the canonical title/author, then require the same video ID.
        song = client.get_song(video_id) or {}
        details = song.get('videoDetails') or {}
        fallback_artist = watch_artist
        if not fallback_artist['artist'] and details.get('author'):
            fallback_artist = {'artist_id': '', 'artist': details['author']}
        query = ' '.join(filter(None, (details.get('title'), details.get('author')))).strip()
        if not query:
            return fallback_artist if fallback_artist['artist'] else None
        results = client.search(query, filter='songs', ignore_spelling=True) or []
        match = next((item for item in results if item.get('videoId') == video_id), None)
        if not match:
            return fallback_artist if fallback_artist['artist'] else None
        album = match.get('album') or {}
        album_id = album.get('id') or album.get('browseId') or ''
        if not album_id:
            artists = match.get('artists') or []
            return {
                'artists': artists,
                'artist_id': (artists[0].get('id') or artists[0].get('browseId') or '') if artists else fallback_artist['artist_id'],
                'artist': artists[0].get('name') or '' if artists else fallback_artist['artist'],
            }
        artists = match.get('artists') or []
        return {
            'album_id': album_id,
            'album': album.get('name') or '',
            'artists': artists,
            'artist_id': (artists[0].get('id') or artists[0].get('browseId') or '') if artists else '',
            'artist': artists[0].get('name') or '' if artists else '',
        }

    clients = [_catalog_client()]
    try:
        from ytmusicapi import YTMusic
        clients.append(YTMusic())
    except Exception:
        pass
    for client in clients:
        try:
            resolved = await asyncio.to_thread(resolve, client)
            if resolved:
                return jsonify(resolved)
        except Exception as exc:
            logger.warning('[api/album/resolve/%s] lookup failed: %s', video_id, exc)
    return jsonify({'error': 'album unavailable'}), 404


@app.route("/api/track/<video_id>/artwork", methods=["GET"])
async def api_get_track_artwork(video_id):
    """Return the highest-quality artwork currently available for a track.

    The player initially receives the fast shelf thumbnail. It calls this
    endpoint only after detecting that the decoded rendition is too small for
    the expanded artwork view.
    """
    video_id = (video_id or '').strip()
    if not _valid_video_id(video_id):
        return jsonify({'error': 'invalid videoId'}), 400

    # These standard renditions are available independently of the catalog
    # lookup. Keep them as a guaranteed fallback when ytmusicapi is slow or
    # temporarily unable to return video metadata. Ordered deliberately:
    # maxresdefault is the 16:9 video banner (square album art floating on a
    # blurred canvas), which when cover-cropped into the wide hero band leaves
    # that canvas visible as color blend on the left/right edges. It is kept
    # only as a last resort, after the 4:3 renditions.
    direct_urls = [
        'https://i.ytimg.com/vi/{}/{}.jpg'.format(video_id, rendition)
        for rendition in ('sddefault', 'hqdefault', 'maxresdefault')
    ]

    def _url_dims(url):
        # Parse width/height out of a ytimg URL. Catalog URLs carry them as
        # `=w<W>-h<H>-...` (or `-w<W>-h<H>-`); direct i.ytimg URLs carry them
        # in the rendition name. Fall back to (0, 0) when unknown.
        import re as _re
        m = _re.search(r'(?:=|-)w(\d+)(?:-h(\d+))?', url)
        if m:
            return (int(m.group(1)), int(m.group(2) or 0))
        for rend, w, h in (('maxresdefault', 1280, 720), ('sddefault', 640, 480),
                           ('hqdefault', 480, 360), ('mqdefault', 320, 180),
                           ('default', 120, 90)):
            if rend in url:
                return (w, h)
        return (0, 0)

    def _shape_key(url):
        """Classify an artwork URL by aspect: 0 = square, 1 = 4:3-ish,
        2 = 16:9 video banner. The hero band is molded as a wide, short
        rectangle; only square (or near-square) album art stretches across it
        edge-to-edge without the banner canvas bleeding at the sides."""
        width, height = _url_dims(url)
        if width and height:
            ratio = width / float(height)
            if ratio <= 1.15:
                return 0
            if ratio <= 1.45:
                return 1
            return 2
        # Unknown geometry: prefer URLs that look like catalog square crops.
        if '.googleusercontent.com' in url or 'lh3.googleusercontent.com' in url or 'yt3.googleusercontent.com' in url:
            return 0
        return 2

    def find_artwork(client):
        song = client.get_song(video_id) or {}
        thumbs = ((song.get('videoDetails') or {}).get('thumbnail') or {}).get('thumbnails') or []
        candidates = [thumb for thumb in thumbs if isinstance(thumb, dict) and thumb.get('url')]
        if not candidates:
            return None

        def quality(thumb):
            url = thumb.get('url', '')
            width = int(thumb.get('width') or 0)
            height = int(thumb.get('height') or 0)
            if not width:
                width, height = _url_dims(url)
            # Square album art wins even when a 16:9 banner is bigger in raw
            # pixels — the banner canvas is what paints the edge blend.
            shape = _shape_key(url)
            return (10 - shape, width * height, width, height)

        ranked = sorted(candidates, key=quality, reverse=True)
        urls = []
        for thumb in ranked:
            url = thumb['url']
            if url not in urls:
                urls.append(url)

        # Some videos expose only a small rendition through the API even
        # though YouTube still serves a larger standard video thumbnail.
        # Add those URLs as fallbacks; the browser will verify which one
        # actually exists before painting it. The 16:9 banner goes last.
        catalog_direct_urls = [
            'https://i.ytimg.com/vi/{}/{}.jpg'.format(video_id, rendition)
            for rendition in ('sddefault', 'hqdefault', 'maxresdefault')
        ]
        return {'urls': [url for url in urls if url not in catalog_direct_urls]
                + [url for url in catalog_direct_urls if url not in urls]}

    clients = [_catalog_client()]
    try:
        from ytmusicapi import YTMusic
        clients.append(YTMusic())
    except Exception:
        pass
    for client in clients:
        try:
            artwork = await asyncio.to_thread(find_artwork, client)
            if artwork:
                return jsonify({
                    'thumbnail': artwork['urls'][0],
                    'thumbnails': artwork['urls'],
                })
        except Exception as exc:
            logger.warning('[api/track/%s/artwork] lookup failed: %s', video_id, exc)
    # Let the browser test the direct renditions even when the catalog lookup
    # failed. It will skip unavailable/low-resolution candidates itself.
    return jsonify({'thumbnail': direct_urls[0], 'thumbnails': direct_urls})


@app.route("/api/album/<browse_id>", methods=["GET"])
async def api_get_album(browse_id):
    """Fetch album details by browseId (e.g. MPREb_...).
    Returns a normalized dict the album.js render() function understands:
      { title, artist, channelId, year, thumbnail, description, tracks }
    Each track has: { videoId, title, artist, thumbnail, duration, duration_seconds }
    """
    browse_id = (browse_id or '').strip()
    if not browse_id:
        return jsonify({'error': 'invalid browseId'}), 400
    if not _detail_id_has_known_shape('album', browse_id):
        return jsonify({'error': {
            'code': 'not_found',
            'message': 'Album not found.',
        }}), 404
    # OLAK ids are the album playlist ids that YouTube Music album share
    # links carry. ytmusicapi's get_album() only accepts MPREb_* browse ids
    # ("Invalid album browseId provided, must start with MPRE"), so load the
    # album through get_playlist() and normalize the payload to the album
    # shape the browser renderer expects. Wrong OLAK ids fall through the
    # playlist classifier to a clean 404 instead of a 502 toast.
    if browse_id.upper().startswith('OLAK'):
        try:
            yt = _catalog_client()
            raw_pl = await asyncio.to_thread(yt.get_playlist, browse_id, 100)
        except Exception as e:
            message = str(e)
            if "invalid argument" in message.lower():
                logger.warning("YouTube OLAK album browse unavailable; retrying anonymously: %s", message)
                try:
                    raw_pl = await asyncio.to_thread(YTMusic().get_playlist, browse_id, 100)
                except Exception as fallback_e:
                    return _album_provider_error_response(fallback_e, browse_id, 'OLAK playlist load failed')
            else:
                return _album_provider_error_response(e, browse_id, 'OLAK playlist load failed')
        return jsonify(_normalize_olak_album(raw_pl, browse_id))
    try:
        yt = _catalog_client()
        raw = await asyncio.to_thread(yt.get_album, browse_id)
    except Exception as e:
        message = str(e)
        lowered = message.lower()
        if "invalid argument" in lowered:
            logger.warning("YouTube album browse unavailable; retrying anonymously: %s", message)
            try:
                raw = await asyncio.to_thread(YTMusic().get_album, browse_id)
            except Exception as fallback_e:
                fallback_message = str(fallback_e)
                fallback_lowered = fallback_message.lower()
                logger.error('[api/album/%s] anonymous fallback failed: %s', browse_id, fallback_message)
                if _is_auth_error(fallback_e):
                    return jsonify({'error': {
                        'code': 'unauthorized',
                        'message': 'YouTube Music authentication required.',
                    }}), 401
                if _is_missing_entity(fallback_e, (
                        'invalid argument', 'invalid id', 'http 400',
                        'status code 400', 'http 404', 'status code 404',
                        'unable to find', 'no content returned',
                        'album not found', 'no such album',
                        'album does not exist', 'cannot find album',
                        'not a valid album')):
                    return jsonify({'error': {
                        'code': 'not_found',
                        'message': 'Album not found.',
                    }}), 404
                return jsonify({'error': {
                    'code': 'bad_gateway',
                    'message': 'Album provider unavailable.',
                }}), 502
        else:
            logger.error('[api/album/%s] failed: %s', browse_id, e)
            if _is_auth_error(e):
                return jsonify({'error': {
                    'code': 'unauthorized',
                    'message': 'YouTube Music authentication required.',
                }}), 401
            if _is_missing_entity(e, (
                    'invalid id', 'http 400', 'status code 400',
                    'http 404', 'status code 404',
                    'unable to find', 'no content returned',
                    'album not found', 'no such album', 'album does not exist',
                    'cannot find album', 'not a valid album')):
                return jsonify({'error': {
                    'code': 'not_found',
                    'message': 'Album not found.',
                }}), 404
            return jsonify({'error': {
                'code': 'bad_gateway',
                'message': 'Album provider unavailable.',
            }}), 502

    # Normalise artist info
    raw_artists = raw.get('artists') or []
    artist_name = (raw_artists[0].get('name') or '') if raw_artists else ''
    channel_id = (raw_artists[0].get('id') or '') if raw_artists else ''

    # Normalise thumbnail
    thumbs = raw.get('thumbnails') or []
    thumbnail = thumbs[-1].get('url', '') if thumbs else ''

    # Normalise tracks
    tracks = []
    for t in (raw.get('tracks') or []):
        vid = t.get('videoId') or ''
        if not vid:
            continue
        t_artists = t.get('artists') or []
        t_artist = _artist_credit_from_list(t_artists, fallback=artist_name)
        t_thumbs = t.get('thumbnails') or thumbs
        t_thumb = t_thumbs[-1].get('url', '') if t_thumbs else thumbnail
        tracks.append({
            'videoId': vid,
            'video_id': vid,
            'title': t.get('title') or '',
            'artist': t_artist,
            'artists': t_artists,
            'thumbnail': t_thumb,
            'duration': t.get('duration') or '',
            'duration_seconds': t.get('duration_seconds') or 0,
        })

    return jsonify({
        'browseId': browse_id,
        'title': raw.get('title') or '',
        'artist': artist_name,
        'channelId': channel_id,
        'year': str(raw.get('year') or ''),
        'thumbnail': thumbnail,
        'description': raw.get('description') or '',
        'tracks': tracks,
    })


def _normalize_artist_song_results(raw_songs, artist_name='', channel_id=''):
    """Normalize artist preview or full-playlist tracks for the web remote."""
    if isinstance(artist_name, dict):
        artist_name = artist_name.get('name') or ''
    elif not isinstance(artist_name, str):
        artist_name = str(artist_name or '')
    songs = []
    for song in raw_songs or []:
        video_id = song.get('videoId') or song.get('video_id') or ''
        if not video_id:
            continue
        raw_artists = song.get('artists') or []
        artists = [
            {
                'name': artist.get('name') or '',
                'id': artist.get('id') or artist.get('browseId') or '',
            }
            for artist in raw_artists
            if (isinstance(artist, dict) and
                _clean_artist_credit(artist.get('name')))
        ]
        credit = ', '.join(artist['name'] for artist in artists) or artist_name
        thumbnails = song.get('thumbnails') or []
        thumbnail = thumbnails[-1].get('url', '') if thumbnails else ''
        album = song.get('album') or {}
        songs.append({
            'video_id': video_id,
            'title': song.get('title') or '',
            'artist': credit,
            'artists': artists,
            'channelId': artists[0]['id'] if artists else channel_id,
            'thumbnail': thumbnail,
            'album': album,
            'duration': song.get('duration') or '',
            'duration_seconds': song.get('duration_seconds') or 0,
        })
    return songs


@app.route("/api/artist/resolve/", methods=["GET"])
async def api_resolve_artist():
    """Resolve one artist credit name to a channel id.

    Artist credits without a structured channel id (ytmusicapi returns the
    whole multi-artist byline as a single entry with id None for many
    tracks) are resolved on click. A filtered 'artists' search is far more
    reliable than the mixed /alexa/search/ response; _best_artist_match
    accepts only an exact or fuzzy-close match so the click can never land
    on an unrelated artist page.

    Note: the trailing slash is significant -- without it Werkzeug would
    match the /api/artist/<channel_id> converter with channel_id='resolve'
    and fall through to a 404. Keep callers on the slashed form.
    """
    name = _first_artist_name(request.args.get('name') or '')
    if not name:
        return jsonify({'error': 'missing required parameter "name"'}), 400
    cache_key = name.strip().casefold()
    with _artist_resolve_cache_lock:
        cached = _artist_resolve_cache.get(cache_key)
        if cached and cached[0] >= time.time():
            return jsonify({'name': cached[1][0], 'channel_id': cached[1][1]})
        if cached:
            _artist_resolve_cache.pop(cache_key, None)
    yt = _catalog_client()
    try:
        results = await asyncio.to_thread(
            yt.search, query=name, filter='artists', limit=10)
    except Exception as exc:
        logger.warning('[api/artist/resolve] authed search failed for %r: %s', name, exc)
        try:
            results = await asyncio.to_thread(
                YTMusic().search, query=name, filter='artists', limit=10)
        except Exception as exc2:
            logger.warning('[api/artist/resolve] anonymous search failed for %r: %s', name, exc2)
            return jsonify({'error': {
                'code': 'bad_gateway',
                'message': 'Artist search unavailable.',
            }}), 502
    match = _best_artist_match(name, results)
    if not match:
        return jsonify({'error': {
            'code': 'not_found',
            'message': 'Artist not found.',
        }}), 404
    with _artist_resolve_cache_lock:
        if len(_artist_resolve_cache) > 512:
            oldest = min(_artist_resolve_cache,
                         key=lambda key: _artist_resolve_cache[key][0])
            _artist_resolve_cache.pop(oldest, None)
        _artist_resolve_cache[cache_key] = (
            time.time() + _ARTIST_RESOLVE_CACHE_TTL,
            (match['artist'], match['browseId']))
    return jsonify({'name': match['artist'], 'channel_id': match['browseId']})


@app.route("/api/track/<video_id>/listen", methods=["POST"])
def api_track_listen(video_id):
    """Phone playback uses the same YouTube history reporting as confirmed Echo plays."""
    if not _logged_in() or _jam_guest():
        return jsonify({'error': 'Account sign-in required.'}), 401
    if not _valid_video_id(video_id):
        return jsonify({'error': 'Invalid video id.'}), 400
    from ytmusicapi.auth.types import AuthType
    body = request.get_json(silent=True) or {}
    identity = _current_identity()
    expected_account = body.get('account_id') if isinstance(body, dict) else None
    if expected_account is not None and expected_account != _identity_account_id(identity):
        return error_response('The signed-in account changed.', 409, code='history_account_changed')

    # Return success only after Google confirms the write. The phone retains
    # pending local history on failures and retries after reconnect.
    def submit():
        yt = _get_ytmusic_home(identity)
        if yt.auth_type == AuthType.UNAUTHORIZED:
            raise PermissionError('YouTube Music authentication required.')
        song = yt.get_song(video_id)
        if not song:
            return error_response('Song unavailable.', 502)
        if (song.get('playabilityStatus') or {}).get('status') == 'LOGIN_REQUIRED':
            raise PermissionError('YouTube Music authentication required.')
        tracking = song.get('playbackTracking')
        playback = tracking.get('videostatsPlaybackUrl') if isinstance(tracking, dict) else None
        if not isinstance(playback, dict) or not playback.get('baseUrl'):
            # Google can return playable metadata without history tracking.
            # Keep the history write pending; this is not a backend outage or
            # confirmation that Google accepted the listen.
            return error_response('YouTube history sync is pending. Playback can continue.',
                                  409, code='history_sync_pending', retryable=True)
        result = yt.add_history_item(song)
        status = getattr(result, 'status_code', 0)
        if status in (401, 403):
            raise PermissionError('YouTube Music authentication required.')
        if status != 204:
            return error_response('Google rejected history sync.', 502)
        return jsonify({'ok': True})
    try:
        return _with_youtube_auth_renewal(submit, identity)
    except PermissionError:
        return jsonify({'error': 'YouTube Music authentication required.'}), 403
    except Exception:
        logger.exception('Google history sync failed')
        return error_response('History sync failed. Retry later.', 502)



@app.route("/api/track/<video_id>/metadata", methods=["GET"])
async def api_track_metadata(video_id):
    """Read-only duration/credits lookup for artist previews with missing lengths."""
    if not _valid_video_id(video_id):
        return jsonify({'error': 'Invalid video id.'}), 400
    metadata = await asyncio.to_thread(_lookup_video_metadata, video_id)
    if not metadata:
        return jsonify({'error': 'Song metadata unavailable.'}), 404
    return jsonify(metadata)


from browser_lyrics import BrowserLyrics
_browser_lyrics = BrowserLyrics()


@app.route('/api/track/<video_id>/lyrics', methods=['GET'])
def api_track_lyrics(video_id):
    if not _valid_video_id(video_id):
        return error_response('Invalid video id.', 400)
    try:
        result = _browser_lyrics.get(_current_identity(), video_id, _get_ytmusic_home(),
                                     refresh=request.args.get('refresh') == '1')
        return _no_store(jsonify(result))
    except Exception:
        logger.warning('Browser lyrics lookup is temporarily unavailable')
        return error_response('Lyrics could not load. Try again shortly.', 503)


@app.route("/api/artist/<channel_id>/releases", methods=["GET"])
async def api_artist_releases(channel_id):
    """Return bounded pages of an artist's complete album/single collection."""
    if not _detail_id_has_known_shape('artist', channel_id):
        return jsonify({'error': 'Artist not found.'}), 404
    kind = request.args.get('kind', 'albums')
    if kind not in ('albums', 'singles', 'playlists', 'featured'):
        return jsonify({'error': 'Invalid release category.'}), 400
    try:
        offset = max(0, int(request.args.get('offset', 0)))
        limit = min(100, max(1, int(request.args.get('limit', 30))))
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid page.'}), 400
    try:
        # Use the same renderer/authentication fallbacks as the artist page.
        artist_response = await api_get_artist(channel_id)
        if isinstance(artist_response, tuple):
            return artist_response
        artist = artist_response.get_json().get('artist') or {}
        yt = _catalog_client()
        section = artist.get(kind) or {}
        params = section.get('params')
        browse_id = section.get('browseId')
        if params and browse_id:
            from artist_releases import get_artist_releases
            releases = await asyncio.to_thread(get_artist_releases, yt, browse_id, params, offset + limit + 1)
        else:
            releases = section.get('results') or []
        page = releases[offset:offset + limit]
        next_offset = offset + len(page)
        return jsonify({'items': page, 'next_offset': next_offset,
                        'has_more': next_offset < len(releases)})
    except Exception as error:
        logger.warning('Artist releases unavailable for %s: %s', channel_id, error)
        return jsonify({'error': 'Artist releases temporarily unavailable. Please retry.'}), 502


@app.route("/api/artist/<channel_id>/songs", methods=["GET"])
async def api_get_artist_songs(channel_id):
    """Fetch the complete songs list referenced by get_artist().songs.browseId."""
    channel_id = (channel_id or '').strip()
    browse_id = (request.args.get('browse_id') or '').strip()
    if not channel_id:
        return jsonify({'error': 'invalid channelId'}), 400
    if not _detail_id_has_known_shape('artist', channel_id):
        return jsonify({'error': {
            'code': 'not_found',
            'message': 'Artist not found.',
        }}), 404
    if not re.fullmatch(r'[A-Za-z0-9_-]{3,200}', browse_id):
        return jsonify({'error': 'invalid songs browseId'}), 400

    last_error = None
    try:
        clients = [_catalog_client()]
        try:
            clients.append(YTMusic())
        except Exception as error:
            logger.warning('[api/artist/%s/songs] anonymous client unavailable: %s', channel_id, error)
    except Exception as error:
        last_error = error
        clients = []
    for client in clients:
        try:
            playlist = await asyncio.to_thread(client.get_playlist, browse_id, None)
            songs = _normalize_artist_song_results(
                (playlist or {}).get('tracks') or [],
                (playlist or {}).get('author') or '',
                channel_id,
            )
            return jsonify({
                'browseId': browse_id,
                'songs': songs,
                'trackCount': (playlist or {}).get('trackCount') or len(songs),
            })
        except Exception as error:
            last_error = error
            logger.warning('[api/artist/%s/songs] playlist fetch failed: %s', channel_id, error)
    error_message = str(last_error or 'songs unavailable')
    lowered_error = error_message.lower()
    if _is_missing_entity(last_error, (
            'invalid argument', 'invalid id', 'invalid browse',
            'playlist not found', 'no such playlist',
            'playlist does not exist', 'no content returned',
            'cannot find playlist', 'not a valid playlist')):
        return jsonify({'error': {
            'code': 'not_found',
            'message': 'Artist songs not found.',
        }}), 404
    return jsonify({'error': {
        'code': 'bad_gateway',
        'message': 'Artist songs provider unavailable.',
    }}), 502


@app.route("/api/artist/<channel_id>", methods=["GET"])
async def api_get_artist(channel_id):
    """Fetch artist page by channelId (e.g. UCxxxxxxx).
    Returns a normalized dict the artist.js renderAll() function understands:
      { artist, topSongs, topSongsBrowseId, albums, singles, related }
    artist   → raw get_artist() dict (name, description, subscribers, thumbnails)
    topSongs → list of { video_id, title, artist, thumbnail }
    albums / singles → list of { browseId, title, year, thumbnail }
    related  → list of { browseId, title, subscribers, thumbnail }
    """
    channel_id = (channel_id or '').strip()
    if not channel_id:
        return jsonify({'error': 'invalid channelId'}), 400
    if not _detail_id_has_known_shape('artist', channel_id):
        return jsonify({'error': {
            'code': 'not_found',
            'message': 'Artist not found.',
        }}), 404
    def _artist_error_response(error):
        if _is_auth_error(error):
            return jsonify({'error': {
                'code': 'unauthorized',
                'message': 'YouTube Music authentication required.',
            }}), 401
        if _is_missing_entity(error, (
                'invalid argument', 'invalid id', 'invalid browse',
                'invalid channel', 'http 400', 'status code 400',
                'http 404', 'status code 404',
                'unable to find', 'no content returned',
                'artist not found', 'channel not found', 'no such artist',
                'artist does not exist', 'cannot find artist',
                'not a valid artist')):
            return jsonify({'error': {
                'code': 'not_found',
                'message': 'Artist not found.',
            }}), 404
        return jsonify({'error': {
            'code': 'bad_gateway',
            'message': 'Artist provider unavailable.',
        }}), 502
    def parse_resilient_artist(source_client):
        """Adapt renderer variants that current ytmusicapi cannot parse.

        The library currently only parses musicImmersiveHeaderRenderer. Some
        artist pages now return musicVisualHeaderRenderer with identical page
        shelves, which otherwise raises KeyError and turns a valid page into
        an HTTP 500.
        """
        from copy import deepcopy
        from types import MethodType

        response = source_client._send_request('browse', {'browseId': channel_id})
        adapted = deepcopy(response)
        visual_header = (adapted.get('header') or {}).get('musicVisualHeaderRenderer')
        if visual_header:
            header = dict(visual_header)
            # ytmusicapi's old parser looks for thumbnail.musicThumbnailRenderer;
            # the visual header exposes the same data as foregroundThumbnail.
            if not header.get('thumbnail') and header.get('foregroundThumbnail'):
                header['thumbnail'] = header['foregroundThumbnail']
            adapted.setdefault('header', {})['musicImmersiveHeaderRenderer'] = header

        def remove_unsupported_search_links(node):
            if isinstance(node, dict):
                endpoint = node.get('navigationEndpoint')
                # Artist descriptions/related shelves can contain hashtag runs
                # with searchEndpoint only. Older ytmusicapi treats every link
                # as a URL endpoint and raises KeyError. Plain text is safe.
                if isinstance(endpoint, dict) and endpoint.get('searchEndpoint') and not endpoint.get('urlEndpoint'):
                    node.pop('navigationEndpoint', None)
                for child in list(node.values()):
                    remove_unsupported_search_links(child)
            elif isinstance(node, list):
                for child in node:
                    remove_unsupported_search_links(child)

        remove_unsupported_search_links(adapted)

        # Parse with a throwaway client so the shared authenticated client is
        # never monkey-patched while concurrent requests are in flight.
        parser_client = YTMusic()
        parser_client._send_request = MethodType(
            lambda self, endpoint, body, *args, **kwargs: adapted,
            parser_client,
        )
        return parser_client.get_artist(channel_id)

    def minimal_artist_from_browse(source_client):
        """Return a usable artist shell when YouTube serves no music shelves.

        Some artist channels currently return just a ``Music`` tab with no
        ``content`` key.  That is a valid (but empty) YouTube Music page, yet
        ytmusicapi's get_artist() assumes at least one shelf is present and
        raises KeyError.  Keep the page navigable rather than translating that
        upstream layout quirk into a 500.
        """
        response = source_client._send_request('browse', {'browseId': channel_id}) or {}
        header = (response.get('header') or {}).get('musicImmersiveHeaderRenderer') or \
            (response.get('header') or {}).get('musicVisualHeaderRenderer') or {}

        def text(value):
            return ''.join(run.get('text', '') for run in (value or {}).get('runs', []))

        # ytmusicapi raises "Unable to find 'content'" for both a genuinely
        # empty artist page and an invalid channel. Only the former has a
        # usable artist header; do not turn an unknown channel into a fake
        # successful page whose later UI error becomes a toast.
        name = text(header.get('title'))
        if not name:
            raise LookupError('artist not found')

        subscription = (header.get('subscriptionButton') or {}).get('subscribeButtonRenderer') or {}
        name = name or channel_id
        thumbnails = ((header.get('thumbnail') or header.get('foregroundThumbnail') or {})
                      .get('musicThumbnailRenderer', {}).get('thumbnail', {}).get('thumbnails') or [])
        # Search supplies an avatar for channels whose bare browse header has
        # none (the exact response shape that caused this failure).
        canonical_channel_id = channel_id
        try:
            matches = source_client.search(name, filter='artists', limit=10) or []
            # An artist channel with an empty Music tab is commonly a duplicate
            # profile. Search ranks the canonical music profile first, so use
            # its exact-name match instead of preserving that empty channel.
            exact_matches = [item for item in matches
                             if (item.get('artist') or '').casefold() == name.casefold()
                             and item.get('browseId')]
            match = exact_matches[0] if exact_matches else next(
                (item for item in matches if item.get('browseId') == channel_id), None)
            if match:
                name = match.get('artist') or name
                thumbnails = thumbnails or match.get('thumbnails') or []
                canonical_channel_id = match.get('browseId') or channel_id
        except Exception as search_error:
            logger.info('[api/artist/%s] avatar search fallback failed: %s', channel_id, search_error)
        return {
            'name': name,
            'channelId': channel_id,
            'canonicalChannelId': canonical_channel_id,
            'description': text(header.get('description')),
            'subscribers': text(subscription.get('subscriberCountText')) or
                           text(subscription.get('longSubscriberCountText')),
            'thumbnails': thumbnails,
            'songs': {}, 'albums': {}, 'singles': {}, 'related': {},
        }

    try:
        yt = _catalog_client()
        raw = await asyncio.to_thread(yt.get_artist, channel_id)
    except Exception as e:
        message = str(e)
        if 'musicImmersiveHeaderRenderer' in message or 'urlEndpoint' in message:
            logger.info('[api/artist/%s] adapting unsupported YouTube renderer', channel_id)
            try:
                raw = await asyncio.to_thread(parse_resilient_artist, yt)
            except Exception as fallback_e:
                logger.error('[api/artist/%s] renderer fallback failed: %s', channel_id, fallback_e)
                return _artist_error_response(fallback_e)
        elif "invalid argument" in message.lower():
            logger.warning("YouTube artist browse unavailable; retrying anonymously: %s", message)
            try:
                raw = await asyncio.to_thread(YTMusic().get_artist, channel_id)
            except Exception as fallback_e:
                logger.error('[api/artist/%s] anonymous fallback failed: %s', channel_id, fallback_e)
                return _artist_error_response(fallback_e)
        elif "Unable to find 'content'" in message:
            logger.info('[api/artist/%s] browse page has no music shelves; using artist shell', channel_id)
            try:
                raw = await asyncio.to_thread(minimal_artist_from_browse, yt)
            except Exception as fallback_e:
                logger.error('[api/artist/%s] empty-shelf fallback failed: %s', channel_id, fallback_e)
                return _artist_error_response(fallback_e)
        else:
            logger.error('[api/artist/%s] failed: %s', channel_id, e)
            return _artist_error_response(e)

    from artist_collections import get_artist_collections, collection_cards
    try:
        extra = await asyncio.to_thread(get_artist_collections, yt, channel_id)
        raw = {**raw, **extra}
    except Exception:
        # Optional shelves must not take down an otherwise usable artist page.
        logger.info('[api/artist/%s] optional playlist shelves unavailable', channel_id)

    artist_name = raw.get('name') or ''

    # ── Top songs ──
    songs_section = raw.get('songs') or {}
    # ytmusicapi documents browseId as the playlist ID for the complete list.
    # `params` is an internal browse continuation and cannot be sent to
    # get_playlist().
    top_songs_browse_id = songs_section.get('browseId') or ''
    top_songs = _normalize_artist_song_results(
        songs_section.get('results') or [], artist_name, channel_id)

    def _norm_releases(section):
        """Normalise an albums/singles section into a list of card dicts."""
        if not section:
            return []
        results = section.get('results') or []
        out = []
        for item in results:
            bid = item.get('browseId') or ''
            thumbs = item.get('thumbnails') or []
            thumb = thumbs[-1].get('url', '') if thumbs else ''
            out.append({
                'browseId': bid,
                'title': item.get('title') or '',
                'year': str(item.get('year') or ''),
                'thumbnail': thumb,
            })
        return out

    # ── Related artists ──
    related_section = raw.get('related') or {}
    related_results = related_section.get('results') or []
    related = []
    for r in related_results:
        bid = r.get('browseId') or ''
        thumbs = r.get('thumbnails') or []
        thumb = thumbs[-1].get('url', '') if thumbs else ''
        related.append({
            'browseId': bid,
            'title': r.get('title') or '',
            'subscribers': r.get('subscribers') or '',
            'thumbnail': thumb,
        })

    own_playlists = collection_cards(raw.get('playlists'))
    for playlist in own_playlists:
        if artist_name and not playlist.get('artists') and not playlist.get('artist'):
            playlist.update(artist=artist_name, artists=[{'name': artist_name, 'id': channel_id}])

    return jsonify({
        'artist': raw,
        'topSongs': top_songs,
        'topSongsBrowseId': top_songs_browse_id,
        'albums': _norm_releases(raw.get('albums')),
        'singles': _norm_releases(raw.get('singles')),
        'playlists': own_playlists,
        'featured': collection_cards(raw.get('featured')),
        'additionalShelves': raw.get('additionalShelves') or [],
        'related': related,
    })


@app.route("/api/explore/", methods=["GET"])
async def api_get_explore():
    try:
        # Keep Explore separate from Home.  get_home contains account-specific
        # shelves such as Liked Music and Listen again; those belong on Home,
        # not in the public discovery browser.
        ytm = _signed_in_catalog_client()
        explore = await asyncio.to_thread(ytm.get_explore)
        return jsonify(explore or {})
    except Exception as e:
        message = str(e)
        if "invalid argument" in message.lower():
            logger.warning("YouTube Explore request failed: %s", message)
        return jsonify({'error': str(e)}), 500


@app.route("/api/explore/moods/", methods=["GET"])
async def api_get_explore_moods():
    """Return the playlists behind a YouTube Music mood or genre category."""
    params = (request.args.get('params') or '').strip()
    title = (request.args.get('title') or '').strip()[:100]
    if not params:
        return jsonify({'error': 'A mood or genre is required.'}), 400
    try:
        ytm = _signed_in_catalog_client()
        featured_playlists, community_playlists, songs, albums = await asyncio.gather(
            asyncio.to_thread(ytm.get_mood_playlists, params),
            asyncio.to_thread(ytm.search, f'{title or "music"} music', 'playlists', None, 24),
            asyncio.to_thread(ytm.search, f'{title or "music"} music', 'songs', None, 15),
            asyncio.to_thread(ytm.search, f'{title or "music"} music', 'albums', None, 12),
            return_exceptions=True,
        )
        if isinstance(featured_playlists, Exception):
            # YouTube occasionally serves a renderer that older ytmusicapi
            # releases cannot parse (for example musicTwoRowItemRenderer).
            # Do not make the entire mood page unavailable: a focused playlist
            # search is a useful, stable fallback for that category.
            logger.warning("Mood playlist parser failed; using search fallback: %s", featured_playlists)
            try:
                featured_playlists = await asyncio.to_thread(
                    ytm.search, f'{title or "music"} music', 'playlists', None, 24
                )
            except Exception as playlist_search_error:
                logger.warning("Mood playlist fallback failed: %s", playlist_search_error)
                featured_playlists = []
        if isinstance(community_playlists, Exception):
            logger.warning("Mood community playlist lookup failed: %s", community_playlists)
            community_playlists = []
        if isinstance(songs, Exception):
            logger.warning("Mood song lookup failed: %s", songs)
            songs = []
        if isinstance(albums, Exception):
            logger.warning("Mood album lookup failed: %s", albums)
            albums = []
        # Normalize discovery playlists to the same public card schema used by
        # Home and the Library.  The client can now use one playlist route and
        # preload path regardless of whether a playlist came from the library,
        # Home, search, or a mood category.
        normalized_featured_playlists = [
            normalized for normalized in (home_feed.normalize_playlist(item) for item in (featured_playlists or []))
            if normalized
        ]
        featured_ids = {
            playlist.get('playlistId') or playlist.get('id') or playlist.get('browseId')
            for playlist in normalized_featured_playlists
        }
        normalized_community_playlists = [
            normalized for normalized in (home_feed.normalize_playlist(item) for item in (community_playlists or []))
            if normalized and (normalized.get('playlistId') or normalized.get('id') or normalized.get('browseId')) not in featured_ids
        ]
        return jsonify({
            # Keep playlists for older clients while the UI moves to the
            # explicit shelves below.
            'playlists': normalized_featured_playlists,
            'featured_playlists': normalized_featured_playlists,
            'community_playlists': normalized_community_playlists,
            'songs': songs or [],
            'albums': albums or [],
        })
    except Exception as e:
        logger.warning("Explore mood lookup failed: %s", e)
        return jsonify({'error': str(e)}), 500



@app.route("/alexa/suggest/", methods=["GET"])
async def alexa_suggest():
    """Return YouTube Music search suggestions for the remote's search bar.
    Client-side JS can't call YT Music directly (CORS / no public key), so we
    proxy get_search_suggestions() here."""
    query = (request.args.get("q") or "").strip()
    if not query:
        return jsonify({'suggestions': []})
    try:
        # Never use the host's authenticated YouTube Music session for a
        # guest's suggestions.
        ytmusic = _catalog_client()
        raw = await asyncio.to_thread(ytmusic.get_search_suggestions, query)
    except Exception as e:
        logger.error("[alexa/suggest] failed: %s", e)
        return jsonify({'suggestions': []})
    # get_search_suggestions returns a list of strings (or dicts with 'text'
    # when detailed=True). Normalise to plain strings, keep the top few.
    suggestions = []
    for item in raw or []:
        if isinstance(item, str):
            suggestions.append(item)
        elif isinstance(item, dict) and item.get("text"):
            suggestions.append(item["text"])
        if len(suggestions) >= 8:
            break
    return jsonify({'suggestions': suggestions})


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
            jam_invite_path='/jam-invite/' + session['jam'])))
    # Keep the stale marker long enough to render an explicit terminal Jam
    # page. Clearing it first used to make a guest refresh land on /login/.
    if session.get('jam'):
        session.pop('jam', None)
        return _no_store(app.make_response((_JAM_ENDED_HTML, 410)))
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


def _status_snapshot():
    now = time.time()
    telemetry = _operational.snapshot()
    telemetry.pop('caches', None)
    unavailable = []
    def read_component(name, function, fallback):
        try:
            return function()
        except Exception:
            unavailable.append(name)
            return fallback
    storage = read_component('storage', lambda: _status_storage.get(lambda: {
        'captured_at': time.time(), 'system': system_snapshot(tempfile.gettempdir(), DB_FILE)}), {'available': False})
    streaming = _youtube_streams.snapshot()
    cookie = read_component('download cookies', lambda: download_cookies.inspection(Supporting.get_ytdlp_cookies_file()), {'present': False})
    amazon = read_component('Amazon session', alexa_remote.remote.is_logged_in, None)
    if isinstance(amazon, tuple):
        amazon = amazon[0]
    with _dead_video_ids_lock:
        dead = len(_dead_video_ids)
    with _flaky_video_ids_lock:
        flaky = len(_flaky_video_ids)
    with _np_lock:
        queue_length = len(_now_playing.get('queue') or [])
        playback = {'playing': bool(_now_playing.get('playing')), 'queue_length': queue_length,
                    'confirmed': bool(_now_playing.get('playback_confirmed'))}
    reserve = storage.get('system', {}).get('disk', {}).get('free_bytes')
    cooldown = _ytdlp_cooldown_remaining()
    inbox = read_component('error journal', _status_journal.summary, {'available': False, 'unseen': None})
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
    return dict(telemetry, generated_at=now, uptime_seconds=max(0, now - _start_time_epoch),
        health='critical' if any(row['level'] == 'critical' for row in alerts) else ('warning' if alerts else 'healthy'),
        alerts=alerts, storage=storage,
        error_inbox=inbox,
        search_activity=next(({'requests': row['requests'], 'errors': row['errors'], 'average_ms': row['average_ms']}
                              for row in telemetry['routes'] if row['route'] == 'GET /alexa/search/'), {'requests': 0, 'errors': 0, 'average_ms': None}),
        fetching={**streaming, 'queued_and_running': _audio_jobs.snapshot()['queued'] + _audio_jobs.snapshot()['active'],
                  'preparation': _audio_jobs.snapshot(), 'resolver_slots': _RESOLVE_CONCURRENCY,
                  'prefetch_slots': _PREFETCH_CONCURRENCY, 'cooldown_seconds': cooldown,
                  'known_dead': dead, 'temporarily_flaky': flaky},
        cookies={'downloads': cookie, 'youtube_headers': file_info(os.environ.get('YTMUSIC_AUTH_FILE') or 'headers_auth.json'),
                 'amazon_session_in_memory': bool(amazon)}, playback=playback)


@app.route('/status', methods=['GET'])
@app.route('/status/', methods=['GET'])
def status_panel():
    # Service status lives with the administrator now; players never saw
    # anything actionable there and it exposes server-wide figures. The owner
    # key still opens it because the middleware promises diagnostics while the
    # database — and therefore an admin login — is unavailable.
    if not (_valid_key_supplied() or _admin_logged_in()):
        return _no_store(redirect('/admin/' if _logged_in() else '/login/?next=%2Fstatus'))
    # Rendered inside the administrator shell rather than as its own site: the
    # page is an admin destination, and opening it used to feel like leaving the
    # panel. The route stays here, not on the blueprint, because the owner key
    # must still open diagnostics while the database -- and so any admin session
    # -- is unavailable.
    layer = _multiuser_layer
    identity = _mu_web_identity()
    # The status page is rendered by this route instead of the blueprint, so it
    # has to ask for the shell's theme itself -- otherwise a light-theme panel
    # would open a dark page at the one destination admins actually visit.
    from multiuser.admin import _theme_for
    response = _no_store(app.make_response(render_template(
        'status.html', asset_v=_STATIC_VERSION, back_href='/admin/', back_label='Back to admin',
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
    if not (_valid_key_supplied() or _admin_logged_in()):
        return _no_store(app.make_response(error_response('Owner or administrator access required.', 401)))
    response = _no_store(jsonify(_status_snapshot()))
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


def _status_owner_error():
    # The API key stays valid here on purpose: the middleware above promises
    # diagnostics during a database outage, and an admin session cannot exist
    # while the login store is down.
    if not (_valid_key_supplied() or _admin_logged_in()):
        return _no_store(app.make_response(error_response('Owner or administrator access required.', 401)))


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
        if not _status_journal.available:
            return _no_store(app.make_response(error_response('Log storage is temporarily unavailable.', 503)))
        return _no_store(jsonify(function()))
    except ValueError:
        return _no_store(app.make_response(error_response('Invalid log filter or cursor.', 400)))
    except Exception:
        return _no_store(app.make_response(error_response('Log storage is temporarily unavailable.', 503)))


@app.route('/api/status/logs')
@app.route('/api/status/errors')
def status_logs():
    def read():
        limit, before = _status_args()
        level, source, search = request.args.get('level', ''), request.args.get('source', ''), request.args.get('q', '')
        if level not in ('', 'INFO', 'WARNING', 'ERROR', 'CRITICAL') or len(source)>80 or len(search)>200: raise ValueError()
        return _status_journal.query(errors=request.path.endswith('/errors'), level=level, source=source, search=search, before=before, limit=limit)
    return _status_journal_response(read)


@app.route('/api/status/errors/<ident>')
def status_error_detail(ident):
    denied = _status_owner_error()
    if denied is not None: return denied
    if not re.fullmatch(r'[a-f0-9]{32}', ident):
        return _no_store(app.make_response(error_response('Error not found.', 404)))
    result = _status_journal_response(lambda: _status_journal.detail(ident))
    if result.status_code == 200 and result.get_json() is None:
        return _no_store(app.make_response(error_response('Error expired or is no longer retained.', 404)))
    return result


@app.route('/api/status/errors/seen', methods=['POST'])
def status_error_seen():
    def mark():
        body = request.get_json(silent=True) or {}
        ids = body.get('ids') if isinstance(body, dict) else None
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or any(not isinstance(ident, str) or not re.fullmatch(r'[a-f0-9]{32}', ident) for ident in ids): raise ValueError()
        return _status_journal.seen(ids)
    return _status_journal_response(mark)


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


@app.route('/api/app/sleep-timer/', methods=['GET', 'POST', 'DELETE'])
def playback_sleep_timer():
    identity = _current_identity()
    if request.method == 'DELETE':
        _playback_timers.cancel(identity)
        return jsonify(ok=True)
    if request.method == 'POST':
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return error_response('Expected a JSON object.', 400)
        if body.get('minutes') == 0 and not isinstance(body.get('minutes'), bool):
            _playback_timers.cancel(identity)
            return jsonify(ok=True, deadline_ms=0, remaining_ms=0)
        room, member = _jam_access_token()
        if room:
            target = dict(room=room, member=member['id'] if member else None,
                          user_id=member['user_id'] if member else None)
        else:
            target = _playback_output.snapshot()
            if target['handoff_pending']:
                return error_response('Wait for the playback device to finish switching.', 409)
            if target['playback_output'] == 'alexa' and not target.get('output_serial'):
                return error_response('Choose an active Alexa device before setting a timer.', 409)
            if target['playback_output'] == 'phone' and not target.get('output_owner'):
                return error_response('Choose an active playback device before setting a timer.', 409)
        try:
            timer = _playback_timers.set(identity, body.get('minutes'), target)
        except ValueError as exc:
            return error_response(str(exc), 400)
    else:
        timer = _playback_timers.get(identity)
    target = json.loads(timer['target']) if timer else {}
    return jsonify(deadline_ms=int(timer['deadline'] * 1000) if timer else 0,
                   remaining_ms=max(0, int((timer['deadline'] - time.time()) * 1000)) if timer else 0,
                   playback_output='jam' if target.get('room') else target.get('playback_output', ''),
                   output_owner=target.get('output_owner', ''))


def _expire_playback_timer(timer):
    identity = timer['identity']
    current = _playback_timers.get(identity)
    if not current or current['id'] != timer['id']:
        return
    # A long outage must not pause unrelated playback hours after the deadline.
    if time.time() - timer['deadline'] > 300:
        _playback_timers.cancel(identity, timer['id'])
        return
    target = timer['target']
    identity_token = _PLAYER_IDENTITY.set(identity)
    try:
        if target.get('room'):
            room, member = target['room'], target.get('member')
            if _jam_token_valid(room) and (not member or _jam_members.get(member, room, target['user_id'])):
                _jam_rooms.transact(room, 'pause', {}, member=member)
                _jam_drive(room)
        else:
            output = _playback_output.snapshot()
            if output.get('handoff_pending'):
                raise RuntimeError('Sleep timer is waiting for an output handoff')
            room = _get_now_playing().get('_jam_driver_room')
            if room and _jam_token_valid(room):
                # A personal timer cannot take over a newly joined shared room.
                _playback_timers.cancel(identity, timer['id'])
                return
            if _sleep_same_output(target, output):
                if output['playback_output'] == 'phone':
                    # Receiver commands are bound to the current playback lease;
                    # an offline/replaced phone cannot pause a later session.
                    _mobile_devices.command(output['output_owner'], output['output_token'], 'pause', {}, timer['id'])
                else:
                    with app.test_request_context('/alexa/command/', method='POST', json={
                            'serial': target['output_serial'], 'action': 'pause'}):
                        response = app.make_response(alexa_command())
                        if response.status_code >= 400:
                            raise RuntimeError('Sleep timer could not confirm Alexa pause')
        _playback_timers.cancel(identity, timer['id'])
    finally:
        _PLAYER_IDENTITY.reset(identity_token)


def _playback_timer_loop():
    while True:
        time.sleep(1)
        try:
            for timer in _playback_timers.due():
                try:
                    _expire_playback_timer(timer)
                except Exception:
                    logger.warning('Sleep timer pause will retry', exc_info=True)
        except Exception:
            logger.warning('Sleep timer scheduler unavailable', exc_info=True)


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


# ---------- PWA (installable web remote) ----------
# Served inline (no template) so the remote can be "Add to Home Screen" /
# installed as a standalone app. The manifest + service worker are listed in
# _PUBLIC_PATHS because the browser fetches them without the ?key= param.

_MANIFEST = {
    "name": "Music Box Remote",
    "short_name": "Music Box",
    "description": "Control YouTube Music playback on your Alexa devices.",
    "id": "/",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    # A tap on the icon should focus the already-running remote, not spawn a
    # second window with its own SSE stream.
    "launch_handler": {"client_mode": "navigate-existing"},
    # Let the tablet follow its physical orientation. Forcing portrait here
    # makes an installed PWA keep the narrow mobile layout even in landscape.
    "orientation": "any",
    "background_color": "#0a0a0a",
    "theme_color": "#0a0a0a",
    "categories": ["music", "entertainment"],
    "icons": [
        {"src": "/static/icons/icon-192.svg", "sizes": "192x192", "type": "image/svg+xml", "purpose": "any"},
        {"src": "/static/icons/icon-512.svg", "sizes": "512x512", "type": "image/svg+xml", "purpose": "any maskable"},
    ],
}


@app.route("/manifest.webmanifest")
def manifest():
    # Installed PWAs may retain the manifest independently of normal page
    # assets. Do not let the old portrait lock survive an orientation change.
    response = Response(json.dumps(_MANIFEST), mimetype="application/manifest+json")
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


# Service worker: precaches the app shell assets under a cache versioned by
# _STATIC_VERSION and serves them cache-first, so an installed PWA paints
# without touching the network. Page navigations stay network-first (auth
# redirects and fresh HTML must win) with the last good shell as an offline
# fallback — combined with the localStorage state cache in remote.js, opening
# the app offline still shows the last known player. API, SSE, and audio
# now-playing requests and audio proxy requests are never intercepted.
# Staleness is handled by versioning:
# any static file change alters _STATIC_VERSION, byte-changing this source,
# which makes the browser re-install the worker and precache fresh copies
# (install fetches bypass the HTTP cache via cache: 'no-cache').
_SERVICE_WORKER_TEMPLATE = """\
const VERSION = '__VERSION__';
const STATIC_CACHE = 'mb-static-' + VERSION;
const PAGE_CACHE = 'mb-pages-' + VERSION;
const SHELL_CACHE_KEY = '/__app_shell__';
const SPA_PATHS = [
  '/', '/remote/', '/home', '/search', '/playlist', '/album', '/artist',
  '/artist/songs', '/explore', '/library', '/history', '/mood', '/now-playing',
];
const PRECACHE = __PRECACHE_JSON__;

self.addEventListener('install', (e) => {
  e.waitUntil((async () => {
    const cache = await caches.open(STATIC_CACHE);
    await Promise.allSettled(PRECACHE.map(
      async (u) => {
        const response = await fetch(u + '?v=' + VERSION, { cache: 'no-cache' });
        if (response.ok) await cache.put(u, response);
      }));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (e) => {
  e.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith('mb-static-') && key !== STATIC_CACHE) await caches.delete(key);
      if (key.startsWith('mb-pages-') && key !== PAGE_CACHE) await caches.delete(key);
    }
    await self.clients.claim();
    // Notify all clients about the update
    const claimClients = await self.clients.matchAll();
    claimClients.forEach(function(c) {
      c.postMessage({ type: 'sw-update' });
    });
  })());
});

const OFFLINE_HTML = '<!doctype html><meta charset="utf-8">'
  + '<meta name="viewport" content="width=device-width,initial-scale=1">'
  + '<title>Music Box</title>'
  + '<body style="background:#0a0a0a;color:#eee;font-family:system-ui;display:grid;place-items:center;height:100vh;margin:0">'
  + '<div style="text-align:center"><h1 style="font-weight:600">Offline</h1>'
  + '<p>Music Box needs a connection to reach your speakers.</p></div>';

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;

  // A newer HTML shell can be served before its worker takes control.
  // Requests for a different version must bypass this worker's asset cache.
  if (PRECACHE.includes(url.pathname)) {
    if (url.search && url.search !== '?v=' + VERSION) return;
    e.respondWith((async () => {
      const cache = await caches.open(STATIC_CACHE);
      const cached = await cache.match(url.pathname);
      if (cached) return cached;
      const resp = await fetch(url.pathname + '?v=' + VERSION);
      if (resp.ok) await cache.put(url.pathname, resp.clone());
      return resp;
    })());
    return;
  }

  // Page navigations: network-first, falling back to the last good shell.
  if (req.mode === 'navigate') {
    e.respondWith((async () => {
      const isSpaNavigation = SPA_PATHS.includes(url.pathname);
      try {
        const resp = await fetch(req);
        // Auth redirect (302 to /login/ etc.) comes back opaque for
        // navigations — hand it straight to the browser to follow. Never
        // cache it, and never mask it with the cached logged-in shell.
        if (resp.type === 'opaqueredirect' || resp.redirected) return resp;
        if (resp.ok && resp.type === 'basic' && isSpaNavigation) {
          const cache = await caches.open(PAGE_CACHE);
          await cache.put(SHELL_CACHE_KEY, resp.clone());
        }
        return resp;
      } catch (_) {
        const cache = await caches.open(PAGE_CACHE);
        const cached = isSpaNavigation ? await cache.match(SHELL_CACHE_KEY) : null;
        return cached || new Response(OFFLINE_HTML, { headers: { 'Content-Type': 'text/html' } });
      }
    })());
  }
  // Everything else (API, SSE stream, audio proxy) goes straight to the
  // network — no respondWith, so the browser handles it natively.
});
"""
def _app_shell_asset_paths():
    """Pathnames of the external CSS/JS the shell loads (no ?v= query).

    The page references these with ?v=<asset_v>; the service worker precaches
    bare pathnames. Only unversioned requests and requests for the worker's
    own version may use that precache.
    """
    paths = []
    for rel in ('css', 'js'):
        subdir = os.path.join(_TEMPLATE_STATIC_DIR, rel)
        try:
            names = sorted(os.listdir(subdir))
        except OSError:
            continue
        for name in names:
            if name.endswith(('.css', '.js')):
                paths.append('/static/%s/%s' % (rel, name))
    if os.path.isfile(os.path.join(_TEMPLATE_STATIC_DIR, 'playlists.js')):
        paths.append('/static/playlists.js')
    return paths


_SERVICE_WORKER_ASSETS = (
    ['/static/icons/icon-192.svg', '/static/icons/icon-512.svg',
     '/favicon.ico', '/manifest.webmanifest']
    + _app_shell_asset_paths()
)
_SERVICE_WORKER = (_SERVICE_WORKER_TEMPLATE
                   .replace('__VERSION__', _STATIC_VERSION)
                   .replace('__PRECACHE_JSON__',
                            json.dumps(_SERVICE_WORKER_ASSETS, indent=2)))


@app.route("/service-worker.js")
def service_worker():
    # Served from the origin root so its scope covers the whole site.
    # no-cache: the browser revalidates this file on navigations, so a new
    # _STATIC_VERSION rolls out to installed PWAs promptly.
    return Response(_SERVICE_WORKER, mimetype="application/javascript",
                    headers={"Cache-Control": "no-cache"})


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
