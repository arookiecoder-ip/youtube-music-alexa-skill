"""Exercise the actual queue route without starting Alexa or downloading audio."""
from feature_support import Runtime
import copy
import secrets
from pathlib import Path
import re
import threading
import time
import unittest
import sys
from unittest.mock import Mock
from flask import Flask, jsonify, request
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from playback_output import PlaybackOutput, OutputConflict
from queue_commands import QueueCommands

A, B, C, D = 'aaaaaaaaaaa', 'bbbbbbbbbbb', 'ccccccccccc', 'ddddddddddd'

def track(video, title=None):
    return {'video_id': video, 'title': title or video, 'artist': 'Artist', 'duration_ms': 180000, 'thumbnail': 'image'}

class PhoneQueueTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.state = {'queue': [track(A), track(B)], 'queue_index': 0, 'video_id': A,
                      'playing': True, 'position_ms': 7000, 'playback_revision': 0}
        self.notify = Mock()
        self.echo = Mock()
        self.output = PlaybackOutput()
        namespace = {'secrets': secrets, 'app': self.app, 'request': request, 'jsonify': jsonify, 'time': time,
            'error_response': lambda message, status: (jsonify({'error': message}), status),
            '_np_lock': threading.RLock(), '_now_playing': self.state, '_notify_sse': self.notify,
            '_thumbnail_url': lambda raw: raw.get('url', '') if isinstance(raw, dict) else (raw or ''),
            '_valid_video_id': lambda value: isinstance(value, str) and bool(re.fullmatch(r'[A-Za-z0-9_-]{11}', value)),
            '_reset_progress': lambda position: self.state.update(position_ms=position, started_at=time.time()),
            '_computed_position_ms': lambda: self.state['position_ms'], 'alexa_remote': self.echo,
            '_playback_output': self.output, 'OutputConflict': OutputConflict,
            '_bump_playback_generation': Mock(), '_ensure_audio_ready_for_play': Mock(),
            '_queue_commands': QueueCommands(), '_queue_version_locked': lambda: 1}
        from app_queue_routes import register_app_queue_routes
        from output_routes import register_output_routes
        runtime = Runtime(namespace)
        (runtime._claim_alexa_output, runtime._HANDOFF_PAUSE_TIMEOUT,
         runtime._pause_echo_for_handoff) = register_output_routes(self.app, runtime)
        register_app_queue_routes(self.app, runtime)
        self.namespace = namespace
        self.client = self.app.test_client()

    def post(self, action, after=A, tracks=None, **extra):
        return self.client.post('/api/app/queue/', json={'action': action, 'after': after,
            'tracks': [] if tracks is None else tracks, **extra})

    def claim(self):
        return self.output.phone('phone-one', lambda: None)['output_token']

    def test_delayed_browser_reports_cannot_overwrite_newer_media_state(self):
        token = self.claim()
        extra = dict(output_owner='phone-one', output_token=token)
        self.assertEqual(self.post('current', playing=True, position_ms=18000, report_sequence=4, **extra).status_code, 200)
        stale = self.post('current', playing=False, position_ms=2000, report_sequence=3, **extra)
        self.assertTrue(stale.json['stale_report'])
        self.assertEqual(self.state['position_ms'], 18000)
        self.assertTrue(self.state['playing'])
        self.assertEqual(self.post('current', report_sequence=True, **extra).status_code, 400)
        self.assertEqual(self.post('clear', report_sequence=5, **extra).status_code, 200)
        self.assertTrue(self.post('start', tracks=[track(A)], report_sequence=4, **extra).json['stale_report'])
        self.assertEqual(self.state['queue'], [])


    def test_revision_conflicts_cannot_apply_edits_but_phone_full_publication_wins(self):
        before = copy.deepcopy(self.state)
        self.assertEqual(self.post('next', tracks=[track(C)], expected_queue_version=0).status_code, 409)
        self.assertEqual(self.state, before)
        self.assertEqual(self.post('start', tracks=[track(A), track(C)], expected_queue_version=0).status_code, 200)

    def test_stale_duplicate_entry_id_cannot_move_the_cursor(self):
        self.state['queue'] = [dict(track(A), entry_id='first'), dict(track(A), entry_id='second')]
        self.assertEqual(self.post('current', queue_index=1, current_entry_id='first').status_code, 409)
        self.assertEqual(self.state['queue_index'], 0)
        self.assertEqual(self.post('current', queue_index=1, current_entry_id='second').status_code, 200)
        self.assertEqual(self.state['queue_index'], 1)

    def test_repeated_modern_insert_is_applied_once(self):
        response = self.post('next', tracks=[track(C)], command_id='insert-one')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.post('next', tracks=[track(C)], command_id='insert-one').status_code, 200)
        self.assertEqual([row['video_id'] for row in self.state['queue']], [A, C, B])
        self.assertEqual(self.post('next', tracks=[track(D)], command_id='insert-one').status_code, 409)
        self.assertEqual([row['video_id'] for row in self.state['queue']], [A, C, B])

    def test_delayed_phone_updates_cannot_overwrite_alexa_takeover(self):
        token = self.claim()
        self.output.alexa(wait=False)
        before = copy.deepcopy(self.state)
        for action, items in [('start', [track(C)]), ('current', []), ('extend', [track(C)])]:
            result = self.post(action, after=C if action == 'start' else A, tracks=items,
                               output_owner='phone-one', output_token=token)
            self.assertEqual(result.status_code, 409)
            self.assertEqual(result.json['error']['code'], 'output_changed')
        self.assertEqual(self.state, before)
        self.notify.assert_not_called()

    def test_phone_local_order_wins_without_dispatching_an_echo(self):
        token = self.claim()
        result = self.post('start', after=C, tracks=[track(C), track(A), track(B)], queue_index=0,
                           output_owner='phone-one', output_token=token, playing=True)
        self.assertEqual(result.status_code, 200)
        self.assertEqual([row['video_id'] for row in self.state['queue']], [C, A, B])
        self.assertTrue(self.state['playback_confirmed'])
        self.assertFalse(self.state['playback_processing'])
        self.assertEqual(self.echo.mock_calls, [])

    def test_phone_pause_is_settled_but_real_buffering_is_not(self):
        token = self.claim()
        extra = dict(output_owner='phone-one', output_token=token)
        self.assertEqual(self.post('current', playing=False, buffering=False, **extra).status_code, 200)
        self.assertTrue(self.state['playback_confirmed'])
        self.assertFalse(self.state['playback_processing'])
        self.assertEqual(self.post('current', playing=False, buffering=True, **extra).status_code, 200)
        self.assertFalse(self.state['playback_confirmed'])
        self.assertTrue(self.state['playback_processing'])

    def test_canonical_queue_url_updates_without_redirect(self):
        response = self.client.post('/api/app/queue', json={
            'action': 'current', 'after': A, 'tracks': [], 'queue_index': 0,
            'playing': True, 'position_ms': 9000})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.headers.get('Location'))
        self.assertEqual(self.state['position_ms'], 9000)
        self.assertEqual(self.echo.mock_calls, [])

    def test_full_collection_start_is_atomic_and_preserves_duplicate_cursor(self):
        tracks = [track(A)] * 5000
        response = self.post('start', tracks=tracks, queue_index=4999, playing=True, position_ms=12000)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.state['queue']), 5000)
        self.assertEqual(self.state['queue_index'], 4999)
        self.assertEqual(self.state['position_ms'], 12000)
        self.assertEqual(self.echo.mock_calls, [])

    def test_full_start_and_incremental_edits_keep_distinct_limits(self):
        before = copy.deepcopy(self.state)
        self.assertEqual(self.post('start', tracks=[track(A)] * 5001).status_code, 400)
        self.assertEqual(self.post('extend', tracks=[track(C)] * 201).status_code, 400)
        self.assertEqual(self.state, before)

    def test_start_publishes_queue_and_selected_track_without_echo_command(self):
        result = self.post('start', after=B, tracks=[track(A), track(B, 'Selected')])
        self.assertEqual(result.status_code, 200)
        self.assertEqual((self.state['video_id'], self.state['title'], self.state['queue_index']), (B, 'Selected', 1))
        self.assertEqual(self.state['position_ms'], 0)
        self.assertFalse(self.state['playback_confirmed'])
        self.echo.assert_not_called()
        self.assertEqual(self.echo.mock_calls, [])
        self.notify.assert_called_once()

    def test_next_inserts_after_current(self):
        self.assertEqual(self.post('next', tracks=[track(C)]).status_code, 200)
        self.assertEqual([t['video_id'] for t in self.state['queue']], [A, C, B])

    def test_extend_appends_and_deduplicates_radio(self):
        self.assertEqual(self.post('extend', tracks=[track(B), track(C), track(C)]).status_code, 200)
        self.assertEqual([t['video_id'] for t in self.state['queue']], [A, B, C])

    def test_current_advances_metadata_and_progress_without_replacing_queue(self):
        queue = self.state['queue']
        self.assertEqual(self.post('current', after=B, playing=True, position_ms=23000).status_code, 200)
        self.assertIs(self.state['queue'], queue)
        self.assertEqual(self.state['video_id'], B)
        self.assertEqual(self.state['queue_index'], 1)
        self.assertEqual(self.state['position_ms'], 23000)
        self.assertTrue(self.state['playback_confirmed'])

    def test_current_moves_to_exact_duplicate_occurrence_without_reordering(self):
        self.state['queue'] = [track(A), track(B), track(A, 'Repeated song'), track(C)]
        self.state.update(video_id=B, queue_index=1)
        queue = self.state['queue']
        self.assertEqual(self.post('current', after=A, queue_index=2, playing=True, position_ms=23000).status_code, 200)
        self.assertIs(self.state['queue'], queue)
        self.assertEqual((self.state['queue_index'], self.state['title']), (2, 'Repeated song'))
        self.assertEqual(self.state['position_ms'], 23000)
        self.assertEqual(self.echo.mock_calls, [])

    def test_same_video_new_occurrence_resets_progress(self):
        self.state['queue'] = [track(A), track(B), track(A)]
        self.assertEqual(self.post('current', after=A, queue_index=2).status_code, 200)
        self.assertEqual(self.state['position_ms'], 0)
        self.assertEqual(self.state['queue_index'], 2)

    def test_stale_duplicate_cursor_does_not_change_playback(self):
        before = copy.deepcopy(self.state)
        for index in (1, 200):
            self.assertEqual(self.post('current', after=A, queue_index=index, playing=True).status_code, 409)
        self.assertEqual(self.state, before)
        self.notify.assert_not_called()

    def test_invalid_cursor_is_rejected_before_state_changes(self):
        before = copy.deepcopy(self.state)
        for index in (-1, True, '0', 0.5):
            self.assertEqual(self.post('current', queue_index=index).status_code, 400)
        self.assertEqual(self.state, before)

    def test_current_pause_keeps_position(self):
        self.assertEqual(self.post('current', playing=False, position_ms=18000).status_code, 200)
        self.assertEqual(self.state['position_ms'], 18000)
        self.assertFalse(self.state['playing'])

    def test_stale_updates_do_not_resurrect_removed_tracks(self):
        before = copy.deepcopy(self.state)
        for action in ('current', 'next', 'extend'):
            self.assertEqual(self.post(action, after=D, tracks=[] if action == 'current' else [track(C)]).status_code, 409)
        self.assertEqual(self.state, before)
        self.notify.assert_not_called()

    def test_invalid_payloads_leave_queue_unchanged(self):
        before = copy.deepcopy(self.state)
        for payload in [None, [], {'action': 'invalid'}, {'action': 'start', 'after': A, 'tracks': []},
                        {'action': 'current', 'after': A, 'tracks': [track(A)]},
                        {'action': 'current', 'after': A, 'playing': 'true'},
                        {'action': 'current', 'after': A, 'position_ms': -1},
                        {'action': 'start', 'after': A, 'tracks': [track('invalid')]}]:
            self.assertEqual(self.client.post('/api/app/queue/', json=payload).status_code, 400)
        self.assertEqual(self.state, before)

    def test_next_for_a_noncurrent_song_is_rejected(self):
        self.assertEqual(self.post('next', after=B, tracks=[track(C)]).status_code, 409)

    def test_phone_publish_warms_current_audio_without_dispatching_echo(self):
        token = self.claim()
        response = self.post('start', tracks=[track(A)], playing=True, output_owner='phone-one', output_token=token)
        self.assertEqual(response.status_code, 200)
        self.namespace['_ensure_audio_ready_for_play'].assert_called_once_with(A, wait=False)
        self.echo.assert_not_called()

    def test_extend_keeps_distinct_playlist_occurrences_and_retry_does_not_duplicate(self):
        token = self.claim()
        initial = dict(track(A), entry_id='first')
        repeated = dict(track(A), entry_id='second')
        self.post('start', tracks=[initial], output_owner='phone-one', output_token=token)
        for _ in range(2):
            response = self.post('extend', tracks=[repeated], output_owner='phone-one', output_token=token)
            self.assertEqual(response.status_code, 200)
        self.assertEqual([t['entry_id'] for t in self.state['queue']], ['first', 'second'])

