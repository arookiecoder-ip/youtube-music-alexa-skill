"""Artist resolution, profile, song lists and release paging."""
import asyncio
import difflib
import logging
import re
import threading
import time

from flask import jsonify, request
from catalog_errors import _detail_id_has_known_shape, _is_auth_error, _is_missing_entity
from track_metadata import _clean_artist_credit

logger = logging.getLogger(__name__)


# Mirror the client's artist-credit split (router.js ARTIST_SEP_RE) so a
# combined credit like "Shareh, Natasha Noornai, Jokhay, and superdupersultan"
# can be resolved artist-by-artist. The alternation order matters: ", and "
# must win over ", " or the word "and" stays glued to the following name.
_ARTIST_CREDIT_SEP = re.compile(
    r',\s+and\s+|,\s*|\s*&\s*|\s+and\s+|\s*·\s*|\s+(?:feat\.?|ft\.?|featuring)\s+',
    re.IGNORECASE)


def _first_artist_name(name):
    """Return the first artist in a possibly-combined credit string."""
    for part in _ARTIST_CREDIT_SEP.split(name or ''):
        if part and part.strip():
            return part.strip()
    return (name or '').strip()


# /api/artist/resolve/ results are cached by normalized name so repeated
# clicks on id-less artist credits do not re-run an upstream search every time.
_artist_resolve_cache = {}
_artist_resolve_cache_lock = threading.Lock()
_ARTIST_RESOLVE_CACHE_TTL = 60 * 60  # 1 hour


def _best_artist_match(name, results):
    """Pick the artist result that matches ``name`` with confidence.

    The unfiltered search behind /alexa/search/ often returns a malformed
    first entry and omits the queried artist, so resolving a credit through
    it can land on an unrelated artist page. A filtered 'artists' search is
    reliable: prefer an exact case-insensitive name match, then a fuzzy-close
    top result (covers credit typos like "Noornai" vs the catalog's
    "Noorani"). Never fall back to an unrelated result -- a click should
    either reach the right artist page or fail honestly.
    """
    wanted = (name or '').strip().casefold()
    if not wanted:
        return None
    candidates = [r for r in (results or [])
                  if isinstance(r, dict) and (r.get('artist') or '').strip() and r.get('browseId')]
    exact = next((r for r in candidates
                  if r['artist'].strip().casefold() == wanted), None)
    if exact:
        return exact
    best, best_ratio = None, 0.0
    for r in candidates:
        candidate = r['artist'].strip().casefold()
        ratio = difflib.SequenceMatcher(None, wanted, candidate).ratio()
        if ratio > best_ratio:
            best, best_ratio = r, ratio
    if (best and best_ratio >= 0.9 and len(wanted) >= 5
            and len(best['artist'].strip()) >= 5):
        return best
    return None


def _normalize_artist_song_results(raw_songs, artist_name='', channel_id=''):
    """Normalize artist preview or full-playlist tracks for the web remote."""
    if isinstance(artist_name, dict):
        artist_name = artist_name.get('name') or ''
    elif not isinstance(artist_name, str):
        artist_name = str(artist_name or '')
    songs = []
    for song in raw_songs or []:
        video_id = song.get('videoId') or song.get('video_id') or ''
        if not video_id:
            continue
        raw_artists = song.get('artists') or []
        artists = [
            {
                'name': artist.get('name') or '',
                'id': artist.get('id') or artist.get('browseId') or '',
            }
            for artist in raw_artists
            if (isinstance(artist, dict) and
                _clean_artist_credit(artist.get('name')))
        ]
        credit = ', '.join(artist['name'] for artist in artists) or artist_name
        thumbnails = song.get('thumbnails') or []
        thumbnail = thumbnails[-1].get('url', '') if thumbnails else ''
        album = song.get('album') or {}
        songs.append({
            'video_id': video_id,
            'title': song.get('title') or '',
            'artist': credit,
            'artists': artists,
            'channelId': artists[0]['id'] if artists else channel_id,
            'thumbnail': thumbnail,
            'album': album,
            'duration': song.get('duration') or '',
            'duration_seconds': song.get('duration_seconds') or 0,
        })
    return songs


