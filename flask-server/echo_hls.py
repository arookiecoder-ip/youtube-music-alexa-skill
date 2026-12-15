"""Bounded, account-scoped VOD cache. Only complete AAC remuxes are advertised."""
from contextlib import closing
from dataclasses import dataclass, field
import logging
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time

MAX_INPUT = 12 * 1024 * 1024
MAX_OUTPUT = 16 * 1024 * 1024


@dataclass
class Playlist:
    lines: tuple
    segments: dict
    expires: float
    protected_until: float = 0
    deliveries: set = field(default_factory=set)

    def manifest(self, url):
        return '\n'.join(url + '&segment=' + line if line in self.segments else line
                         for line in self.lines) + '\n'


def remux(open_audio, cancelled):
    deadline = time.monotonic() + 45
    with tempfile.TemporaryDirectory(prefix='echo-hls-') as directory:
        root = Path(directory)
        with closing(open_audio()) as relay:
            length = int(relay.headers.get('Content-Length', 0))
            if not 0 < length <= MAX_INPUT or relay.status != 200:
                return
            with (root / 'audio.mp4').open('wb') as output:
                for block in relay.chunks():
                    if cancelled() or time.monotonic() > deadline or output.tell() + len(block) > length:
                        return
                    output.write(block)
                if output.tell() != length:
                    return
        # YouTube itag 140 already contains AAC. Copy samples without re-encoding.
        subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-xerror',
                        '-protocol_whitelist', 'file', '-f', 'mov', '-i', 'audio.mp4',
                        '-map', '0:a:0', '-c:a', 'copy', '-f', 'hls', '-hls_time', '4',
                        '-hls_playlist_type', 'vod', '-hls_segment_filename', '%d.ts',
                        'audio.m3u8'], cwd=root, timeout=12, check=True, stderr=subprocess.DEVNULL)
        lines = tuple((root / 'audio.m3u8').read_text().splitlines())
        names = [line for line in lines if not line.startswith('#')]
        if (not names or len(names) > 240 or lines[-1] != '#EXT-X-ENDLIST'
                or names != [f'{i}.ts' for i in range(len(names))]
                or sum((root / name).stat().st_size for name in names) > MAX_OUTPUT):
            return
        return Playlist(lines, {name: (root / name).read_bytes() for name in names},
                        time.monotonic() + 1200)


class EchoHLS:
    def __init__(self, capacity=6):
        self.enabled = bool(shutil.which('ffmpeg'))
        self.lock = threading.Lock()
        self.entries = {}
        self.capacity = capacity

    def _expire(self):
        now = time.monotonic()
        for key, entry in list(self.entries.items()):
            if entry.expires <= now:
                del self.entries[key]

    def _available(self, key):
        if key in self.entries:
            return False
        if len(self.entries) < self.capacity:
            return True
        return any(entry.protected_until <= time.monotonic() for entry in self.entries.values())

    def prepare(self, key, open_audio, cancelled):
        with self.lock:
            self._expire()
            if not self._available(key):
                return
        try:
            if cancelled():
                return
            playlist = remux(open_audio, cancelled)
            if playlist and not cancelled():
                with self.lock:
                    if not self._available(key):
                        return
                    if len(self.entries) >= self.capacity:
                        oldest = min(self.entries, key=lambda k: self.entries[k].protected_until)
                        del self.entries[oldest]
                    self.entries[key] = playlist
        except Exception as exc:
            logging.getLogger(__name__).info('Echo warmup skipped (%s)', type(exc).__name__)

    def get(self, key, pin=False):
        with self.lock:
            self._expire()
            item = self.entries.get(key)
            if item and pin:
                item.expires = time.monotonic() + 1200
                # Protect against eviction during buffering and active playback.
                item.protected_until = time.monotonic() + 180
            return item

    def first_delivery(self, playlist, capability):
        # Segment fetches can continue after a pause or a new playback intent.
        # Only the first delivered bytes for a manifest can confirm playback.
        with self.lock:
            if capability in playlist.deliveries:
                return False
            if len(playlist.deliveries) >= 64:
                return False
            playlist.deliveries.add(capability)
            return True


class SegmentRelay:
    """Use the normal output-lease and first-byte checks for segment delivery."""
    status = 200

    def __init__(self, payload, first_delivery):
        self.first_delivery = first_delivery
        self.payload = payload
        self.headers = {'Content-Type': 'video/mp2t', 'Content-Length': str(len(payload)),
                        'Cache-Control': 'private, no-store'}

    def chunks(self):
        yield self.payload

    def close(self):
        pass

    def remember(self, block):
        pass
