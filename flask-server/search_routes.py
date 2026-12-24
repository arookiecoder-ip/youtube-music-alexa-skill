"""Armed playback retrieval, music search and clearing playback."""

from flask import jsonify
from flask import request
import collections
import re
import time


def register_search_routes(app, runtime):
    @app.route("/armed_play/", methods=["GET"])
    def armed_play():
        """Called by the Alexa skill after the user triggers an app-selection play.
        Returns the video id the web remote armed for this device, then clears it.
        API-key protected (the skill sends ?key=); not a session endpoint.

        The skill calls this without a serial (it can't map its Alexa deviceId to
        the AlexaPy serial), so we return the most-recently-armed play.

        With ``?peek=1`` the arm is returned without consuming it. The skill's
        resume path uses peek to self-correct when its persisted session is stale:
        peeking (instead of consuming) guarantees a resume can never steal the arm
        of an in-flight fresh play or seek."""
        serial = request.args.get("serial") or None
        if (request.args.get("peek") or "") == "1":
            return jsonify(runtime._peek_armed_payload(serial,
                include_resume_stream=request.args.get('include_resume_stream') == '1'))
        return jsonify(runtime._consume_armed_payload(serial, include_stream=request.args.get('include_stream') == '1'))

    @app.route("/alexa/search/", methods=["GET"])
    def alexa_search():
        """Categorized search results for the web remote's filter tabs."""
        import unicodedata

        query = " ".join(unicodedata.normalize("NFKC", request.args.get("q") or "").split())
        if not query:
            return runtime.error_response('missing required parameter "q"', 400)

        def _last_thumbnail(item):
            thumbs = item.get('thumbnails') or []
            return thumbs[-1].get('url', '') if thumbs else ''

        def _is_playlist_or_radio(item):
            """True for YT Music playlist/radio browse ids, never album ids.

            Search occasionally labels stations such as ``VLRD...`` as albums.
            They are browse wrappers around playlist/radio ids (``RD...``), while
            ``get_album`` accepts only ``MPRE...`` ids.  Classify by identifier so
            the client opens/plays the collection through the playlist path.

            Every genuine album carries an ``OLAK...`` companion playlist id, so
            ``OLAK`` must never count as a playlist signal on its own — otherwise
            all real albums are moved out of the albums tab.
            """
            browse_id = str(item.get('browseId') or '')
            playlist_id = str(item.get('playlistId') or '')
            # Canonical album ids are the only ones get_album() accepts.
            if browse_id.startswith('MPRE'):
                return False
            return (browse_id.startswith(('VL', 'RD', 'PL')) or
                    playlist_id.startswith(('PL', 'RD', 'VL', 'LM')))

        def _collect_songs(raw_groups):
            results, seen = [], set()
            for tracks in raw_groups:
                if isinstance(tracks, BaseException) or not tracks:
                    continue
                for track in tracks:
                    video_id = track.get('videoId')
                    if not runtime._valid_video_id(video_id) or video_id in seen:
                        continue
                    seen.add(video_id)
                    results.append({
                        'title': track.get('title') or '',
                        'artist': " and ".join(a.get('name') or '' for a in track.get('artists') or []),
                        # Keep the structured credits so the client can link each
                        # artist directly instead of re-splitting the joined
                        # string (a single band whose name contains "&" or
                        # " and " — "Simon & Garfunkel" — must stay one link).
                        # Clean the entries so "- Topic" uploader channels don't
                        # surface as separate clickable artists.
                        'artists': runtime._artist_entries_from_item(track),
                        'video_id': video_id,
                        'resultType': track.get('resultType') or 'song',
                        'videoType': track.get('videoType') or '',
                        'thumbnail': _last_thumbnail(track),
                        'duration_ms': runtime.Supporting.duration_ms(track),
                        'channelId': (track.get('artists') or [{}])[0].get('id', ''),
                        'album_id': (track.get('album') or {}).get('id') or (track.get('album') or {}).get('browseId') or '',
                    })
                    if len(results) >= 50:
                        break
                if len(results) >= 50:
                    break
            return results

        def _collect_artists(raw):
            results = []
            if isinstance(raw, BaseException) or not raw:
                return results
            for item in raw:
                results.append({
                    'name': item.get('artist') or '',
                    'thumbnail': _last_thumbnail(item),
                    'browse_id': item.get('browseId') or '',
                })
                if len(results) >= 50:
                    break
            return results

        def _collect_albums(raw):
            results = []
            if isinstance(raw, BaseException) or not raw:
                return results
            for item in raw:
                results.append({
                    'title': item.get('title') or '',
                    'artist': item.get('artist') or '',
                    'year': item.get('year') or '',
                    'thumbnail': _last_thumbnail(item),
                    'browse_id': item.get('browseId') or '',
                    'playlist_id': item.get('playlistId') or '',
                })
                if len(results) >= 50:
                    break
            return results

        def _collect_playlists(raw):
            results = []
            if isinstance(raw, BaseException) or not raw:
                return results
            for item in raw:
                results.append({
                    'title': item.get('title') or '',
                    'track_count': item.get('itemCount') or '',
                    'owner': item.get('author') or '',
                    'thumbnail': _last_thumbnail(item),
                    'browse_id': item.get('browseId') or '',
                })
                if len(results) >= 50:
                    break
            return results

        def _categorize(raw):
            """Split one mixed search response into the existing API shape.

            The previous implementation launched six upstream searches and waited
            for every category. One throttled/hung request therefore blanked the
            whole Search page. YT Music's unfiltered response already carries
            resultType, so one request is enough for every current tab.
            """
            raw = raw if not isinstance(raw, BaseException) and raw else []
            by_type = collections.defaultdict(list)
            for item in raw:
                by_type[item.get('resultType') or ''].append(item)
            album_items = by_type['album']
            radio_items = [item for item in album_items if _is_playlist_or_radio(item)]
            return {
                'songs': _collect_songs([by_type['song'], by_type['video']]),
                'artists': _collect_artists(by_type['artist']),
                'albums': _collect_albums([item for item in album_items
                                           if not _is_playlist_or_radio(item)]),
                'playlists': _collect_playlists(by_type['playlist'] + radio_items),
            }

        def _has_results(results):
            return any(results[category] for category in ('songs', 'artists', 'albums', 'playlists'))

        def _words(value):
            value = unicodedata.normalize('NFKC', str(value or '')).casefold()
            return ''.join(char if char.isalnum() or unicodedata.category(char).startswith('M')
                           else ' ' for char in value).split()

        def _title_words(value):
            # Drop distribution credits while keeping recording labels such as
            # "live", "cover" and "remix", which can describe a different track.
            pattern = r'\s*[\[(]\s*(?:from\s+[^)\]]+|official\s+(?:music\s+)?(?:video|audio)|lyric(?:s|\s+video)?)[)\]]\s*$'
            title = re.sub(pattern, '', str(value or ''), flags=re.I)
            return _words(title)

        query_tokens = _words(query)
        query_terms = set(query_tokens) - {'by'}
        query_key = ''.join(query_tokens)

        def _relevance(item):
            title = item.get('title') or item.get('name')
            title_tokens = _title_words(title)
            title_key = ''.join(title_tokens)
            credits = [credit.get('name') for credit in item.get('artists') or [] if isinstance(credit, dict)]
            if isinstance(item.get('artist'), str):
                credits.append(item['artist'])
            credit_tokens = [_words(credit) for credit in credits if credit]
            artist_keys = {''.join(artist) for artist in credit_tokens if artist}
            title_artist = any(query_key in (title_key + artist, title_key + 'by' + artist,
                                            artist + title_key) for artist in artist_keys)
            # A title-and-artist match outranks a cover with only the title.
            exact = 3 if title_key and title_artist else 2 if title_key and title_key == query_key else 0
            raw_title = _words(title)
            title_terms = set(title_tokens)
            all_terms = set(raw_title)
            for artist in credit_tokens:
                all_terms.update(artist)
            return exact, len(query_terms & all_terms), len(query_terms & title_terms)

        def _activity_signals():
            """Use only existing, account-scoped signals without provider calls."""
            if not runtime._logged_in() or runtime._jam_guest():
                return set(), set()
            identity = runtime._current_identity()
            cutoff = time.time() - 86400
            with runtime._listen_pushed_lock:
                recent = {video for (account, video), played in runtime._listen_pushed.items()
                          if account == identity and played > cutoff}
            liked = runtime._liked_cache(identity).snapshot()
            for video, value, _ in runtime._local_library().rows('like'):
                if value.get('rating') == 'LIKE':
                    liked.add(video)
                else:
                    liked.discard(video)
            return liked, recent

        ytmusic = runtime.YTMusic()

        # ytmusicapi uses requests without a default timeout. Bound this private
        # per-request client so a slow YouTube response cannot occupy the Search
        # page (and a server worker) indefinitely.
        original_request = ytmusic._session.request

        def _request_with_timeout(method, url, **kwargs):
            kwargs.setdefault('timeout', (5, 10))
            return original_request(method, url, **kwargs)

        ytmusic._session.request = _request_with_timeout

        # First try with spelling correction (ignore_spelling=False) so typos
        # like "dhdadak" get auto-corrected to "dhadak" by YouTube Music.
        try:
            all_raw = ytmusic.search(
                query=query, filter=None,
                ignore_spelling=False, limit=40)
        except Exception as exc:
            runtime.logger.warning('[alexa/search] corrected search failed for %r: %s', query, exc)
            all_raw = []
        results = _categorize(all_raw)

        # If spelling-corrected search found nothing, retry with exact spelling
        # in case the user intentionally typed an unusual query.
        if not _has_results(results):
            try:
                all_raw = ytmusic.search(
                    query=query, filter=None,
                    ignore_spelling=True, limit=40)
            except Exception as exc:
                runtime.logger.warning('[alexa/search] exact search failed for %r: %s', query, exc)
                all_raw = []
            results = _categorize(all_raw)

        # Mixed search may return only artists/albums or music videos. Fetch the
        # audio category only when it is absent; keep successful mixed results if
        # this optional request fails rather than blanking the Search page.
        named_query = re.search(r'\s+by\s+', query, flags=re.I)
        missing_named_track = named_query and not any(_relevance(item)[0] >= 2 for item in results['songs'])
        if (not any(item.get('resultType') == 'song' for item in all_raw) or missing_named_track or
                any(item.get('category') == 'Top result' and item.get('resultType') in ('video', 'playlist') for item in all_raw)):
            try:
                audio_query = re.sub(r'\s+by\s+', ' ', query, count=1, flags=re.I) if missing_named_track else query
                audio_raw = ytmusic.search(query=audio_query, filter='songs',
                                          ignore_spelling=False, limit=40) or []
                results['songs'] = _collect_songs([audio_raw, all_raw])
            except Exception as exc:
                runtime.logger.warning('[alexa/search] audio fallback failed: %s', exc)

        if not _has_results(results) and not all_raw:
            return runtime.error_response('no results found', 404)

        def _clean_all_item(item):
            artists = item.get('artists') or []
            artist_name = item.get('artist') or item.get('name') or (
                artists[0].get('name') if artists else ''
            )
            cleaned = {
                'category': item.get('category'),
                'resultType': item.get('resultType'),
                'title': item.get('title') or (artist_name if item.get('resultType') == 'artist' else ''),
                'videoId': item.get('videoId') or '',
                'browseId': item.get('browseId') or '',
                'playlistId': item.get('playlistId') or '',
                'thumbnail': _last_thumbnail(item),
                'artists': artists,
                'artist': item.get('artist') or '',
                'duration': item.get('duration') or '',
                'views': item.get('views') or '',
                'subscribers': item.get('subscribers') or '',
            }
            # Radio/station search hits may claim resultType=album even though
            # their VLRD... browse id is a playlist wrapper.  This was sending
            # clicks and the hero Play button to /api/album/VLRD..., which fails
            # because that API rightly requires an MPRE album id.
            if cleaned['resultType'] == 'album' and _is_playlist_or_radio(item):
                cleaned['resultType'] = 'playlist'
                cleaned['playlistId'] = cleaned['playlistId'] or cleaned['browseId']
            # For Top result artist, the channel ID is sometimes tucked inside the artists array
            if cleaned['resultType'] == 'artist' and cleaned['category'] == 'Top result' and not cleaned['browseId'] and cleaned['artists']:
                cleaned['browseId'] = cleaned['artists'][0].get('id') or ''
            return cleaned

        results['all'] = [_clean_all_item(item) for item in all_raw]
        # Only transfer missing credits between results with the same recording ID.
        songs_by_video = {song['video_id']: song for song in results['songs']}
        for item in results['all']:
            if item.get('resultType') not in ('song', 'video') or item.get('artist') or item.get('artists'):
                continue
            match = songs_by_video.get(item.get('videoId'))
            if match:
                item['artist'] = match.get('artist') or ''
                item['channelId'] = match.get('channelId') or ''

        try:
            liked, recent = _activity_signals()
        except Exception:
            liked, recent = set(), set()
            runtime.logger.debug('Search preferences unavailable', exc_info=True)

        def _rank(item):
            video = item.get('video_id') or item.get('videoId')
            return (*_relevance(item), video in liked, video in recent,
                    item.get('resultType') == 'song')

        for category in ('songs', 'artists', 'albums', 'playlists'):
            results[category].sort(key=_rank, reverse=True)

        # Promote a clear title-and-artist match over the upstream hero. Keep the
        # mixed result layout intact for artist searches and ambiguous queries.
        if results['songs']:
            best = results['songs'][0]
            mixed = results['all']
            if _relevance(best)[0] == 3 and (not mixed or _rank(best) > _rank(mixed[0])):
                video = best['video_id']
                hero = next((item for item in mixed if item.get('videoId') == video), None)
                hero = {
                    **(hero or {'resultType': best['resultType'], 'title': best['title'],
                                'videoId': video, 'thumbnail': best['thumbnail'],
                                'artist': best['artist'], 'artists': best['artists']}),
                    'category': 'Top result',
                }
                results['all'] = [hero, *(item for item in mixed if item.get('videoId') != video)]
        response = jsonify(results)
        response.headers['Cache-Control'] = 'private, no-store'
        return response


    @app.route("/alexa/clear/", methods=["POST"])
    def alexa_clear():
        """Web remote 'clear all': stop playback on the device and wipe the
        server-side now-playing state and queue. The local state is cleared even
        if the stop command fails (e.g. device offline), so the UI always resets;
        any stop error is reported alongside ok."""
        body = request.get_json(silent=True) or {}
        serial = body.get("serial")
        stop_error = None
        if serial:
            try:
                stop_error = runtime.alexa_remote.remote.command(serial, 'stop')
            except runtime.alexa_remote.AlexaUnreachable as e:
                stop_error = str(e)
        with runtime._np_lock:
            runtime._now_playing.update({
                'playing': False, 'title': '', 'artist': '', 'artists': [], 'thumbnail': '',
                'video_id': '', 'queue': [], 'queue_index': -1,
                'duration_ms': 0, 'position_ms': 0, 'started_at': 0.0,
                'playback_confirmed': False, 'playback_error': None,
                'updated_at': time.time(),
            })
        runtime._notify_sse()
        return jsonify({'ok': True, 'stop_error': stop_error})
