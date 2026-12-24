import io
import threading
import tempfile
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError

from tests.test_youtube_stream import VID, MEDIA, Upstream
from youtube_stream import YouTubeStream, Relay, StreamError


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.jar = tempfile.NamedTemporaryFile()
        self.addCleanup(self.jar.close)
        self.resolver = Mock()
        self.resolver.snapshot.return_value = {"resolving": 0}
        self.resolver.resolve.return_value = MEDIA
        self.opener = Mock()
        self.stream = YouTubeStream(lambda: self.jar.name, resolver=self.resolver,
            shared_cookie_file=lambda: self.jar.name, opener=self.opener)
        self.addCleanup(self.stream.close)
        self.stream.UPSTREAM_CHUNK_BYTES = 4
        self.data = b'123456789012'
        self.ready = threading.Event()
        self.addCleanup(self.ready.set)
        self.stream._open_shared_audio = Mock(side_effect=self.download)
        self.deny_tail()

    def deny_tail(self):
        self.opener.open.side_effect = [
            Upstream(b'1234', 206, {'Content-Range': 'bytes 0-3/12'}),
            HTTPError(MEDIA['url'], 403, 'denied', {}, io.BytesIO())]

    def download(self, *args):
        if not self.ready.wait(3):
            raise TimeoutError()
        return Relay(Upstream(self.data), b'', lambda: None)

    def test_immediate_prefix_concurrent_seek_and_replay(self):
        first = self.stream.open(VID)
        self.assertEqual(first.first, b'1234')
        second = self.stream.open(VID, byte_range='bytes=1-2')
        self.assertEqual(b''.join(second.chunks()), b'23')
        self.ready.set()
        self.assertEqual(b''.join(first.chunks()), self.data)
        self.assertEqual(b''.join(self.stream.open(VID).chunks()), self.data)
        tail = self.stream.open(VID, byte_range='bytes=-3')
        self.assertEqual(tail.headers['Content-Range'], 'bytes 9-11/12')
        self.assertEqual(b''.join(tail.chunks()), b'012')
        self.assertEqual(self.stream._open_shared_audio.call_count, 1)
        self.assertEqual(self.opener.open.call_count, 2)

    def test_prepare_survives_reader_close_and_respects_rotation(self):
        self.stream.prepare_next(VID)
        self.ready.set()
        self.assertEqual(b''.join(self.stream.open(VID).chunks()), self.data)
        head = self.stream.open(VID, method='HEAD')
        self.assertEqual(head.headers['Content-Length'], '12')
        self.assertEqual(b''.join(head.chunks()), b'')
        with self.assertRaises(StreamError) as error:
            self.stream.open(VID, byte_range='bytes=12-')
        self.assertEqual(error.exception.status, 416)
        self.jar.write(b'new session')
        self.jar.flush()
        self.assertEqual(b''.join(self.stream.open(VID).chunks()), self.data)
        self.assertEqual(self.stream._open_shared_audio.call_count, 2)

    def test_never_splice_different_audio(self):
        self.data = b'xxxx56789012'
        first = self.stream.open(VID)
        self.ready.set()
        with self.assertRaises(StreamError):
            b''.join(first.chunks())
        self.assertEqual(self.stream.snapshot()['active_streams'], 0)

    def test_expired_fill_is_evicted_without_closing_readers(self):
        self.ready.set()
        first = self.stream.open(VID)
        fill = first.upstream.fill
        with fill.changed:
            self.assertTrue(fill.changed.wait_for(lambda: fill.done, 2))
            fill.expires = 0
        retry = self.stream.open(VID, byte_range='bytes=3-', if_range='"old"')
        self.assertEqual(retry.status, 200)
        self.assertEqual(b''.join(retry.chunks()), self.data)
        self.assertEqual(b''.join(first.chunks()), self.data)
        self.assertEqual(self.stream._open_shared_audio.call_count, 2)

    def test_explicit_track_bypasses_default_audio_cache(self):
        self.ready.set()
        self.assertEqual(b''.join(self.stream.open(VID).chunks()), self.data)
        self.opener.open.side_effect = [Upstream(b'zzzz', 206, {'Content-Range': 'bytes 0-3/12'})]
        other = self.stream.open(VID, byte_range='bytes=0-3', audio_track='fr.1')
        self.assertEqual(b''.join(other.chunks()), b'zzzz')

    def test_truncated_download_is_discarded(self):
        self.data = b'1234'
        first = self.stream.open(VID)
        self.ready.set()
        with self.assertRaises(StreamError):
            b''.join(first.chunks())
        self.data = b'123456789012'
        self.assertEqual(b''.join(self.stream.open(VID).chunks()), self.data)
        self.assertEqual(self.stream._open_shared_audio.call_count, 2)
