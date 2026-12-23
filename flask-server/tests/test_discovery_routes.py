"""Provider fallbacks and connection lifetime for the extracted discovery routes."""
import asyncio
import threading
from unittest.mock import Mock, call

from flask import Flask
from album_routes import register_album_routes
from artist_routes import register_artist_routes
from explore_routes import register_explore_routes
from home_sources import build_home


def test_successful_track_lookup_does_not_construct_fallback_client():
    app = Flask(__name__)
    primary, fallback = Mock(), Mock()
    primary.get_watch_playlist.return_value = {'tracks': [
        {'videoId': 'track', 'album': {'id': 'MPREid', 'name': 'Record'}}]}
    register_album_routes(app, catalog_client=lambda: primary, anonymous_client=fallback,
                          valid_video_id=lambda video: video == 'track')
    client = app.test_client()
    assert client.get('/api/album/resolve/invalid').status_code == 400
    primary.get_watch_playlist.assert_not_called()
    response = client.get('/api/album/resolve/track')
    assert response.json['album_id'] == 'MPREid'
    fallback.assert_not_called()


def test_album_and_artist_provider_fallbacks():
    app = Flask(__name__)
    primary, fallback = Mock(), Mock()
    primary.get_album.side_effect = RuntimeError('invalid argument')
    fallback.get_album.return_value = dict(title='Album', tracks=[])
    primary.get_playlist.side_effect = RuntimeError('offline')
    fallback.get_playlist.return_value = {'tracks': [{'videoId': 'id', 'title': 'Track'}]}
    register_album_routes(app, catalog_client=lambda: primary, anonymous_client=lambda: fallback,
                          valid_video_id=bool)
    register_artist_routes(app, catalog_client=lambda: primary, anonymous_client=lambda: fallback)
    client = app.test_client()
    assert client.get('/api/album/MPREalbum').json['title'] == 'Album'
    primary.get_album.side_effect = RuntimeError('offline')
    assert client.get('/api/album/MPREalbum').status_code == 502
    # A network outage must not trigger another network call as an anonymous visitor.
    fallback.get_album.assert_called_once_with('MPREalbum')
    songs = client.get('/api/artist/UCartist/songs?browse_id=PLsongs')
    assert songs.json['songs'][0]['video_id'] == 'id'


def test_home_uses_nested_chart_rows_after_country_error_and_empty_history():
    provider = Mock()
    song = {'title': 'Test', 'videoId': 'aaaaaaaaaaa'}
    provider.get_charts.side_effect = [OSError('region unavailable'), {'songs': {'items': [song]}}]
    feed = asyncio.run(build_home(lambda: [], lambda: provider, 'IN'))
    assert feed['partial']
    assert feed['shelves'][0]['items'][0]['title'] == 'Test'
    assert provider.get_charts.call_args_list == [call('IN'), call('ZZ')]


def test_mood_sources_use_the_client_of_the_executing_thread():
    app = Flask(__name__)
    class Client:
        def __init__(self):
            self.owner = threading.get_ident()

        def search(self, query, kind, *args):
            assert self.owner == threading.get_ident()
            return [{'title': kind}] if kind in ('songs', 'albums') else []

        def get_mood_playlists(self, params):
            assert self.owner == threading.get_ident()
            return [{'playlistId': 'PLabc', 'title': params}]

    register_explore_routes(app, catalog_client=Client, signed_in_client=Client)
    client = app.test_client()
    assert client.get('/api/explore/moods/').status_code == 400
    response = client.get('/api/explore/moods/?params=Test')
    assert response.json['albums'] == [{'title': 'albums'}]
    assert response.json['songs'] == [{'title': 'songs'}]
    assert response.json['playlists'][0]['title'] == 'Test'
