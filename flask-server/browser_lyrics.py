"""Bounded, identity-scoped lyrics lookup for the browser player."""
from collections import OrderedDict
import threading
import time
import re
import math
import json
import unicodedata
import requests
import yaml


_WORD_CUE = re.compile(r'<(\d{1,3}):([0-5]\d(?:\.\d{1,3})?)>')
_LRC_OFFSET = re.compile(r'^\s*\[offset:\s*([+-]?\d{1,7})\s*\]\s*$', re.I | re.M)


def split_word_cues(text, line_start):
    """Read explicit Enhanced LRC word cues, preserving spaces and punctuation."""
    cues = list(_WORD_CUE.finditer(text))
    if not cues:
        return text, []
    plain = _WORD_CUE.sub('', text)
    if len(cues) > 128 or text[:cues[0].start()].strip():
        return plain, []
    words = []
    previous = line_start
    for index, cue in enumerate(cues):
        start = round((int(cue[1]) * 60 + float(cue[2])) * 1000)
        end = cues[index + 1].start() if index + 1 < len(cues) else len(text)
        if start < previous:
            return plain, []
        words.append({'text': text[cue.end():end], 'start_ms': start})
        previous = start
    words[0]['text'] = text[:cues[0].start()] + words[0]['text']
    return plain, [word for word in words if word['text']]


def normalize_lyrics(result):
    result = result if isinstance(result, dict) else {}
    raw = result.get('lyrics')
    lines = []
    if isinstance(raw, list):
        remaining = 64000
        for line in raw[:2000]:
            text = line.get('text', '') if isinstance(line, dict) else getattr(line, 'text', '')
            start = line.get('start_time', 0) if isinstance(line, dict) else getattr(line, 'start_time', 0)
            if not isinstance(text, str) or not isinstance(start, (int, float)) or not math.isfinite(start) or start < 0:
                continue
            text = text[:remaining]
            if not text:
                continue
            remaining -= len(text)
            text, words = split_word_cues(text, start)
            line = {'text': text, 'start_ms': int(start)}
            if words:
                line['words'] = words
            lines.append(line)
            if remaining <= 0:
                break
        lines.sort(key=lambda line: line['start_ms'])
        text = '\n'.join(line['text'] for line in lines)
    else:
        text = raw[:64000] if isinstance(raw, str) else ''
    return {'available': bool(text), 'text': text, 'lines': lines,
            'source': str(result.get('source') or '')[:256]}


def normalize_lyricsfile(raw):
    if not isinstance(raw, str) or len(raw) > 262144:
        return None
    try:
        document = yaml.safe_load(raw)
    except (yaml.YAMLError, RecursionError):
        return None
    source = document.get('lines') if isinstance(document, dict) else None
    if not isinstance(source, list):
        return None
    lines = []
    remaining = 64000
    for item in source[:2000]:
        if not isinstance(item, dict):
            continue
        text, start = item.get('text'), item.get('start_ms')
        if not isinstance(text, str) or not text.strip() or type(start) is not int or start < 0:
            continue
        if len(text) > remaining:
            break
        remaining -= len(text)
        line = {'text': text, 'start_ms': start}
        end = item.get('end_ms')
        if type(end) is int and end > start:
            line['end_ms'] = end
        words = item.get('words')
        if isinstance(words, list) and 0 < len(words) <= 128:
            cues = []
            previous = start
            for word in words:
                if not isinstance(word, dict):
                    break
                label, cue = word.get('text'), word.get('start_ms')
                if not isinstance(label, str) or len(label) > len(text) or type(cue) is not int or cue < previous:
                    break
                cues.append({'text': label, 'start_ms': cue})
                previous = cue
            if len(cues) == len(words) and ''.join(word['text'] for word in cues).strip() == text.strip():
                line['words'] = cues
        lines.append(line)
    lines.sort(key=lambda line: line['start_ms'])
    if not any(line.get('words') for line in lines):
        return None
    return {'available': True, 'text': '\n'.join(line['text'] for line in lines),
            'lines': lines, 'source': 'LRCLIB'}


def _lrclib_request(endpoint, params):
    with requests.get('https://lrclib.net/api/' + endpoint, params=params,
                      headers={'User-Agent': 'MusicBox/1.0 (browser synced lyrics)'},
                      timeout=(2, 4), stream=True) as response:
        if response.status_code != 200:
            return None
        payload = bytearray()
        for chunk in response.iter_content(16384):
            payload.extend(chunk)
            if len(payload) > 262144:
                return None
        return json.loads(payload)


