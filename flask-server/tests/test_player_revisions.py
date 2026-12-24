"""Account isolation and bounded work on repeated now-playing polls."""
from contextlib import contextmanager
import threading
from unittest.mock import patch

import playback_store
import server


@contextmanager
def player(identity):
    token = server._PLAYER_IDENTITY.set(identity)
    try:
        yield
    finally:
        server._PLAYER_IDENTITY.reset(token)


def version():
    with server._np_lock:
        return server._queue_version_locked()


def test_alternating_users_never_recopy_or_borrow_duplicate_queue_entries():
    identities = ('user:revision-a', 'user:revision-b')
    entries = {}
    with patch.object(playback_store, 'stable_queue_entries', wraps=playback_store.stable_queue_entries) as normalize:
        for identity in identities:
            with player(identity):
                queue = [{'video_id': 'track'} for _ in range(1000)]
                server._now_playing['queue'] = queue
                assert version() == 1
                entries[identity] = [row['entry_id'] for row in queue]
                assert len(set(entries[identity])) == 1000
        assert set(entries[identities[0]]).isdisjoint(entries[identities[1]])
        for identity in identities * 20:
            with player(identity):
                assert version() == 1
        assert normalize.call_count == 2
        with player(identities[0]):
            server._now_playing['queue'] = [{'video_id': 'track'}, {'video_id': 'track'}]
            assert version() == 2
            assert [row['entry_id'] for row in server._now_playing['queue']] == entries[identities[0]][:2]
            server._now_playing['queue'] = []
            assert version() == version() == 3
        with player(identities[1]):
            assert version() == 1


def test_download_generation_seek_and_delivery_are_private_and_purged():
    identity = 'user:revisions-private'
    with player(identity):
        generation = server._bump_playback_generation()
        server._playback_revision_state.prefetched_next = {'video_id': 'private'}
        server._playback_revision_state.last_reposition_at = 123
        with player('user:revisions-other'):
            assert server._current_playback_generation() == 0
            assert server._playback_revision_state.prefetched_next is None
            assert server._playback_revision_state.last_reposition_at == 0
            server._bump_playback_generation()
            server._bump_playback_generation()
        assert not server._generation_superseded(generation)
        assert server._playback_revision_state.prefetched_next['video_id'] == 'private'
        server._bump_playback_generation()
        assert server._generation_superseded(generation)
        assert not server._generation_superseded(None)
        server._forget_player_identity(identity)
        assert server._playback_revisions.peek(identity) is None
        assert server._playback_revision_state.prefetched_next is None


def test_empty_players_do_not_share_mutable_defaults():
    with patch.object(server._playback_store, 'load', return_value={}):
        a = server._new_player_state('user:left')
        b = server._new_player_state('user:right')
    a['queue'].append({'video_id': 'only-left'})
    assert b['queue'] == []


def test_snapshot_releases_lock_before_encoding_and_omits_unchanged_queue():
    app = server.app
    lock = threading.Lock()
    encode = app.json.dumps
    observations = []

    def check_encoding(*args, **kwargs):
        if args and isinstance(args[0], dict) and 'queue_version' in args[0]:
            observations.append(lock.locked())
        return encode(*args, **kwargs)

    with player('user:polling'), patch.object(server, '_np_lock', lock), \
            patch.object(server, '_jam_guest', return_value=False), \
            patch.object(server, '_effective_serial', return_value='phone'), \
            patch.object(server, '_alexa_access_enabled', return_value=False) as access, \
            patch.object(app.json, 'dumps', side_effect=check_encoding):
        server._now_playing['queue'] = [{'video_id': 'track'}]
        with app.test_request_context('/alexa/now_playing/'):
            first = app.view_functions['alexa_now_playing']().get_json()
        assert len(first['queue']) == 1
        with app.test_request_context('/alexa/now_playing/', query_string={'queue_version': first['queue_version']}):
            second = app.view_functions['alexa_now_playing']().get_json()
        assert 'queue' not in second
        assert first['queue_version'] == second['queue_version']
        assert observations == [False, False]
        assert access.call_count == 2
