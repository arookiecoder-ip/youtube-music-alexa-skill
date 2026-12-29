"""Both player routes retain auth/ownership while bypassing file downloads."""
import os
import tempfile
import unittest
from unittest import mock
import test_audio_endpoint as baseline
from test_youtube_stream import Upstream
from youtube_stream import Relay, StreamError

server = baseline.server
VID = 'dQw4w9WgXcQ'


class StreamRoutes(unittest.TestCase):
    def setUp(self):
        self.client=server.app.test_client()
        self.headers={'X-Api-Key':server.API_KEY}
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.release=mock.Mock()
        self.upstream=Upstream()
        self.relay=Relay(self.upstream,b'audio',self.release)
        for name,value in [('enabled',True),('open',mock.Mock(return_value=self.relay))]:
            patch=mock.patch.object(server._youtube_stream_for(),name,value);patch.start();self.addCleanup(patch.stop)
        self.addCleanup(self.relay.close)

    def test_watchdog_waits_for_echo_open_even_after_url_preparation(self):
        def opened(*args, **kwargs):
            self.assertTrue(server._download_in_progress(VID))
            server._now_playing['alexa_intent_at'] = 11
            self.assertFalse(server._download_in_progress(VID))
            return self.relay
        server._youtube_stream_for().open.side_effect = opened
        with server.app.test_request_context('/proxy/?video_id='+VID), \
                mock.patch.dict(server._now_playing, video_id=VID, alexa_intent_at=10), \
                mock.patch.object(server._audio_jobs, 'contains', return_value=False):
            response = server._serve_youtube_stream(VID, confirm=True)
            response.close()
            self.assertFalse(server._now_playing['_echo_opening'])

    def test_failed_get_and_head_probe_are_not_buffered_successors(self):
        with mock.patch.dict(server._now_playing, video_id='AAAAAAAAAAA', playing=True,
                             playback_confirmed=True), mock.patch.object(server._playback_revision_state, 'prefetched_next', None), \
                mock.patch.object(server, '_bg_thread'):
            response = self.client.head('/proxy/?video_id='+VID, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(server._playback_revision_state.prefetched_next)
            server._youtube_stream_for().open.side_effect = StreamError('resolve_timeout')
            response = self.client.get('/proxy/?video_id='+VID, headers=self.headers)
            self.assertEqual(response.status_code, 503)
            self.assertFalse((server._playback_revision_state.prefetched_next or {}).get('delivered'))
            self.assertFalse(server._now_playing['_echo_opening'])

    def test_next_get_between_finished_and_started_preserves_predecessor(self):
        with mock.patch.dict(server._now_playing, video_id='AAAAAAAAAAA', playing=False,
                             _alexa_finished_token='old', alexa_token='old'), \
                mock.patch.object(server._playback_revision_state, 'prefetched_next', None), mock.patch.object(server, '_bg_thread'):
            response = self.client.get('/proxy/?video_id='+VID, headers=self.headers)
            self.assertTrue(response.data.startswith(b'audio'))
            response.close()
            self.assertEqual(server._now_playing['video_id'], 'AAAAAAAAAAA')
            self.assertEqual(server._playback_revision_state.prefetched_next['video_id'], VID)

    def test_next_prefetch_is_evidence_only_after_audio_bytes_are_delivered(self):
        evidence = {'video_id':VID, 'delivered':False}
        with server.app.test_request_context('/proxy/?video_id='+VID), \
                mock.patch.dict(server._now_playing, {'video_id':'a'*11, 'alexa_intent_at':10}), \
                mock.patch.object(server._playback_revision_state, 'prefetched_next', evidence), \
                mock.patch.object(server, '_confirm_stream_delivery'):
            response = server._serve_youtube_stream(VID, confirm=True)
            self.assertFalse(evidence['delivered'])
            self.assertTrue(b''.join(response.response))
            self.assertTrue(evidence['delivered'])
            response.close()

    def test_failed_prefetch_never_becomes_playback_evidence(self):
        evidence = {'video_id':VID, 'delivered':False}
        server._youtube_stream_for().open.side_effect = StreamError('track_unavailable',404)
        with server.app.test_request_context('/proxy/?video_id='+VID), \
                mock.patch.object(server._playback_revision_state, 'prefetched_next', evidence):
            response = server._serve_youtube_stream(VID, confirm=True)
            self.assertEqual(response.status_code,404)
            self.assertFalse(evidence['delivered'])
            response.close()

    def test_unavailable_evidence_is_scoped_to_current_echo_attempt(self):
        for code, confirm, current in [('track_unavailable',True,VID),
                ('resolve_timeout',True,VID), ('track_unavailable',False,VID),
                ('track_unavailable',True,'a'*11)]:
            server._youtube_stream_for().open.side_effect = StreamError(code,404 if code == 'track_unavailable' else 503)
            with server.app.test_request_context('/proxy/?video_id='+VID), \
                    mock.patch.dict(server._now_playing, {'video_id':current,'alexa_intent_at':10},clear=True), \
                    mock.patch.object(server._playback_output, 'snapshot', return_value={'playback_output':'alexa','output_token':'owner1'}):
                self.assertNotIn('_alexa_stream_failure', server._now_playing)
                response = server._serve_youtube_stream(VID,confirm=confirm)
                output=server._playback_output.snapshot()
                expected=code=='track_unavailable' and confirm and current==VID and output['playback_output']=='alexa'
                self.assertEqual('_alexa_stream_failure' in server._now_playing, expected)
                response.close()

    def test_old_signed_stream_cannot_confirm_a_new_same_song_seek(self):
        from types import SimpleNamespace
        for old in (True,False):
            self.relay=Relay(Upstream(),b'audio',mock.Mock())
            server._youtube_stream_for().open.return_value=self.relay
            revision='i'+format(int((9 if old else 10)*1000000),'x')
            identity=SimpleNamespace(stream_control_revision=mock.Mock(return_value=revision))
            with server.app.test_request_context('/proxy/?video_id='+VID+'&cap=signed'), \
                    mock.patch.dict(server._now_playing,{'video_id':VID,'alexa_intent_at':10}), \
                    mock.patch.object(server,'_multiuser_layer',SimpleNamespace(alexa_identity=identity)), \
                    mock.patch.object(server,'_confirm_stream_delivery') as confirm:
                response=server._serve_youtube_stream(VID,confirm=True)
                self.assertTrue(b''.join(response.response).startswith(b'audio'))
                response.close()
                self.assertEqual(confirm.call_count,0 if old else 1)

    def test_audio_wait_hint_streams_without_disk_or_echo_side_effects(self):
        with mock.patch.object(server,'_confirm_stream_delivery') as confirm:
            r=self.client.get('/audio/?video_id='+VID+'&wait=1',headers=self.headers)
            self.assertEqual(r.status_code,200);self.assertNotIn('X-Cache',r.headers)
            self.assertTrue(r.data.startswith(b'audio'));r.close();confirm.assert_not_called()
        self.assertEqual(os.listdir(self.temp.name),[])

    def test_unauthorized_requests_never_resolve_media(self):
        r=self.client.get('/audio/?video_id='+VID)
        self.assertEqual(r.status_code,401);server._youtube_stream_for().open.assert_not_called()

    def test_head_releases_upstream_and_preserves_length(self):
        r=self.client.head('/audio/?video_id='+VID,headers=self.headers)
        self.assertEqual(r.status_code,200);self.assertEqual(r.data,b'')
        self.assertEqual(r.headers['Content-Length'],'12');self.assertTrue(self.upstream.closed)
        self.release.assert_called_once()

    def test_range_and_if_range_are_forwarded_to_relay(self):
        r=self.client.get('/audio/?video_id='+VID,headers={**self.headers,'Range':'bytes=3-','If-Range':'"same"'})
        server._youtube_stream_for().open.assert_called_once_with(VID,method='GET',byte_range='bytes=3-',if_range='"same"');r.close()

    def test_upstream_failure_is_structured_and_retryable(self):
        server._youtube_stream_for().open.side_effect=StreamError('resolve_timeout')
        r=self.client.get('/audio/?video_id='+VID,headers=self.headers)
        self.assertEqual(r.status_code,503);self.assertTrue(r.json['error']['retryable'])
        self.assertEqual(r.headers['Retry-After'],'2');self.assertNotIn('googlevideo',r.get_data(as_text=True))

    def test_prefetch_only_prepares_url(self):
        with mock.patch.object(server,'_ensure_audio_ready_for_play') as prepare:
            r=self.client.get('/audio/?video_id='+VID+'&prefetch=1',headers=self.headers)
            self.assertEqual(r.status_code,202);prepare.assert_called_once_with(VID,prefetch=True)
            server._youtube_stream_for().open.assert_not_called()

    def test_preparation_never_schedules_file_download(self):
        with mock.patch.object(server._audio_jobs,'submit') as submit, mock.patch.object(server._youtube_stream_for(),'resolve') as resolve:
            server._ensure_audio_ready_for_play(VID)
            submit.call_args.args[1]()
            resolve.assert_called_once_with(VID)

    def test_paused_same_song_cannot_be_reconfirmed_by_old_stream(self):
        with server.app.test_request_context('/proxy/?video_id='+VID), \
                mock.patch.dict(server._now_playing, {'video_id': VID, 'alexa_intent_at': 10}), \
                mock.patch.object(server, '_confirm_stream_delivery') as confirm:
            response = server._serve_youtube_stream(VID, confirm=True)
            # Pause can arrive while the upstream is still preparing its body.
            server._now_playing.update(playing=False, alexa_intent_at=11)
            self.assertEqual(list(response.response), [])
            response.close()
            confirm.assert_not_called()
        self.release.assert_called_once()

    def test_pause_does_not_truncate_an_already_started_audio_response(self):
        with server.app.test_request_context('/proxy/?video_id='+VID), \
                mock.patch.dict(server._now_playing, {'video_id': VID, 'alexa_intent_at': 10}), \
                mock.patch.object(server, '_confirm_stream_delivery') as confirm:
            response = server._serve_youtube_stream(VID, confirm=True)
            chunks = iter(response.response)
            self.assertEqual(next(chunks), b'audio')
            server._now_playing.update(playing=False, alexa_intent_at=11)
            self.assertEqual(b''.join(chunks), b'123456789012')
            response.close()
            confirm.assert_called_once_with(VID)
        self.release.assert_called_once()

    def test_pause_while_upstream_opens_cannot_be_adopted_as_new_intent(self):
        def opened(*args, **kwargs):
            server._now_playing.update(playing=False, alexa_intent_at=11)
            return self.relay
        server._youtube_stream_for().open.side_effect = opened
        with server.app.test_request_context('/proxy/?video_id='+VID), \
                mock.patch.dict(server._now_playing, {'video_id': VID, 'alexa_intent_at': 10}), \
                mock.patch.object(server, '_confirm_stream_delivery') as confirm:
            response = server._serve_youtube_stream(VID, confirm=True)
            self.assertEqual(list(response.response), [])
            response.close()
            confirm.assert_not_called()
        self.release.assert_called_once()

    def test_closed_uniterated_response_releases_stream(self):
        with server.app.test_request_context('/audio/?video_id='+VID):
            r=server._serve_youtube_stream(VID)
            r.close()
        self.release.assert_called_once();self.assertTrue(self.upstream.closed)

    def test_stale_echo_transfer_cannot_confirm_new_playback(self):
        with server.app.test_request_context('/proxy/?video_id='+VID), \
             mock.patch.object(server,'_generation_superseded',return_value=True), \
             mock.patch.object(server,'_stream_superseded',return_value=True), \
             mock.patch.object(server,'_confirm_stream_delivery') as confirm:
            r=server._serve_youtube_stream(VID,confirm=True,cancellable=True)
            self.assertEqual(b''.join(r.response),b'');r.close();confirm.assert_not_called()

    def test_explicit_download_streams_with_an_attachment_filename(self):
        before=server._youtube_stream_for().current.video
        r=self.client.get('/audio/?video_id='+VID,headers={**self.headers,'X-MusicBox-Download':'1'})
        self.assertEqual(r.status_code,200)
        self.assertIn('attachment',r.headers['Content-Disposition'])
        self.assertTrue(r.data.startswith(b'audio'));r.close()
        self.assertEqual(server._youtube_stream_for().current.video,before)



    def test_echo_stream_closes_after_same_song_handoff_without_generation_change(self):
        owner={'playback_output':'alexa','output_token':'echo-token'}
        with server.app.test_request_context('/proxy/?video_id='+VID), mock.patch.object(server._playback_output,'snapshot',side_effect=lambda:dict(owner)), mock.patch.object(server,'_confirm_stream_delivery'), mock.patch.object(server._youtube_stream_for().current,'activate'):
            response=server._serve_youtube_stream(VID,confirm=True,cancellable=True)
            chunks=iter(response.response)
            self.assertEqual(next(chunks),b'audio')
            owner.update(playback_output='phone',output_token='phone-token')
            self.assertEqual(list(chunks),[])
            response.close()
        self.assertTrue(self.upstream.closed)
        self.release.assert_called_once()


    def test_audio_language_metadata_requires_auth_and_never_returns_signed_urls(self):
        service=server._youtube_stream_for()
        self.addCleanup(mock.patch.stopall)
        resolve=mock.patch.object(service,'resolve').start()
        resolve.return_value={'audio_tracks':[{'id':'hi.4','label':'Hindi','original':True}], 'audio_track':'hi.4', 'url':'https://private.googlevideo.com/private'}
        response=self.client.get('/audio/?video_id='+VID+'&audio_tracks=1',headers=self.headers)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json['selected'],'hi.4')
        self.assertNotIn('googlevideo',response.get_data(as_text=True))
        response=self.client.get('/audio/?video_id='+VID+'&audio_tracks=1')
        self.assertEqual(response.status_code,401)

    def test_language_selection_is_forwarded_and_download_remains_attachment(self):
        response=self.client.get('/audio/?video_id='+VID+'&audio_track=en.4',headers={**self.headers,'X-MusicBox-Download':'1'})
        self.assertEqual(response.status_code,200)
        server._youtube_stream_for().open.assert_called_once_with(VID,method='GET',byte_range=None,if_range=None,audio_track='en.4')
        self.assertIn('.m4a',response.headers['Content-Disposition'])
        response.close()

if __name__=='__main__':unittest.main()
