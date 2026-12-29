"""Persistent YouTube resolver and bounded audio relay.

Signed URLs stay on a private child-process pipe. The public endpoints retain
Flask authorization and never redirect clients to a credential-bearing URL.

``Resolver`` owns the expensive, credential-scoped part (the worker process, its
Innertube session and its resolved-URL cache) and is meant to be shared by every
identity that downloads with the same cookie jar: the sign-in handshake is paid
once for the install, not once per account. ``YouTubeStream`` adds the
account-scoped playback state around it -- the stream-slot budget and the bytes
already relayed to that account's player.
"""
import atexit
import hashlib
import http.client
import logging
import json
import os
from pathlib import Path
import queue
import re
import select
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from fallback_audio import FallbackAudio, Reader
from current_audio import CurrentAudio, byte_bounds


class StreamError(Exception):
    def __init__(self, code='unavailable', status=503, headers=None):
        super().__init__(code)
        self.code, self.status = code, status
        self.headers = headers or {}


def valid_media_url(url):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == 'https' and
                (parsed.hostname or '').endswith('.googlevideo.com') and
                parsed.port in (None, 443) and not parsed.username and not parsed.password)
    except (TypeError, ValueError):
        return False


class _MediaRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not valid_media_url(newurl):
            raise StreamError('invalid_media', 502)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _RecoveringAudio:
    """Resume a broken upstream at the first byte not yet returned to the player.

    A refreshed signed URL must describe the same representation. Recovery keeps
    the original response headers and stream slot, and never repeats audio bytes.
    """
    def __init__(self, upstream, start, end, segment_end, reopen, video_id, partial, media_denied):
        self.upstream, self.position, self.end = upstream, start, end
        self.segment_end = segment_end
        self.status = 206 if partial else 200
        self.headers = {'Content-Type': upstream.headers['Content-Type'],
                        'Content-Length': str(end-start+1), 'Accept-Ranges': 'bytes'}
        if partial:
            total = upstream.headers['Content-Range'].rsplit('/', 1)[1]
            self.headers['Content-Range'] = f'bytes {start}-{end}/{total}'
        self.reopen, self.video_id = reopen, video_id
        self.attempts, self.closed = 0, False
        self.recovery_anchor = start
        self.media_denied = media_denied

    @staticmethod
    def _close_error(error):
        if isinstance(error, urllib.error.HTTPError):
            error.close()

    def _advance(self, recovery=False):
        self.upstream.close()
        if not recovery:
            try:
                self.upstream, self.segment_end = self.reopen(self.position, self.end, False)
                return
            except (OSError, urllib.error.URLError, http.client.HTTPException) as error:
                self._close_error(error)
        # Segment boundaries are normal progress; only broken transfers or
        # failed opens spend the response's two-attempt recovery budget.
        # A later outage after sustained delivery gets a fresh recovery budget.
        if self.position - self.recovery_anchor >= 1024 * 1024:
            self.attempts = 0
            self.recovery_anchor = self.position
        while True:
            if self.attempts >= 2:
                raise StreamError('upstream_interrupted', 502)
            self.attempts += 1
            try:
                self.upstream, self.segment_end = self.reopen(self.position, self.end, True)
                break
            except (OSError, urllib.error.URLError, http.client.HTTPException) as error:
                self._close_error(error)
                if self.attempts >= 2 and isinstance(error, urllib.error.HTTPError) and error.code == 403:
                    raise self.media_denied() from None
        logging.getLogger(__name__).info(
            '[stream-recovery] resumed video=%s offset=%s attempt=%s',
            self.video_id, self.position, self.attempts)

    def read1(self, count):
        if self.closed or self.position > self.end or count <= 0:
            return b''
        while True:
            if self.position > self.segment_end:
                self._advance()
            try:
                block = self.upstream.read1(min(count, self.segment_end-self.position+1))
            except http.client.IncompleteRead as error:
                block = error.partial
            except (OSError, http.client.HTTPException):
                block = b''
            if block:
                self.position += len(block)
                return block
            self._advance(recovery=True)

    def close(self):
        if not self.closed:
            self.closed = True
            self.upstream.close()


# Keep one interpreter ready with yt-dlp imported. Requests take ownership
# of a worker's pipes while a replacement warms independently.
_WARM_DOWNLOADER = """
import json
import sys
import yt_dlp
yt_dlp.main(json.loads(sys.stdin.buffer.readline()))
"""
_warm_downloader = None
_warm_downloader_lock = threading.Lock()