def _canonical_name(value):
    return ' '.join(re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', value).casefold()))


def _clean_title(title):
    return re.sub(r"\s*[([]\s*from\s+[^)\]]*[)\]]\s*$", '', title, flags=re.I).strip()


def _lyric_candidate(result, duration):
    if not isinstance(result, dict):
        return None
    try:
        recorded_duration = float(result.get('duration') or 0)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(recorded_duration) or abs(recorded_duration - duration) > 5:
        return None
    word_synced = normalize_lyricsfile(result.get('lyricsfile')) if result.get('hasWordSync') else None
    if word_synced:
        return word_synced
    raw = result.get('syncedLyrics')
    timed = []
    if isinstance(raw, str):
        for row in raw.splitlines()[:2000]:
            stamps = list(re.finditer(r'\[(\d{1,3}):([0-5]\d(?:\.\d{1,3})?)\]', row))
            if not stamps:
                continue
            text = row[stamps[-1].end():].strip()
            if text:
                for stamp in stamps:
                    timed.append({'text': text, 'start_time': round((int(stamp[1]) * 60 + float(stamp[2])) * 1000)})
    normalized = normalize_lyrics({'lyrics': timed or result.get('plainLyrics'), 'source': 'LRCLIB'})
    offset_match = _LRC_OFFSET.search(raw) if isinstance(raw, str) else None
    if offset_match:
        offset = int(offset_match[1])
        for line in normalized['lines']:
            line['start_ms'] = max(0, line['start_ms'] + offset)
            for word in line.get('words', []):
                word['start_ms'] = max(0, word['start_ms'] + offset)
    return normalized if normalized['available'] else None


def _matching_search_results(rows, title, artists):
    if not isinstance(rows, list):
        return
    title_key = _canonical_name(_clean_title(title))
    artist_keys = {_canonical_name(artist) for artist in artists}
    for row in rows[:50]:
        if not isinstance(row, dict):
            continue
        name, artist = row.get('trackName'), row.get('artistName')
        if not isinstance(name, str) or not isinstance(artist, str):
            continue
        if _canonical_name(_clean_title(name)) != title_key:
            continue
        credits = {_canonical_name(credit) for credit in re.split(r'[,;&]|\s+(?:and|feat\.?|ft\.?)\s+', artist, flags=re.I)}
        credits.add(_canonical_name(artist))
        if artist_keys & credits:
            yield row


def synced_fallback(video, provider, playlist):
    """Find the same recording even when its soundtrack credit differs."""
    try:
        metadata = next((t for t in playlist.get('tracks', [])
                         if isinstance(t, dict) and t.get('videoId') == video), None)
        if not metadata:
            song = provider.get_song(video)
            metadata = song.get('videoDetails') if isinstance(song, dict) else None
        if not isinstance(metadata, dict):
            return None
        title = metadata.get('title')
        artists = [artist['name'] for artist in (metadata.get('artists') or [])
                   if isinstance(artist, dict) and isinstance(artist.get('name'), str) and artist['name'].strip()]
        author = metadata.get('author')
        if not artists and isinstance(author, str) and author.strip():
            artists = [re.sub(r'\s+-\s+Topic$', '', author).strip()]
        duration = metadata.get('lengthSeconds') or metadata.get('duration_seconds')
        clock = metadata.get('length') or metadata.get('duration')
        if not duration and isinstance(clock, str):
            duration = sum(int(part) * 60 ** i for i, part in enumerate(reversed(clock.split(':'))))
        if not duration:
            song = provider.get_song(video)
            details = song.get('videoDetails', {}) if isinstance(song, dict) else {}
            duration = details.get('lengthSeconds')
        duration = float(duration or 0)
        if not isinstance(title, str) or not title.strip() or not artists or not math.isfinite(duration) or duration <= 0:
            return None

        exact = _lyric_candidate(_lrclib_request('get', {
            'track_name': title, 'artist_name': artists[0], 'duration': round(duration),
        }), duration)
        if exact and exact['lines']:
            return exact
        try:
            rows = _lrclib_request('search', {'track_name': _clean_title(title), 'artist_name': artists[0]})
        except (requests.RequestException, ValueError):
            return exact
        matches = _matching_search_results(rows, title, artists)
        candidates = []
        for row in matches:
            candidate = _lyric_candidate(row, duration)
            if candidate:
                candidates.append((bool(candidate['lines']), any(line.get('words') for line in candidate['lines']),
                                   -abs(float(row['duration']) - duration), candidate))
        if candidates:
            best = max(candidates, key=lambda candidate: candidate[:3])[-1]
            return best if best['lines'] or not exact else exact
        return exact
    except Exception:
        # Optional timing enrichment must never hide usable YouTube lyrics.
        return None


def _same_line_timing(native, alternate):
    """Keep recording-specific timings if the alternate has different cues."""
    if len(native) != len(alternate):
        return False
    return all(' '.join(left['text'].casefold().split()) == ' '.join(right['text'].casefold().split())
               and abs(left['start_ms'] - right['start_ms']) <= 750
               for left, right in zip(native, alternate))


class BrowserLyrics:
    def __init__(self, limit=128, now=time.monotonic):
        self.limit, self.now = limit, now
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def get(self, identity, video, provider, refresh=False):
        key = (identity, video)
        with self.lock:
            cached = self.entries.pop(key, None)
            if cached and cached[0] > self.now() and not refresh:
                self.entries[key] = cached
                return cached[1]
        try:
            playlist = provider.get_watch_playlist(videoId=video, limit=1) or {}
        except Exception:
            playlist = {}
        browse = playlist.get('lyrics')
        result = None
        if browse:
            try:
                result = provider.get_lyrics(browse, timestamps=True)
            except Exception:
                result = None
            if not result or not result.get('lyrics'):
                try:
                    result = provider.get_lyrics(browse)
                except Exception:
                    result = None
        normalized = normalize_lyrics(result)
        if not any(line.get('words') for line in normalized['lines']):
            fallback = synced_fallback(video, provider, playlist)
            if fallback:
                if not normalized['available'] or (fallback['lines'] and not normalized['lines']):
                    normalized = fallback
                elif _same_line_timing(normalized['lines'], fallback['lines']):
                    for native, alternate in zip(normalized['lines'], fallback['lines']):
                        if alternate.get('words'):
                            shift = native['start_ms'] - alternate['start_ms']
                            native['words'] = [
                                dict(word, start_ms=word['start_ms'] + shift) for word in alternate['words']
                            ]
        with self.lock:
            self.entries[key] = (self.now() + (3600 if normalized['lines'] else 60), normalized)
            while len(self.entries) > self.limit:
                self.entries.popitem(last=False)
        return normalized