if __name__ == '__main__':
    unittest.main()

class EchoQueueFenceTests(PhoneQueueTests):
    def test_echo_queue_uses_selected_echo_fence_without_a_phone_lease(self):
        output=self.output.alexa('echo-one',wait=False)
        response=self.post('start',tracks=[track(A),track(B)],queue_index=0,playing=True,
            alexa_serial='echo-one',output_token=output['output_token'])
        self.assertEqual(response.status_code,200)
        self.assertEqual(self.output.snapshot()['playback_output'],'alexa')
        self.assertEqual(self.echo.mock_calls,[])

    def test_echo_replacement_is_one_fenced_dispatch_without_pause_resume_pair(self):
        output=self.output.alexa('echo-one',wait=False)
        send=Mock();self.namespace['_schedule_play_dispatch']=send
        response=self.post('start',tracks=[track(C)],after=C,queue_index=0,position_ms=3200,
            alexa_serial='echo-one',output_token=output['output_token'],start_playback=True,command_id='one-replacement')
        self.assertEqual(response.status_code,200);self.assertTrue(response.json['alexa_scheduled'])
        self.assertTrue(self.state['playing']);self.assertTrue(self.state['playback_processing'])
        self.assertFalse(self.state['playback_confirmed']);send.assert_called_once()
        self.assertEqual(send.call_args.args,('echo-one',C))
        self.assertEqual(send.call_args.kwargs['offset_ms'],3200)
        self.assertEqual(send.call_args.kwargs['expected_output'],output['output_token'])
        self.echo.assert_not_called()

    def test_unfenced_queue_cannot_request_alexa_playback(self):
        response=self.post('start',tracks=[track(C)],after=C,start_playback=True)
        self.assertEqual(response.status_code,400)

    def test_old_echo_token_cannot_overwrite_new_device_or_phone(self):
        old=self.output.alexa('echo-one',wait=False)
        self.output.alexa('echo-two',wait=False)
        before=copy.deepcopy(self.state)
        response=self.post('start',tracks=[track(C)],after=C,alexa_serial='echo-one',output_token=old['output_token'])
        self.assertEqual(response.status_code,409);self.assertEqual(self.state,before)
        self.output.phone('phone-one',lambda:None)
        response=self.post('start',tracks=[track(C)],after=C,alexa_serial='echo-one',output_token=old['output_token'])
        self.assertEqual(response.status_code,409);self.assertEqual(self.state,before)

    def test_echo_switch_during_validation_is_fenced_again_at_commit(self):
        old=self.output.alexa('echo-one',wait=False)
        before=copy.deepcopy(self.state)
        self.namespace['_thumbnail_url']=lambda raw:(self.output.alexa('echo-two',wait=False),raw)[1]
        response=self.post('start',tracks=[track(C)],after=C,alexa_serial='echo-one',output_token=old['output_token'])
        self.assertEqual(response.status_code,409);self.assertEqual(self.state,before)