def _spawn_downloader():
    return subprocess.Popen(
        ['python', '-c', _WARM_DOWNLOADER], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
    )


def warm_shared_downloader():
    global _warm_downloader
    with _warm_downloader_lock:
        if _warm_downloader is None or _warm_downloader.poll() is not None:
            _warm_downloader = _spawn_downloader()


@atexit.register
def _close_warm_downloader():
    with _warm_downloader_lock:
        if _warm_downloader is not None:
            _warm_downloader.kill()
            _warm_downloader.communicate()


def _take_warm_downloader():
    global _warm_downloader
    with _warm_downloader_lock:
        worker = _warm_downloader
        _warm_downloader = _spawn_downloader()
        if worker is None or worker.poll() is not None:
            worker = _spawn_downloader()
        return worker


class _DownloaderAudio:
    def __init__(self, process, directory):
        self.process = process
        self.directory = directory
        self.remaining = 0
        self.closed = False

    def read1(self, count):
        if not self.remaining:
            return b''
        if not select.select([self.process.stdout], [], [], 10)[0]:
            raise StreamError('upstream_interrupted', 502)
        block = self.process.stdout.read(min(count, self.remaining))
        if not block:
            raise StreamError('upstream_interrupted', 502)
        self.remaining -= len(block)
        return block

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
        finally:
            self.process.stdout.close()
            self.process.stderr.close()
            self.directory.cleanup()


class Relay:
    def __init__(self, upstream, first, release, remember=None):
        self.upstream, self.first, self.release = upstream, first, release
        self.status = upstream.status
        self.headers = {k: upstream.headers[k] for k in (
            'Content-Type', 'Content-Length', 'Content-Range', 'Accept-Ranges')
            if upstream.headers.get(k)}
        self._lock = threading.Lock()
        self.closed = False
        self._remember = remember

    def remember(self, block):
        if self._remember:
            self._remember(block)

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
        try:
            self.upstream.close()
        finally:
            self.release()

    def chunks(self):
        try:
            if self.first:
                yield self.first
            while True:
                block = self.upstream.read1(16384)
                if not block:
                    break
                yield block
        finally:
            self.close()