def register_releases(app, get_artist, catalog_client):
    @app.route("/api/artist/<channel_id>/releases", methods=["GET"])
    async def api_artist_releases(channel_id):
        """Return bounded pages of an artist's complete album/single collection."""
        if not _detail_id_has_known_shape('artist', channel_id):
            return jsonify({'error': 'Artist not found.'}), 404
        kind = request.args.get('kind', 'albums')
        if kind not in ('albums', 'singles', 'playlists', 'featured'):
            return jsonify({'error': 'Invalid release category.'}), 400
        try:
            offset = max(0, int(request.args.get('offset', 0)))
            limit = min(100, max(1, int(request.args.get('limit', 30))))
        except (TypeError, ValueError):
            return jsonify({'error': 'Invalid page.'}), 400
        try:
            # Use the same renderer/authentication fallbacks as the artist page.
            artist_response = await get_artist(channel_id)
            if isinstance(artist_response, tuple):
                return artist_response
            artist = artist_response.get_json().get('artist') or {}
            yt = catalog_client()
            section = artist.get(kind) or {}
            params = section.get('params')
            browse_id = section.get('browseId')
            if params and browse_id:
                from artist_releases import get_artist_releases
                releases = await asyncio.to_thread(get_artist_releases, yt, browse_id, params, offset + limit + 1)
            else:
                releases = section.get('results') or []
            page = releases[offset:offset + limit]
            next_offset = offset + len(page)
            return jsonify({'items': page, 'next_offset': next_offset,
                            'has_more': next_offset < len(releases)})
        except Exception as error:
            logger.warning('Artist releases unavailable for %s: %s', channel_id, error)
            return jsonify({'error': 'Artist releases temporarily unavailable. Please retry.'}), 502


