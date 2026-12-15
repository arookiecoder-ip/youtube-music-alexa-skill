"""Exercise real AAC packaging and the authenticated Echo delivery path."""
import asyncio
import shutil
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from echo_hls import EchoHLS, Playlist, MAX_INPUT
from test_audio_endpoint import server

VID = 'AAAAAAAAAAA'


def audio(data, length=None):
    return Mock(status=200, headers={'Content-Length': str(len(data) if length is None else length)},
                chunks=lambda: iter([data]))


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='requires ffmpeg')
def test_real_aac_remux_and_decode(tmp_path):
    src = tmp_path / 'sample.mp4'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=frequency=440:duration=9',
                    '-c:a','aac','-b:a','128k',str(src)], check=True)
    cache = EchoHLS()
    relay = audio(src.read_bytes())
    cache.prepare(('a',VID), lambda: relay, lambda: False)
    relay.close.assert_called_once()
    item = cache.get(('a',VID))
    assert len(item.segments) == 3
    assert item.manifest('/proxy/?cap=test').count('/proxy/?cap=test&segment=') == 3
    assert cache.get(('b',VID)) is None
    for name, contents in item.segments.items():
        (tmp_path / name).write_bytes(contents)
    path = tmp_path / 'play.m3u8'
    path.write_text('\n'.join(item.lines) + '\n')
    samples = subprocess.check_output(['ffmpeg','-v','error','-i',str(path),'-ar','8000',
                                       '-ac','1','-f','s16le','-'])
    assert 8.95 < len(samples)/16000 < 9.1
    item.expires = 0
    assert cache.get(('a',VID)) is None


@pytest.mark.parametrize('length', [0, 2, 100, MAX_INPUT+1])
def test_incomplete_or_oversized_audio_never_published(length):
    cache = EchoHLS()
    relay = audio(b'abc',length)
    cache.prepare(('a',VID), lambda: relay, lambda: False)
    relay.close.assert_called_once()
    assert cache.get(('a',VID)) is None


def test_cancelled_or_full_cache_skips_upstream():
    cache = EchoHLS(capacity=1)
    opener = Mock()
    cache.prepare(('a',VID), opener, lambda: True)
    cache.entries[('a',VID)] = Playlist((),{},time.monotonic()+90)
    cache.get(('a',VID),pin=True)
    cache.prepare(('b',VID), opener, lambda: False)
    opener.assert_not_called()


def test_only_warm_echo_uses_hls_and_segments_confirm_audio():
    cache = EchoHLS()
    identity = SimpleNamespace(stream_token=Mock(return_value='signed'), stream_control_revision=lambda *_: None)
    layer = SimpleNamespace(alexa_identity=identity)
    output = {'playback_output':'alexa','output_token':'owner1'}
    url = '/proxy/?video_id=' + VID + '&cap=signed'
    with (patch.object(server,'_echo_hls',cache), patch.object(server,'_multiuser_layer',layer),
          patch.object(server,'_identity_account_id',return_value=1),
          patch.object(server,'_ensure_audio_ready_for_play'), patch.object(server,'_bg_thread'),
          patch.object(server._playback_output,'snapshot',return_value=output),
          patch.object(server._playback_output,'wait_released'),
          patch.object(server,'_confirm_stream_delivery') as confirm,
          patch.dict(server._now_playing,{'video_id':VID,'duration_ms':9000})):
        with server.app.test_request_context('/get_stream/'):
            assert asyncio.run(server.Supporting.get_stream(VID))['audio_url'].endswith(url)
            cache.entries[server._audio_job_key(VID)] = Playlist(
                ('#EXTM3U','#EXTINF:4,','0.ts','#EXT-X-ENDLIST'),{'0.ts':b'sample'},time.monotonic()+90)
            url += '&hls=audio.m3u8'
            assert asyncio.run(server.Supporting.get_stream(VID))['audio_url'].endswith(url)
        env = {'musicbox.echo_capability':True}
        with server.app.test_request_context(url,environ_overrides=env):
            manifest = server.proxy_stream()
            assert manifest.mimetype == 'application/vnd.apple.mpegurl'
            segment = manifest.get_data(as_text=True).splitlines()[2]
            assert segment == url + '&segment=0.ts'
        with server.app.test_request_context(segment):
            assert server.proxy_stream()[1] == 403
        with server.app.test_request_context(segment+'x',environ_overrides=env):
            assert server.proxy_stream()[1] == 410
        with server.app.test_request_context(segment,method='HEAD',environ_overrides=env):
            assert not server.proxy_stream().get_data()
        confirm.assert_not_called()
        with server.app.test_request_context(segment,environ_overrides=env):
            response = server.proxy_stream()
            assert response.get_data() == b'sample'
            confirm.assert_called_once_with(VID)
        with server.app.test_request_context(segment,environ_overrides=env):
            assert server.proxy_stream().get_data() == b'sample'
            confirm.assert_called_once_with(VID)
        output['playback_output'] = 'phone'
        with server.app.test_request_context(segment,environ_overrides=env):
            assert server.proxy_stream()[1] == 409


def test_queue_prepares_only_immediate_echo_successor_and_skips_stale_jobs():
    queue = [{'video_id': c * 11} for c in 'ABCD']
    output = {'playback_output':'alexa'}
    with (patch.object(server, '_YOUTUBE_STREAMING_ENABLED', True),
          patch.object(server, '_multiuser_layer', Mock()),
          patch.object(server._echo_hls, 'enabled', True),
          patch.object(server, '_ensure_audio_ready_for_play'),
          patch.object(server, '_ytdlp_rate_limited', return_value=False),
          patch.object(server._playback_output, 'snapshot', return_value=output),
          patch.object(server._hls_jobs, 'submit') as submit,
          patch.object(server, '_youtube_stream_for') as stream):
        server._prewarm_queue_audio(queue, 1)
        submit.assert_called_once()
        key, job = submit.call_args.args
        assert key == (server._current_identity(), 'C'*11)
        with patch.object(server, '_generation_superseded', return_value=True):
            job()
        stream.assert_not_called()
        submit.reset_mock()
        server._prewarm_queue_audio(queue, 3)
        output['playback_output'] = 'phone'
        server._prewarm_queue_audio(queue, 0)
        submit.assert_not_called()
