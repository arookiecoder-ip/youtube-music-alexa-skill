"""Short-lived, anonymous audio spools. Each relay owns its own cache."""
from collections import OrderedDict
import os
import tempfile
import threading
import time
import weakref

from current_audio import CurrentAudio, byte_bounds

# Limit subprocesses even if readers disconnect while a fill is running.
_fills = threading.BoundedSemaphore(4)
_budget_lock = threading.Lock()
_available = 96 * 1024 * 1024


def _release(file, reserved):
    global _available
    try:
        file.close()
    finally:
        with _budget_lock:
            _available += reserved[0]


class Fill:
    def __init__(self, prefix, length):
        global _available
        self.changed = threading.Condition()
        self.file = tempfile.TemporaryFile(buffering=0)
        self.reserved = [length or CurrentAudio.MAX_BYTES]
        with _budget_lock:
            if self.reserved[0] > _available:
                self.file.close()
                raise OSError('Spool budget exhausted')
            _available -= self.reserved[0]
        # Readers may outlive eviction or account teardown.
        weakref.finalize(self, _release, self.file, self.reserved)
        self.prefix = prefix
        self.length = length
        self.written = 0
        self.failed = self.done = False
        self.expires = time.monotonic() + 600

    def run(self, download):
        global _available
        relay = None
        try:
            relay = download()
            size = int(relay.headers['Content-Length'])
            with self.changed:
                if self.length and size != self.length:
                    raise OSError('Audio length changed')
                if not 0 < size <= self.reserved[0]:
                    raise OSError('Invalid audio length')
                with _budget_lock:
                    _available += self.reserved[0] - size
                    self.reserved[0] = size
                self.length = size
                self.changed.notify_all()
            for block in relay.chunks():
                start = self.written
                end = start + len(block)
                if end > size:
                    raise OSError('Overlong audio')
                if start < len(self.prefix):
                    expected = self.prefix[start:end]
                    if not block.startswith(expected):
                        raise OSError('Audio representation changed')
                if self.file.write(block) != len(block):
                    raise OSError('Short write')
                with self.changed:
                    self.written = end
                    self.changed.notify_all()
        except Exception:
            # No signed URLs, cookie paths or downloader output in logs.
            with self.changed:
                self.failed = True
        finally:
            try:
                if relay:
                    relay.close()
            finally:
                with self.changed:
                    self.failed |= not self.length or self.written != self.length
                    self.done = True
                    self.changed.notify_all()
                _fills.release()


class Reader:
    def __init__(self, fill, byte_range, head, error):
        self.fill, self.error = fill, error
        with fill.changed:
            fill.changed.wait_for(lambda: fill.length or fill.failed, timeout=22)
            if fill.failed or not fill.length:
                raise error('shared_audio_unavailable', 503)
            size = fill.length
        try:
            self.offset, self.end = byte_bounds(byte_range, size)
        except ValueError:
            raise error('invalid_range', 416, {'Content-Range': f'bytes */{size}'}) from None
        self.status = 206 if byte_range else 200
        self.headers = {'Content-Type': 'audio/mp4', 'Accept-Ranges': 'bytes',
                        'Content-Length': str(self.end-self.offset+1)}
        if byte_range:
            self.headers['Content-Range'] = f'bytes {self.offset}-{self.end}/{size}'
        if head:
            self.offset = self.end + 1

    def read1(self, count):
        if self.offset > self.end:
            return b''
        fill = self.fill
        count = min(count, self.end-self.offset+1)
        with fill.changed:
            if self.offset < len(fill.prefix):
                data = fill.prefix[self.offset:self.offset+count]
            else:
                ready = fill.changed.wait_for(
                    lambda: fill.written > self.offset or fill.done, timeout=32)
                if not ready or fill.failed or fill.written <= self.offset:
                    raise self.error('upstream_interrupted', 502)
                data = os.pread(fill.file.fileno(), min(count, fill.written-self.offset), self.offset)
                if not data:
                    raise self.error('upstream_interrupted', 502)
        self.offset += len(data)
        return data

    def close(self):
        self.fill = None


class FallbackAudio:
    def __init__(self):
        self.lock = threading.Lock()
        self.entries = OrderedDict()

    def clear(self):
        with self.lock:
            self.entries.clear()

    def get(self, key, download=None, prefix=b'', length=0):
        with self.lock:
            now = time.monotonic()
            for old, fill in list(self.entries.items()):
                if fill.done and (fill.failed or fill.expires <= now):
                    del self.entries[old]
            if key in self.entries:
                self.entries.move_to_end(key)
                return self.entries[key]
            if not download:
                return None
            if len(self.entries) >= 3:
                old = next((k for k, f in self.entries.items() if f.done), None)
                if old is None:
                    return None
                del self.entries[old]
            if not _fills.acquire(blocking=False):
                return None
            try:
                fill = Fill(prefix, length)
                threading.Thread(target=fill.run, args=(download,), daemon=True,
                                 name='audio-fallback').start()
            except BaseException:
                _fills.release()
                raise
            self.entries[key] = fill
            return fill