def register_artist_routes(app, *, catalog_client, anonymous_client):
    @app.route("/api/artist/resolve/", methods=["GET"])
    async def api_resolve_artist():
        """Resolve one artist credit name to a channel id.

        Artist credits without a structured channel id (ytmusicapi returns the
        whole multi-artist byline as a single entry with id None for many
        tracks) are resolved on click. A filtered 'artists' search is far more
        reliable than the mixed /alexa/search/ response; _best_artist_match
        accepts only an exact or fuzzy-close match so the click can never land
        on an unrelated artist page.

        Note: the trailing slash is significant -- without it Werkzeug would
        match the /api/artist/<channel_id> converter with channel_id='resolve'
        and fall through to a 404. Keep callers on the slashed form.
        """
        name = _first_artist_name(request.args.get('name') or '')
        if not name:
            return jsonify({'error': 'missing required parameter "name"'}), 400
        cache_key = name.strip().casefold()
        with _artist_resolve_cache_lock:
            cached = _artist_resolve_cache.get(cache_key)
            if cached and cached[0] >= time.time():
                return jsonify({'name': cached[1][0], 'channel_id': cached[1][1]})
            if cached:
                _artist_resolve_cache.pop(cache_key, None)
        yt = catalog_client()
        try:
            results = await asyncio.to_thread(
                yt.search, query=name, filter='artists', limit=10)
        except Exception as exc:
            logger.warning('[api/artist/resolve] authed search failed for %r: %s', name, exc)
            try:
                results = await asyncio.to_thread(
                    anonymous_client().search, query=name, filter='artists', limit=10)
            except Exception as exc2:
                logger.warning('[api/artist/resolve] anonymous search failed for %r: %s', name, exc2)
                return jsonify({'error': {
                    'code': 'bad_gateway',
                    'message': 'Artist search unavailable.',
                }}), 502
        match = _best_artist_match(name, results)
        if not match:
            return jsonify({'error': {
                'code': 'not_found',
                'message': 'Artist not found.',
            }}), 404
        with _artist_resolve_cache_lock:
            if cache_key not in _artist_resolve_cache and len(_artist_resolve_cache) >= 512:
                oldest = min(_artist_resolve_cache,
                             key=lambda key: _artist_resolve_cache[key][0])
                _artist_resolve_cache.pop(oldest, None)
            _artist_resolve_cache[cache_key] = (
                time.time() + _ARTIST_RESOLVE_CACHE_TTL,
                (match['artist'], match['browseId']))
        return jsonify({'name': match['artist'], 'channel_id': match['browseId']})

    @app.route("/api/artist/<channel_id>/songs", methods=["GET"])
    async def api_get_artist_songs(channel_id):
        """Fetch the complete songs list referenced by get_artist().songs.browseId."""
        channel_id = (channel_id or '').strip()
        browse_id = (request.args.get('browse_id') or '').strip()
        if not channel_id:
            return jsonify({'error': 'invalid channelId'}), 400
        if not _detail_id_has_known_shape('artist', channel_id):
            return jsonify({'error': {
                'code': 'not_found',
                'message': 'Artist not found.',
            }}), 404
        if not re.fullmatch(r'[A-Za-z0-9_-]{3,200}', browse_id):
            return jsonify({'error': 'invalid songs browseId'}), 400

        last_error = None
        for create_client in (catalog_client, anonymous_client):
            try:
                client = create_client()
                playlist = await asyncio.to_thread(client.get_playlist, browse_id, None)
                songs = _normalize_artist_song_results(
                    (playlist or {}).get('tracks') or [],
                    (playlist or {}).get('author') or '',
                    channel_id,
                )
                return jsonify({
                    'browseId': browse_id,
                    'songs': songs,
                    'trackCount': (playlist or {}).get('trackCount') or len(songs),
                })
            except Exception as error:
                last_error = error
                logger.warning('[api/artist/%s/songs] playlist fetch failed: %s', channel_id, error)
        error_message = str(last_error or 'songs unavailable')
        lowered_error = error_message.lower()
        if _is_missing_entity(last_error, (
                'invalid argument', 'invalid id', 'invalid browse',
                'playlist not found', 'no such playlist',
                'playlist does not exist', 'no content returned',
                'cannot find playlist', 'not a valid playlist')):
            return jsonify({'error': {
                'code': 'not_found',
                'message': 'Artist songs not found.',
            }}), 404
        return jsonify({'error': {
            'code': 'bad_gateway',
            'message': 'Artist songs provider unavailable.',
        }}), 502

    @app.route("/api/artist/<channel_id>", methods=["GET"])
    async def api_get_artist(channel_id):
        """Fetch artist page by channelId (e.g. UCxxxxxxx).
        Returns a normalized dict the artist.js renderAll() function understands:
          { artist, topSongs, topSongsBrowseId, albums, singles, related }
        artist   → raw get_artist() dict (name, description, subscribers, thumbnails)
        topSongs → list of { video_id, title, artist, thumbnail }
        albums / singles → list of { browseId, title, year, thumbnail }
        related  → list of { browseId, title, subscribers, thumbnail }
        """
        channel_id = (channel_id or '').strip()
        if not channel_id:
            return jsonify({'error': 'invalid channelId'}), 400
        if not _detail_id_has_known_shape('artist', channel_id):
            return jsonify({'error': {
                'code': 'not_found',
                'message': 'Artist not found.',
            }}), 404
        def _artist_error_response(error):
            if _is_auth_error(error):
                return jsonify({'error': {
                    'code': 'unauthorized',
                    'message': 'YouTube Music authentication required.',
                }}), 401
            if _is_missing_entity(error, (
                    'invalid argument', 'invalid id', 'invalid browse',
                    'invalid channel', 'http 400', 'status code 400',
                    'http 404', 'status code 404',
                    'unable to find', 'no content returned',
                    'artist not found', 'channel not found', 'no such artist',
                    'artist does not exist', 'cannot find artist',
                    'not a valid artist')):
                return jsonify({'error': {
                    'code': 'not_found',
                    'message': 'Artist not found.',
                }}), 404
            return jsonify({'error': {
                'code': 'bad_gateway',
                'message': 'Artist provider unavailable.',
            }}), 502
        def parse_resilient_artist(source_client):
            """Adapt renderer variants that current ytmusicapi cannot parse.

            The library currently only parses musicImmersiveHeaderRenderer. Some
            artist pages now return musicVisualHeaderRenderer with identical page
            shelves, which otherwise raises KeyError and turns a valid page into
            an HTTP 500.
            """
            from copy import deepcopy
            from types import MethodType

            response = source_client._send_request('browse', {'browseId': channel_id})
            adapted = deepcopy(response)
            visual_header = (adapted.get('header') or {}).get('musicVisualHeaderRenderer')
            if visual_header:
                header = dict(visual_header)
                # ytmusicapi's old parser looks for thumbnail.musicThumbnailRenderer;
                # the visual header exposes the same data as foregroundThumbnail.
                if not header.get('thumbnail') and header.get('foregroundThumbnail'):
                    header['thumbnail'] = header['foregroundThumbnail']
                adapted.setdefault('header', {})['musicImmersiveHeaderRenderer'] = header

            def remove_unsupported_search_links(node):
                if isinstance(node, dict):
                    endpoint = node.get('navigationEndpoint')
                    # Artist descriptions/related shelves can contain hashtag runs
                    # with searchEndpoint only. Older ytmusicapi treats every link
                    # as a URL endpoint and raises KeyError. Plain text is safe.
                    if isinstance(endpoint, dict) and endpoint.get('searchEndpoint') and not endpoint.get('urlEndpoint'):
                        node.pop('navigationEndpoint', None)
                    for child in list(node.values()):
                        remove_unsupported_search_links(child)
                elif isinstance(node, list):
                    for child in node:
                        remove_unsupported_search_links(child)

            remove_unsupported_search_links(adapted)

            # Parse with a throwaway client so the shared authenticated client is
            # never monkey-patched while concurrent requests are in flight.
            parser_client = anonymous_client()
            parser_client._send_request = MethodType(
                lambda self, endpoint, body, *args, **kwargs: adapted,
                parser_client,
            )
            return parser_client.get_artist(channel_id)

        def minimal_artist_from_browse(source_client):
            """Return a usable artist shell when YouTube serves no music shelves.

            Some artist channels currently return just a ``Music`` tab with no
            ``content`` key.  That is a valid (but empty) YouTube Music page, yet
            ytmusicapi's get_artist() assumes at least one shelf is present and
            raises KeyError.  Keep the page navigable rather than translating that
            upstream layout quirk into a 500.
            """
            response = source_client._send_request('browse', {'browseId': channel_id}) or {}
            header = (response.get('header') or {}).get('musicImmersiveHeaderRenderer') or \
                (response.get('header') or {}).get('musicVisualHeaderRenderer') or {}

            def text(value):
                return ''.join(run.get('text', '') for run in (value or {}).get('runs', []))

            # ytmusicapi raises "Unable to find 'content'" for both a genuinely
            # empty artist page and an invalid channel. Only the former has a
            # usable artist header; do not turn an unknown channel into a fake
            # successful page whose later UI error becomes a toast.
            name = text(header.get('title'))
            if not name:
                raise LookupError('artist not found')

            subscription = (header.get('subscriptionButton') or {}).get('subscribeButtonRenderer') or {}
            name = name or channel_id
            thumbnails = ((header.get('thumbnail') or header.get('foregroundThumbnail') or {})
                          .get('musicThumbnailRenderer', {}).get('thumbnail', {}).get('thumbnails') or [])
            # Search supplies an avatar for channels whose bare browse header has
            # none (the exact response shape that caused this failure).
            canonical_channel_id = channel_id
            try:
                matches = source_client.search(name, filter='artists', limit=10) or []
                # An artist channel with an empty Music tab is commonly a duplicate
                # profile. Search ranks the canonical music profile first, so use
                # its exact-name match instead of preserving that empty channel.
                exact_matches = [item for item in matches
                                 if (item.get('artist') or '').casefold() == name.casefold()
                                 and item.get('browseId')]
                match = exact_matches[0] if exact_matches else next(
                    (item for item in matches if item.get('browseId') == channel_id), None)
                if match:
                    name = match.get('artist') or name
                    thumbnails = thumbnails or match.get('thumbnails') or []
                    canonical_channel_id = match.get('browseId') or channel_id
            except Exception as search_error:
                logger.info('[api/artist/%s] avatar search fallback failed: %s', channel_id, search_error)
            return {
                'name': name,
                'channelId': channel_id,
                'canonicalChannelId': canonical_channel_id,
                'description': text(header.get('description')),
                'subscribers': text(subscription.get('subscriberCountText')) or
                               text(subscription.get('longSubscriberCountText')),
                'thumbnails': thumbnails,
                'songs': {}, 'albums': {}, 'singles': {}, 'related': {},
            }

        try:
            yt = catalog_client()
            raw = await asyncio.to_thread(yt.get_artist, channel_id)
        except Exception as e:
            message = str(e)
            if 'musicImmersiveHeaderRenderer' in message or 'urlEndpoint' in message:
                logger.info('[api/artist/%s] adapting unsupported YouTube renderer', channel_id)
                try:
                    raw = await asyncio.to_thread(parse_resilient_artist, yt)
                except Exception as fallback_e:
                    logger.error('[api/artist/%s] renderer fallback failed: %s', channel_id, fallback_e)
                    return _artist_error_response(fallback_e)
            elif "invalid argument" in message.lower():
                logger.warning("YouTube artist browse unavailable; retrying anonymously: %s", message)
                try:
                    raw = await asyncio.to_thread(anonymous_client().get_artist, channel_id)
                except Exception as fallback_e:
                    logger.error('[api/artist/%s] anonymous fallback failed: %s', channel_id, fallback_e)
                    return _artist_error_response(fallback_e)
            elif "Unable to find 'content'" in message:
                logger.info('[api/artist/%s] browse page has no music shelves; using artist shell', channel_id)
                try:
                    raw = await asyncio.to_thread(minimal_artist_from_browse, yt)
                except Exception as fallback_e:
                    logger.error('[api/artist/%s] empty-shelf fallback failed: %s', channel_id, fallback_e)
                    return _artist_error_response(fallback_e)
            else:
                logger.error('[api/artist/%s] failed: %s', channel_id, e)
                return _artist_error_response(e)

        from artist_collections import get_artist_collections, collection_cards
        try:
            extra = await asyncio.to_thread(get_artist_collections, yt, channel_id)
            raw = {**raw, **extra}
        except Exception:
            # Optional shelves must not take down an otherwise usable artist page.
            logger.info('[api/artist/%s] optional playlist shelves unavailable', channel_id)

        artist_name = raw.get('name') or ''

        # ── Top songs ──
        songs_section = raw.get('songs') or {}
        # ytmusicapi documents browseId as the playlist ID for the complete list.
        # `params` is an internal browse continuation and cannot be sent to
        # get_playlist().
        top_songs_browse_id = songs_section.get('browseId') or ''
        top_songs = _normalize_artist_song_results(
            songs_section.get('results') or [], artist_name, channel_id)

        def _norm_releases(section):
            """Normalise an albums/singles section into a list of card dicts."""
            if not section:
                return []
            results = section.get('results') or []
            out = []
            for item in results:
                bid = item.get('browseId') or ''
                thumbs = item.get('thumbnails') or []
                thumb = thumbs[-1].get('url', '') if thumbs else ''
                out.append({
                    'browseId': bid,
                    'title': item.get('title') or '',
                    'year': str(item.get('year') or ''),
                    'thumbnail': thumb,
                })
            return out

        # ── Related artists ──
        related_section = raw.get('related') or {}
        related_results = related_section.get('results') or []
        related = []
        for r in related_results:
            bid = r.get('browseId') or ''
            thumbs = r.get('thumbnails') or []
            thumb = thumbs[-1].get('url', '') if thumbs else ''
            related.append({
                'browseId': bid,
                'title': r.get('title') or '',
                'subscribers': r.get('subscribers') or '',
                'thumbnail': thumb,
            })

        own_playlists = collection_cards(raw.get('playlists'))
        for playlist in own_playlists:
            if artist_name and not playlist.get('artists') and not playlist.get('artist'):
                playlist.update(artist=artist_name, artists=[{'name': artist_name, 'id': channel_id}])

        return jsonify({
            'artist': raw,
            'topSongs': top_songs,
            'topSongsBrowseId': top_songs_browse_id,
            'albums': _norm_releases(raw.get('albums')),
            'singles': _norm_releases(raw.get('singles')),
            'playlists': own_playlists,
            'featured': collection_cards(raw.get('featured')),
            'additionalShelves': raw.get('additionalShelves') or [],
            'related': related,
        })

    register_releases(app, api_get_artist, catalog_client)