class Resolver:
    """One persistent worker, session and URL cache for one download credential.

    The cold-play cost -- Node startup, the Innertube handshake and the player
    setup -- depends only on the cookie jar the URL is signed with. Keying this
    object by that jar instead of by the person lets every account on the same
    credential share one warm session and one URL cache.

    No playback state lives here: the current-track bytes and the relay slots
    belong to the per-identity ``YouTubeStream`` facade below.
    """
    def __init__(self, cookie_file, worker=None, timeout=15, popen=subprocess.Popen):
        self.cookie_file = cookie_file
        self.worker = worker or str(Path(__file__).with_name('youtube-stream') / 'worker.mjs')
        self.timeout, self.popen = timeout, popen
        self._lock = threading.RLock()
        self._process = None
        self._cookie_path = None
        self._pending = {}
        self._sequence = 0
        self._retired = False
        atexit.register(self.close)

    def retire_if_idle(self):
        with self._lock:
            if self._pending:
                return False
            self._retired = True
            self.close()
            atexit.unregister(self.close)
            return True

    def snapshot(self):
        with self._lock:
            return {'resolving': len(self._pending)}

    def close(self):
        with self._lock:
            process, self._process = self._process, None
            if process:
                try:
                    process.terminate()
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
                except OSError:
                    pass
                if process.stdin:
                    try:
                        process.stdin.close()
                    except OSError:
                        pass
            for waiter in self._pending.values():
                try:
                    waiter.put_nowait({'error': 'worker_stopped'})
                except queue.Full:
                    pass
            self._pending.clear()

    def _reader(self, process):
        try:
            for line in process.stdout:
                try:
                    reply = json.loads(line)
                except (ValueError, TypeError):
                    continue
                with self._lock:
                    if process is not self._process:
                        return
                    waiter = self._pending.get(reply.get('id'))
                    if waiter:
                        try:
                            waiter.put_nowait(reply)
                        except queue.Full:
                            pass
        finally:
            with self._lock:
                if process is self._process:
                    self.close()
            process.stdout.close()

    def resolve(self, video_id=None, refresh=False, audio_track=None):
        if video_id is not None and not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
            raise StreamError('invalid_video', 400)
        waiter = queue.Queue(maxsize=1)
        with self._lock:
            if self._retired:
                raise StreamError("busy")
            cookie_path = self.cookie_file() or ''
            if self._process and cookie_path != self._cookie_path:
                self.close()
            if len(self._pending) >= 8:
                raise StreamError('busy')
            if not self._process or self._process.poll() is not None:
                self.close()
                # The worker only needs runtime/TLS settings, not Amazon
                # credentials, Flask secrets or the application's API key.
                env = {k: os.environ[k] for k in (
                    'PATH', 'HOME', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'NODE_EXTRA_CA_CERTS',
                    'BGUTIL_POT_URL')
                    if k in os.environ}
                try:
                    allowed = [str(Path(self.worker).resolve().parent)]
                    if cookie_path:
                        allowed.append(str(Path(cookie_path).resolve()))
                    if env.get('NODE_EXTRA_CA_CERTS'):
                        allowed.append(env['NODE_EXTRA_CA_CERTS'])
                    # YouTube's player bootstrap can exceed Node's 16 KiB response
                    # header limit. Keep the resolver's allowance bounded.
                    self._process = self.popen(
                        [os.environ.get('YOUTUBE_NODE', 'node'), '--max-old-space-size=256',
                         '--max-http-header-size=65536', '--experimental-permission', *['--allow-fs-read='+path for path in allowed],
                         self.worker],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env)
                    self._cookie_path = cookie_path
                except OSError:
                    raise StreamError('worker_unavailable') from None
                threading.Thread(target=self._reader, args=(self._process,),
                                 name='youtube-resolver', daemon=True).start()
            self._sequence += 1
            request_id = self._sequence
            self._pending[request_id] = waiter
            try:
                self._process.stdin.write(json.dumps({
                    'id': request_id, 'action': 'init' if video_id is None else 'resolve',
                    'video_id': video_id, 'cookie_file': cookie_path, 'refresh': refresh, 'audio_track': audio_track})+'\n')
                self._process.stdin.flush()
            except (OSError, ValueError):
                self.close()
                raise StreamError('worker_unavailable') from None
        try:
            try:
                reply = waiter.get(timeout=self.timeout)
            except queue.Empty:
                # A hung worker must not poison every future song.
                with self._lock:
                    self.close()
                raise StreamError('resolve_timeout') from None
            if reply.get('error'):
                code = reply['error']
                raise StreamError(code, {'track_unavailable':404, 'unsupported_format':422,
                                        'invalid_video':400, 'audio_track_unavailable':404, 'invalid_audio_track':400}.get(code, 503))
            result = reply.get('result', {})
            if video_id is not None and not valid_media_url(result.get('url')):
                raise StreamError('invalid_media', 502)
            return result
        finally:
            with self._lock:
                self._pending.pop(request_id, None)


