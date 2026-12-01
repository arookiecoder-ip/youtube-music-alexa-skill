import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from browser_lyrics import BrowserLyrics, normalize_lyrics


class BrowserLyricsTests(TestCase):
    def test_timed_dataclasses_are_normalized_and_sorted(self):
        result = normalize_lyrics({'lyrics':[SimpleNamespace(text='Later', start_time=2000),
                                            SimpleNamespace(text='First', start_time=0)], 'source':'Provider'})
        self.assertEqual(result['lines'], [{'text':'First','start_ms':0}, {'text':'Later','start_ms':2000}])
        self.assertEqual(result['text'], 'First\nLater')

    def test_missing_plain_and_oversized_lyrics(self):
        self.assertFalse(normalize_lyrics(None)['available'])
        self.assertEqual(normalize_lyrics({'lyrics':'hello'})['text'], 'hello')
        self.assertEqual(len(normalize_lyrics({'lyrics':'x'*100000})['text']),64000)

    def test_cache_is_bounded_and_never_crosses_account_identities(self):
        provider = mock.Mock()
        provider.get_watch_playlist.return_value = {'lyrics':'browse'}
        provider.get_lyrics.return_value = {'lyrics':'Alice lyrics'}
        cache = BrowserLyrics(limit=2, now=lambda:10)
        self.assertEqual(cache.get('alice','AAAAAAAAAAA',provider)['text'],'Alice lyrics')
        provider.get_lyrics.return_value = {'lyrics':'Bob lyrics'}
        self.assertEqual(cache.get('bob','AAAAAAAAAAA',provider)['text'],'Bob lyrics')
        self.assertEqual(cache.get('alice','AAAAAAAAAAA',provider)['text'],'Alice lyrics')
        cache.get('alice','BBBBBBBBBBB',provider)
        self.assertEqual(len(cache.entries),2)
        self.assertNotIn(('bob','AAAAAAAAAAA'),cache.entries)

    def test_plain_fallback_refresh_and_expiry(self):
        now=[10]
        provider=mock.Mock()
        provider.get_watch_playlist.return_value={'lyrics':'browse'}
        provider.get_lyrics.side_effect=[RuntimeError('timed unavailable'), {'lyrics':'plain'}, {'lyrics':'refreshed'}, {'lyrics':'after expiry'}]
        cache=BrowserLyrics(now=lambda:now[0])
        self.assertEqual(cache.get('alice','AAAAAAAAAAA',provider)['text'],'plain')
        self.assertEqual(cache.get('alice','AAAAAAAAAAA',provider,refresh=True)['text'],'refreshed')
        now[0]+=3601
        self.assertEqual(cache.get('alice','AAAAAAAAAAA',provider)['text'],'after expiry')

    def test_empty_timed_response_uses_plain_lyrics(self):
        provider=mock.Mock()
        provider.get_watch_playlist.return_value={'lyrics':'browse'}
        provider.get_lyrics.side_effect=[None,{'lyrics':'Plain lyrics'}]
        self.assertEqual(BrowserLyrics().get('alice','AAAAAAAAAAA',provider)['text'],'Plain lyrics')

    def test_exact_recording_fallback_adds_real_timestamps(self):
        import json
        provider=mock.Mock()
        provider.get_watch_playlist.return_value={'lyrics':'browse','tracks':[
            {'videoId':'AAAAAAAAAAA','title':'Song','artists':[{'name':'Artist'}],'length':'3:00'}]}
        provider.get_lyrics.return_value={'lyrics':'Plain lyrics'}
        response=mock.MagicMock(status_code=200)
        response.__enter__.return_value=response
        response.iter_content.return_value=[json.dumps({'duration':180,'syncedLyrics':'[00:01.25]First\n[00:04.500]Second'}).encode()]
        with mock.patch('browser_lyrics.requests.get',return_value=response) as get:
            result=BrowserLyrics().get('alice','AAAAAAAAAAA',provider)
        self.assertEqual(result['lines'],[{'text':'First','start_ms':1250},{'text':'Second','start_ms':4500}])
        self.assertEqual(result['source'],'LRCLIB')
        self.assertEqual(get.call_args.kwargs['params'],{'track_name':'Song','artist_name':'Artist','duration':180})

    def test_wrong_duration_or_failed_timing_source_preserves_plain_lyrics(self):
        import json
        provider=mock.Mock()
        provider.get_watch_playlist.return_value={'lyrics':'browse'}
        provider.get_lyrics.return_value={'lyrics':'Plain lyrics'}
        provider.get_song.return_value={'videoDetails':{'title':'Song','author':'Artist','lengthSeconds':'180'}}
        response=mock.MagicMock(status_code=200)
        response.__enter__.return_value=response
        response.iter_content.return_value=[json.dumps({'duration':220,'syncedLyrics':'[00:01.25]Wrong recording'}).encode()]
        with mock.patch('browser_lyrics.requests.get',return_value=response):
            self.assertEqual(BrowserLyrics().get('alice','AAAAAAAAAAA',provider)['text'],'Plain lyrics')
        with mock.patch('browser_lyrics.requests.get',side_effect=TimeoutError):
            self.assertEqual(BrowserLyrics().get('alice','AAAAAAAAAAA',provider)['text'],'Plain lyrics')

    def test_enhanced_lrc_keeps_word_cues_and_plain_display_text(self):
        result = normalize_lyrics({'lyrics': [
            {'text': '<00:01.20>Hello <00:01.75>world!', 'start_time': 1200},
            {'text': 'Line timing only', 'start_time': 3000},
        ]})
        first, second = result['lines']
        self.assertEqual(first['text'], 'Hello world!')
        self.assertEqual(first['words'], [
            {'text': 'Hello ', 'start_ms': 1200},
            {'text': 'world!', 'start_ms': 1750},
        ])
        self.assertNotIn('words', second)

    def test_native_word_sync_takes_priority_over_line_sync(self):
        import json
        provider = mock.Mock()
        provider.get_watch_playlist.return_value = {'lyrics': 'browse', 'tracks': [
            {'videoId': 'AAAAAAAAAAA', 'title': 'Song', 'artists': [{'name': 'Artist'}], 'length': '3:00'}
        ]}
        provider.get_lyrics.return_value = {'lyrics': [{'text': 'Hello world', 'start_time': 1000}]}
        response = mock.MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [json.dumps({
            'duration': 180, 'hasWordSync': True,
            'lyricsfile': "lines:\n- text: Hello world\n  start_ms: 1250\n  words:\n  - text: 'Hello '\n    start_ms: 1250\n  - text: world\n    start_ms: 1750\n",
        }).encode()]
        with mock.patch('browser_lyrics.requests.get', return_value=response):
            result = BrowserLyrics().get('alice', 'AAAAAAAAAAA', provider)
        self.assertEqual(result['lines'][0]['start_ms'], 1000)
        self.assertEqual(result['lines'][0]['words'][1]['start_ms'], 1500)

    def test_lrc_offset_applies_to_every_line_and_word(self):
        import json
        provider = mock.Mock()
        provider.get_watch_playlist.return_value = {'tracks': [
            {'videoId': 'AAAAAAAAAAA', 'title': 'Song', 'artists': [{'name': 'Artist'}], 'length': '3:00'}
        ]}
        response = mock.MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [json.dumps({
            'duration': 180,
            'syncedLyrics': '[offset:-900]\n[00:00.50]<00:00.50>Hello <00:01.20>world\n[00:03.50]Later',
        }).encode()]
        with mock.patch('browser_lyrics.requests.get', return_value=response):
            first, second = BrowserLyrics().get('alice', 'AAAAAAAAAAA', provider)['lines']
        self.assertEqual(first['start_ms'], 0)
        self.assertEqual([word['start_ms'] for word in first['words']], [0, 300])
        self.assertEqual(second['start_ms'], 2600)

    def test_late_alternate_word_cues_do_not_replace_exact_video_timing(self):
        provider = mock.Mock()
        provider.get_watch_playlist.return_value = {'lyrics': 'browse'}
        provider.get_lyrics.return_value = {'lyrics': [{'text': 'Hello world', 'start_time': 1000}]}
        alternate = {'lines': [{'text': 'Hello world', 'start_ms': 2600,
                                'words': [{'text': 'Hello world', 'start_ms': 2600}]}]}
        with mock.patch('browser_lyrics.synced_fallback', return_value=alternate):
            result = BrowserLyrics().get('alice', 'AAAAAAAAAAA', provider)
        self.assertEqual(result['lines'], [{'text': 'Hello world', 'start_ms': 1000}])
