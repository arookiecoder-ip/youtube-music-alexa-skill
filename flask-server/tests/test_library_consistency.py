"""Exercise the real account library handlers with an isolated provider."""
import asyncio
from unittest.mock import AsyncMock, Mock, patch
import pytest

from test_audio_endpoint import server, VID


@pytest.fixture
def provider(monkeypatch):
    yt = Mock()
    monkeypatch.setattr(server, '_get_ytmusic_home', lambda *args: yt)
    monkeypatch.setattr(server, '_has_own_youtube_session', lambda identity: True)
    monkeypatch.setattr(server, '_yt_auth_file', lambda identity: __file__)
    monkeypatch.setattr(server, '_recs_cache', server.FeedCache(force_after=60))
    return yt


def invoke(fn, body=None, *args):
    with server.app.test_request_context('/', json=body, method='DELETE' if body is not None else 'GET'):
        return server.app.make_response(asyncio.run(fn(*args)))


def listen(token):
    return dict(videoId=VID, feedbackToken=token, title='Repeat', played='Yesterday')


def test_only_chosen_occurrence_is_removed_and_verified(provider):
    rows = [listen('first-secret'), listen('second-secret')]
    provider.get_history.side_effect = [rows, rows, rows[:1]]
    provider.remove_history_items.return_value = {}
    response = invoke(server.app.view_functions['get_history'])
    assert response.status_code == 200
    assert b'secret' not in response.data
    first, second = response.json
    assert first['played'] == 'Yesterday'
    assert first['history_id'] != second['history_id']
    assert invoke(server.app.view_functions['remove_history_item'], second, VID).json == {'ok': True}
    provider.remove_history_items.assert_called_once_with(['second-secret'])
    assert provider.get_history.call_count == 3


def test_history_failure_never_means_empty_or_success(provider):
    provider.get_history.return_value = [listen('one')]
    key = invoke(server.app.view_functions['get_history']).json[0]
    provider.remove_history_items.return_value = {}
    assert invoke(server.app.view_functions['remove_history_item'], key, VID).status_code == 502
    provider.get_history.side_effect = RuntimeError('offline')
    assert invoke(server.app.view_functions['get_history']).status_code == 503
    assert invoke(server.app.view_functions['remove_history_item'], key, VID).status_code == 502


def test_missing_duplicate_or_foreign_occurrence_is_never_mutated(provider):
    provider.get_history.return_value = [listen('one'), listen('one'), listen(None)]
    key, _, missing = invoke(server.app.view_functions['get_history']).json
    assert missing['history_id'] is None
    assert invoke(server.app.view_functions['remove_history_item'], {}, VID).status_code == 400
    assert invoke(server.app.view_functions['remove_history_item'], key, VID).status_code == 409
    provider.get_history.return_value = [listen('one')]
    with patch.object(server, '_current_identity', return_value='user:another'):
        assert invoke(server.app.view_functions['remove_history_item'], key, VID).status_code == 409
    with patch.object(server, '_yt_auth_file', return_value=None):
        assert invoke(server.app.view_functions['get_history']).status_code == 403
        assert invoke(server.app.view_functions['remove_history_item'], key, VID).status_code == 403
    provider.remove_history_items.assert_not_called()


def test_recommendations_are_scoped_and_favor_new_tracks(provider, monkeypatch):
    provider.get_history.return_value = [listen('one')]
    radio = AsyncMock(return_value=[{'video_id': VID}, {'video_id': 'new'}])
    monkeypatch.setattr(server.Supporting, 'get_radio_queue', radio)
    monkeypatch.setattr(server.Supporting, 'get_charts_queue', AsyncMock(return_value=[{'video_id': 'chart'}]))
    with server.app.test_request_context('/?refresh=1'):
        with patch.object(server, '_current_identity', return_value='user:first'):
            result = server.get_recommendations().json
            assert result[0]['video_id'] == 'new'
            assert server.get_recommendations().json == result
            radio.assert_awaited_once_with(VID)
        with patch.object(server, '_current_identity', return_value='user:second'):
            provider.get_history.side_effect = RuntimeError('offline')
            assert server.get_recommendations().json == [{'video_id': 'chart'}]


def test_large_library_and_unavailable_provider(provider, monkeypatch):
    library = Mock()
    library.rows.return_value = []
    monkeypatch.setattr(server, '_local_library', lambda: library)
    cache = server.LikedSongsCache()
    monkeypatch.setattr(server, '_liked_cache', lambda *args: cache)
    try:
        provider.get_liked_songs.return_value = {'tracks': [{'videoId': str(i)} for i in range(1002)]}
        assert len(invoke(server.api_get_liked_songs).json['liked_songs']) == 1002
        provider.get_liked_songs.assert_called_once_with(None)
        cache.clear()
        provider.get_liked_songs.side_effect = RuntimeError('unavailable')
        assert invoke(server.api_get_liked_songs).status_code == 503
    finally:
        cache.close()


def test_scope_rotates_on_login_and_worker_never_replays_authenticated_html():
    with server.app.test_request_context('/'):
        assert not server._browser_cache_scope()['browser_scope']
        server.session['mu_sid'] = 'one'
        first = server._browser_cache_scope()
        assert first == server._browser_cache_scope()
        server.session['mu_sid'] = 'two'
        assert first != server._browser_cache_scope()
    from pwa_routes import _SERVICE_WORKER_TEMPLATE
    assert 'SHELL_CACHE_KEY' not in _SERVICE_WORKER_TEMPLATE
    assert "if (key.startsWith('mb-pages-')) await caches.delete(key)" in _SERVICE_WORKER_TEMPLATE


def test_disconnected_or_restored_credentials_replace_client(tmp_path, monkeypatch):
    import os
    account = 'user:auth-stamp'
    path = tmp_path / 'credential'
    path.write_text('fixture')
    monkeypatch.setattr(server, '_yt_auth_file', lambda identity: str(path) if path.exists() else None)
    monkeypatch.setattr(server, '_ytmusic_client_from_auth', lambda path: object())
    first = server._get_ytmusic_home(account)
    assert server._get_ytmusic_home(account) is first
    os.utime(path, (1, 1))
    restored = server._get_ytmusic_home(account)
    assert restored is not first
    path.unlink()
    assert server._get_ytmusic_home(account) is not restored