class YouTubeStream:
    """One identity's relay over a (usually shared) resolver.

    ``resolver`` is a worker shared by every identity with the same credential.
    ``resolver_for`` looks one up per call instead, so a credential change moves
    this facade to the worker for the new jar without disturbing the one another
    account is still using. With neither supplied the facade owns a private
    resolver.

    ``close()`` never stops a shared resolver: doing so would cold-start every
    other account playing through it.
    """
    UPSTREAM_CHUNK_BYTES = 512 * 1024

    def __init__(self, cookie_file, enabled=False, worker=None, timeout=15,
                 opener=None, popen=subprocess.Popen, capacity=8, current=None,
                 resolver=None, resolver_for=None, global_slots=None, fallback_resolver_for=None, shared_cookie_file=None):
        self.enabled, self.cookie_file = enabled, cookie_file
        self._worker, self._timeout, self._popen = worker, timeout, popen
        self.opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _MediaRedirect())
        self.slots = threading.BoundedSemaphore(capacity)
        self.capacity = capacity
        self.global_slots = global_slots
        self._retired = False
        self.current = current or CurrentAudio()
        self._resolver = resolver
        self._resolver_for = resolver_for
        self._fallback_resolver_for = fallback_resolver_for
        self._shared_cookie_file = shared_cookie_file
        self._owns_resolver = resolver is None and resolver_for is None
        self._active = {}
        self._media_denials = {}
        self._fallback_audio = FallbackAudio()
        self._active_sequence = 0
        self._lock = threading.RLock()
        atexit.register(self.close)
        atexit.register(self.current.close)

    def _active_resolver(self):
        with self._lock:
            if self._resolver_for is not None:
                self._resolver = self._resolver_for()
            elif self._resolver is None:
                self._resolver = Resolver(self.cookie_file, worker=self._worker,
                                          timeout=self._timeout, popen=self._popen)
            return self._resolver

    # Worker lifecycle stays reachable here for diagnostics and tests.
    @property
    def _process(self):
        resolver = self._resolver
        return resolver._process if resolver else None

    @property
    def _pending(self):
        resolver = self._resolver
        return resolver._pending if resolver else {}

    def snapshot(self):
        with self._lock:
            active = list(self._active.values())
            resolver = self._resolver
            resolving = resolver.snapshot()['resolving'] if resolver else 0
        return {'active_streams':len(active), 'stream_slots':self.capacity,
                'resolving':resolving, 'resolver_id':id(resolver) if resolver else None,
                'streams':[
                    {'video_id':v, 'age_seconds':max(0,time.monotonic()-started)}
                    for v,started in active]}

    def close(self):
        with self._lock:
            self._retired = True
            resolver = self._resolver if self._owns_resolver else None
        self._fallback_audio.clear()
        self.current.close()
        atexit.unregister(self.close)
        atexit.unregister(self.current.close)
        if resolver is not None:
            resolver.close()
            atexit.unregister(resolver.close)

    def resolve(self, video_id=None, refresh=False, audio_track=None):
        primary = self._active_resolver()
        options = {'audio_track': audio_track} if audio_track else {}
        try:
            return primary.resolve(video_id, refresh=refresh, **options)
        except StreamError as error:
            if error.code != 'authentication_required' or self._fallback_resolver_for is None:
                raise
            fallback = self._fallback_resolver_for()
            if fallback is None or fallback is primary:
                raise
            return fallback.resolve(video_id, refresh=refresh, **options)

    def metadata(self, video_id):
        """Public metadata only; signed transport URLs never leave the relay."""
        metadata = self.resolve(video_id).get('metadata') or {}
        return {key: metadata[key] for key in ('video_id', 'title', 'artist', 'thumbnail', 'duration_ms', 'is_live') if key in metadata}

    def _open_shared_audio(self, cookie_path, video_id, method, byte_range, if_range, release):
        """Stream shared-session audio as the downloader produces it."""
        if not isinstance(video_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
            raise StreamError('invalid_video', 400)
        directory = tempfile.TemporaryDirectory(prefix='musicbox-shared-')
        upstream = None
        try:
            jar = Path(directory.name) / 'cookies.txt'
            jar.write_bytes(Path(cookie_path).read_bytes())
            arguments = [ '--ignore-config', '--js-runtimes', 'node',
                '--cookies', str(jar), '--no-playlist', '-f', '140', '--max-filesize', '64M',
                '--socket-timeout', '6', '--retries', '1', '--quiet', '--no-warnings',
                '--no-simulate', '--fixup', 'never', '--print-to-file',
                'before_dl:%(filesize)s', '/dev/stderr', '-o', '-',
                '--', 'https://music.youtube.com/watch?v=' + video_id,
            ]
            process = _take_warm_downloader()
            upstream = _DownloaderAudio(process, directory)
            with process.stdin:
                payload = json.dumps(arguments).encode() + b'\n'
                process.stdin.write(payload)
            if not select.select([process.stderr], [], [], 20)[0]:
                raise StreamError('shared_audio_unavailable', 503)
            size = process.stderr.readline(128).strip()
            if not size.isdigit():
                raise StreamError('shared_audio_unavailable', 503)
            length = int(size)
            if not 0 < length <= CurrentAudio.MAX_BYTES:
                raise StreamError('invalid_audio_length', 502)
            # A newly resolved stream has no strong validator for If-Range.
            selected_range = byte_range if not if_range else None
            try:
                start, end = byte_bounds(selected_range, length)
            except ValueError:
                raise StreamError('invalid_range', 416, {'Content-Range': f'bytes */{length}'}) from None
            upstream.status = 206 if selected_range else 200
            upstream.headers = {'Content-Type': 'audio/mp4', 'Content-Length': str(end-start+1),
                                'Accept-Ranges': 'bytes'}
            if selected_range:
                upstream.headers['Content-Range'] = f'bytes {start}-{end}/{length}'
            if method == 'HEAD':
                first = b''
            else:
                upstream.remaining = end + 1
                skip = start
                while skip:
                    skip -= len(upstream.read1(min(skip, 65536)))
                first = upstream.read1(16384)
            relay = Relay(upstream, first, release)
            relay.headers.update({'Cache-Control': 'no-store', 'X-Audio-Delivery': 'youtube-stream',
                                  'X-Audio-Source': 'youtube'})
            return relay
        except BaseException as error:
            if upstream is not None:
                upstream.close()
            else:
                directory.cleanup()
            if isinstance(error, OSError):
                raise StreamError('shared_audio_unavailable', 503) from None
            raise

    @staticmethod
    def _audio_key(shared, video_id):
        if not shared:
            return None
        try:
            stat = os.stat(shared)
        except OSError:
            return None
        return (shared, stat.st_ino, stat.st_mtime_ns, stat.st_size, video_id)

    def _cached_relay(self, fill, method, byte_range, if_range, release):
        reader = Reader(fill, None if if_range else byte_range, method == 'HEAD', StreamError)
        first = reader.read1(16384)
        relay = Relay(reader, first, release)
        relay.headers.update({'Cache-Control': 'no-store', 'X-Audio-Delivery': 'youtube-stream',
                              'X-Audio-Source': 'fallback-cache' if fill.done else 'fallback-stream'})
        return relay

    def _fill_audio(self, key, shared, video_id, prefix=b'', length=0):
        def download():
            if self._audio_key(shared, video_id) != key:
                raise StreamError('credential_changed')
            return self._open_shared_audio(shared, video_id, 'GET', None, None, lambda: None)
        try:
            return self._fallback_audio.get(key, download, prefix, length)
        except OSError:
            return None

    def open(self, video_id, method='GET', byte_range=None, if_range=None, audio_track=None):
        if audio_track and not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', audio_track):
            raise StreamError('invalid_audio_track', 400)
        cache_video = video_id + ':' + audio_track if audio_track else video_id
        if byte_range and not re.fullmatch(r'bytes=(?:\d+-\d*|-\d+)', byte_range):
            raise StreamError('invalid_range', 416)
        if self._retired or not self.slots.acquire(blocking=False):
            raise StreamError('busy')
        if self.global_slots is not None and not self.global_slots.acquire(blocking=False):
            self.slots.release()
            raise StreamError('busy')
        with self._lock:
            self._active_sequence += 1
            active_id = self._active_sequence
            self._active[active_id] = (video_id, time.monotonic())
        def release():
            with self._lock:
                self._active.pop(active_id, None)
            self.slots.release()
            if self.global_slots is not None:
                self.global_slots.release()
        try:
            shared = self._shared_cookie_file() if self._shared_cookie_file else None
            account_cookie = self.cookie_file() if shared else None
            shared_resolver = self._shared_resolver(shared)
            if shared_resolver is not None:
                key = self._audio_key(shared, video_id) if not audio_track else None
                try:
                    fill = self._fallback_audio.get(key) if key else None
                    if fill:
                        try:
                            return self._cached_relay(fill, method, byte_range, if_range, release)
                        except StreamError as error:
                            if error.status not in (502, 503):
                                raise
                    return self._open_direct(video_id, cache_video, method, byte_range, if_range,
                                             audio_track, release, shared_resolver.resolve,
                                             probe_tail=not audio_track, allow_prefix=bool(key))
                except StreamError as error:
                    if error.status not in (502, 503):
                        raise
                    if not audio_track:
                        try:
                            if key:
                                fill = self._fill_audio(key, shared, video_id,
                                    getattr(error, 'prefix', b''), getattr(error, 'length', 0))
                                if fill:
                                    return self._cached_relay(fill, method, byte_range, if_range, release)
                            return self._open_shared_audio(shared, video_id, method, byte_range, if_range, release)
                        except StreamError as fallback_error:
                            if fallback_error.status not in (502, 503):
                                raise
                    if not account_cookie or account_cookie == shared:
                        raise
            return self._open_direct(video_id, cache_video, method, byte_range, if_range,
                                     audio_track, release, self.resolve)
        except BaseException:
            release()
            raise

    def _shared_resolver(self, shared):
        if shared and self._fallback_resolver_for is not None:
            return self._fallback_resolver_for()
        if shared and self.cookie_file() == shared:
            return self._active_resolver()
        return None

    def prepare_next(self, video_id):
        """Validate the next shared stream and start its fallback if needed."""
        shared = self._shared_cookie_file() if self._shared_cookie_file else None
        if not shared:
            return self.prepare_playback(video_id)
        relay = self.open(video_id)
        relay.close()
        return True

    def prepare_playback(self, video_id=None):
        """Warm the same credential and URL cache used by the audio endpoint."""
        shared = self._shared_cookie_file() if self._shared_cookie_file else None
        resolver = self._shared_resolver(shared)
        if resolver is not None:
            try:
                return resolver.resolve(video_id)
            except StreamError as error:
                if error.code != 'authentication_required':
                    raise
        return self.resolve(video_id)

    def _open_direct(self, video_id, cache_video, method, byte_range, if_range,
                     audio_track, release, resolve, *, probe_tail=False, allow_prefix=False):
        upstream = None
        try:
            try:
                cached = self.current.open(cache_video, byte_range, if_range, method=='HEAD')
            except ValueError:
                with self.current.lock:
                    length = self.current.length if self.current.video == cache_video else 0
                headers = {'Content-Range':f'bytes */{length}'} if length else {}
                raise StreamError('invalid_range', 416, headers) from None
            if cached:
                try:
                    first = cached.read1(16384) if method != 'HEAD' else b''
                except OSError:
                    cached.close()
                else:
                    relay = Relay(cached, first, release)
                    relay.headers.update({'ETag':cached.headers['ETag'], 'Cache-Control':'no-store',
                        'X-Audio-Delivery':'youtube-stream', 'X-Audio-Source':'current-track'})
                    return relay

            denial_key = (cache_video, probe_tail)

            def media_denied():
                with self._lock:
                    self._media_denials[denial_key] = time.monotonic() + 15
                return StreamError('upstream_media_denied', 503, {'Retry-After': '15'})

            with self._lock:
                now = time.monotonic()
                self._media_denials = {key: until for key, until in self._media_denials.items() if until > now}
                until = self._media_denials.get(denial_key)
                if until is not None:
                    raise StreamError('upstream_media_denied', 503, {'Retry-After': str(max(1, int(until-now+0.999)))})
            ticket = self.current.ticket(cache_video)
            for attempt in range(2):
                media = resolve(video_id, refresh=bool(attempt), **({'audio_track': audio_track} if audio_track else {}))
                etag = '"'+hashlib.sha256(
                    f'{video_id}:{media.get("itag")}:{media.get("audio_track", "")}:{media.get("length")}:{media.get("modified")}'.encode()
                ).hexdigest()+'"'
                headers = {'Accept-Encoding': 'identity'}
                # If-Range must compare the same stable representation, not a
                # signed URL that changes each time YouTube refreshes it.
                selected_range = byte_range if not if_range or if_range == etag else None
                total_length = int(media['length'])
                if total_length <= 0:
                    raise StreamError('invalid_audio_length', 502)
                try:
                    stream_start, stream_end = byte_bounds(selected_range, total_length)
                except ValueError:
                    raise StreamError('invalid_range', 416, {'Content-Range':f'bytes */{total_length}'}) from None
                segment_end = (stream_end if method == 'HEAD' else
                               min(stream_end, stream_start+self.UPSTREAM_CHUNK_BYTES-1))
                # Whole-file Googlevideo responses can be paced below the audio
                # bitrate. Bounded ranges deliver the same bytes promptly.
                if method != 'HEAD' or selected_range:
                    headers['Range'] = f'bytes={stream_start}-{segment_end}'
                expected_range = f'bytes {stream_start}-{segment_end}/{total_length}'
                try:
                    upstream = self.opener.open(urllib.request.Request(
                        media['url'], headers=headers, method=method), timeout=10)
                    if upstream.status not in (200, 206):
                        raise StreamError('upstream_error', 502)
                    full_representation = stream_start == 0 and segment_end == total_length-1
                    if upstream.status != 206 and (selected_range or not full_representation):
                        raise StreamError('range_ignored', 502)
                    if upstream.status == 206 and upstream.headers.get('Content-Range') != expected_range:
                        raise StreamError('range_mismatch', 502)
                    if not upstream.headers.get('Content-Type', '').startswith('audio/mp4'):
                        raise StreamError('invalid_audio', 502)
                    advertised_length = upstream.headers.get('Content-Length')
                    if advertised_length is not None and int(advertised_length) != segment_end-stream_start+1:
                        raise StreamError('invalid_audio_length', 502)
                    expected_length = stream_end-stream_start+1
                    if probe_tail and method != 'HEAD' and segment_end < stream_end:
                        tail_start = max(segment_end + 1, stream_end - self.UPSTREAM_CHUNK_BYTES + 1)
                        with self.opener.open(urllib.request.Request(
                                media['url'], headers={'Accept-Encoding': 'identity',
                                    'Range': f'bytes={tail_start}-{stream_end}'}), timeout=3) as tail:
                            if (tail.status != 206
                                    or tail.headers.get('Content-Range') != f'bytes {tail_start}-{stream_end}/{total_length}'
                                    or not tail.read(1)):
                                raise StreamError('invalid_recovery_range', 502)
                    if method != 'HEAD':
                        transport_media = [media]
                        original_etag = etag
                        def reopen(offset, last, refresh, original_etag=original_etag):
                            if refresh:
                                refreshed = resolve(video_id, refresh=True, **({'audio_track': audio_track} if audio_track else {}))
                                refreshed_etag = '"'+hashlib.sha256(
                                    f'{video_id}:{refreshed.get("itag")}:{refreshed.get("audio_track", "")}:{refreshed.get("length")}:{refreshed.get("modified")}'.encode()
                                ).hexdigest()+'"'
                                if refreshed_etag != original_etag:
                                    raise StreamError('audio_representation_changed', 502)
                                transport_media[0] = refreshed
                            segment_last = min(last, offset+self.UPSTREAM_CHUNK_BYTES-1)
                            response = self.opener.open(urllib.request.Request(
                                transport_media[0]['url'], headers={'Accept-Encoding': 'identity',
                                    'Range': f'bytes={offset}-{segment_last}'}, method='GET'), timeout=10)
                            try:
                                if (response.status != 206
                                        or response.headers.get('Content-Range') != f'bytes {offset}-{segment_last}/{total_length}'
                                        or not response.headers.get('Content-Type', '').startswith('audio/mp4')
                                        or int(response.headers.get('Content-Length', '-1')) != segment_last-offset+1):
                                    raise StreamError('invalid_recovery_range', 502)
                            except Exception:
                                response.close()
                                raise
                            return response, segment_last
                        upstream = _RecoveringAudio(upstream, stream_start, stream_end,
                            segment_end, reopen, video_id, bool(selected_range), media_denied)
                    first = upstream.read1(16384) if method != 'HEAD' else b''
                    if method != 'HEAD' and not first:
                        raise StreamError('empty_audio', 502)
                    offset = [stream_start]
                    def remember(block):
                        self.current.write(ticket, etag, int(media['length']), offset[0], block)
                        offset[0] += len(block)
                    relay = Relay(upstream, first, release, remember)
                    relay.headers.update({'ETag': etag, 'Content-Length': str(expected_length), 'Cache-Control': 'no-store',
                        'Accept-Ranges': 'bytes', 'X-Audio-Delivery': 'youtube-stream',
                        'X-Audio-Source':'youtube'})
                    return relay
                except urllib.error.HTTPError as error:
                    status = error.code
                    error.close()
                    # Some media URLs serve only the beginning. Preserve a
                    # complete first segment while the verified download runs.
                    if (status == 403 and allow_prefix and probe_tail and upstream
                            and stream_start == 0 and segment_end < stream_end
                            and total_length <= CurrentAudio.MAX_BYTES):
                        prefix = upstream.read(segment_end + 1)
                        if len(prefix) == segment_end + 1:
                            denied = media_denied()
                            denied.prefix, denied.length = prefix, total_length
                            raise denied from None
                    if status in (403, 410, 500, 502, 503, 504) and attempt == 0:
                        if upstream:
                            upstream.close()
                            upstream = None
                        continue
                    if status == 403:
                        raise media_denied() from None
                    raise StreamError('upstream_rate_limited' if status == 429 else 'upstream_error',
                                      416 if status == 416 else 503 if status == 429 else 502) from None
                except (OSError, http.client.HTTPException):
                    # A connection reset before receiving HTTP headers has no
                    # response body for _RecoveringAudio to resume. Retry the
                    # initial range once, before exposing anything to the Echo.
                    if upstream is not None:
                        upstream.close()
                        upstream = None
                    if attempt:
                        raise
            raise StreamError()
        except Exception as error:
            if upstream:
                upstream.close()
            if isinstance(error, StreamError):
                raise
            raise StreamError('upstream_unavailable') from None
