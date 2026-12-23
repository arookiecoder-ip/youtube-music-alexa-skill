"""Album details, track-to-album resolution and artwork fallback."""
import asyncio
import logging

from flask import jsonify
from catalog_errors import _detail_id_has_known_shape, _is_auth_error, _is_missing_entity
from track_metadata import _artist_credit_from_list

logger = logging.getLogger(__name__)


def _normalize_olak_album(playlist_info, browse_id):
    """Shape a get_playlist() response into the album response the browser
    renderer expects.

    YouTube Music album share links carry the album's underlying playlist id
    (OLAK5uy_*), which ytmusicapi's get_album() rejects ("must start with
    MPRE"). Loading it through get_playlist() works, so normalize that payload
    to the same { title, artist, channelId, year, thumbnail, description,
    tracks } contract the MPREb path produces.
    """
    info = playlist_info or {}
    raw_tracks = list(info.get('tracks') or [])
    thumbs = list(info.get('thumbnails') or [])
    thumbnail = thumbs[-1].get('url', '') if thumbs else ''
    author = info.get('author') or {}
    artist_name = author.get('name') or ''
    channel_id = author.get('id') or ''
    tracks = []
    for t in raw_tracks:
        vid = t.get('videoId') or ''
        if not vid:
            continue
        t_artists = t.get('artists') or []
        # Same credit handling as the MPREb album path so multi-artist
        # tracks render identically on both album id families.
        t_artist = _artist_credit_from_list(t_artists, fallback=artist_name)
        if not artist_name and t_artists:
            artist_name = t_artists[0].get('name') or ''
        if not channel_id and t_artists:
            channel_id = t_artists[0].get('id') or ''
        t_thumbs = t.get('thumbnails') or thumbs
        t_thumb = t_thumbs[-1].get('url', '') if t_thumbs else thumbnail
        tracks.append({
            'videoId': vid,
            'video_id': vid,
            'title': t.get('title') or '',
            'artist': t_artist,
            'artists': t_artists,
            'thumbnail': t_thumb,
            'duration': t.get('duration') or '',
            'duration_seconds': t.get('duration_seconds') or 0,
        })
    return {
        'browseId': browse_id,
        'title': info.get('title') or '',
        'artist': artist_name,
        'artists': [{'id': channel_id, 'name': artist_name}] if artist_name else [],
        'channelId': channel_id,
        'year': str(info.get('year') or ''),
        'thumbnail': thumbnail or (tracks[0].get('thumbnail') if tracks else ''),
        'description': info.get('description') or '',
        'tracks': tracks,
        'olak': True,
    }


def _album_provider_error_response(error, browse_id, log_label):
    """Classify an upstream failure while loading an album.

    Used by the OLAK path, which loads through get_playlist(), so the
    missing-entity needles are the playlist phrasings (an OLAK id that is
    not a real album surfaces the same "not a playlist" messages). Auth
    must be classified before missing so the SPA gate triggers, never a 404
    fallback loop.
    """
    if _is_auth_error(error):
        return jsonify({'error': {
            'code': 'unauthorized',
            'message': 'YouTube Music authentication required.',
        }}), 401
    if _is_missing_entity(error, (
            'invalid argument', 'invalid id', 'http 400', 'status code 400',
            'http 404', 'status code 404', 'unable to find',
            'no content returned',
            'playlist not found', 'playlist does not exist',
            'no such playlist',
            'cannot find playlist', 'not a valid playlist',
            'unsupported playlist')):
        return jsonify({'error': {
            'code': 'not_found',
            'message': 'Album not found.',
        }}), 404
    logger.error('[api/album/%s] %s: %s', browse_id, log_label, error)
    return jsonify({'error': {
        'code': 'bad_gateway',
        'message': 'Album provider unavailable.',
    }}), 502


def register_album_routes(app, *, catalog_client, anonymous_client, valid_video_id):
    @app.route("/api/album/resolve/<video_id>", methods=["GET"])
    async def api_resolve_track_album(video_id):
        """Resolve a track's album browse ID when a shelf omitted album data."""
        video_id = (video_id or '').strip()
        if not valid_video_id(video_id):
            return jsonify({'error': 'invalid videoId'}), 400

        def resolve(client):
            watch = client.get_watch_playlist(videoId=video_id, limit=25) or {}
            tracks = watch.get('tracks') or []
            track = next((t for t in tracks if t.get('videoId') == video_id), None)
            if track is None and tracks:
                track = tracks[0]
            watch_artists = (track or {}).get('artists') or []
            watch_artist = {
                'artist_id': (watch_artists[0].get('id') or watch_artists[0].get('browseId') or '') if watch_artists else '',
                'artist': watch_artists[0].get('name') or '' if watch_artists else '',
            }
            album = (track or {}).get('album') or {}
            album_id = album.get('id') or album.get('browseId') or ''
            if album_id:
                return {
                    'album_id': album_id,
                    'album': album.get('name') or '',
                    'artists': watch_artists,
                    **watch_artist,
                }

            # Some watch responses omit album context. Search the catalog using
            # the canonical title/author, then require the same video ID.
            song = client.get_song(video_id) or {}
            details = song.get('videoDetails') or {}
            fallback_artist = watch_artist
            if not fallback_artist['artist'] and details.get('author'):
                fallback_artist = {'artist_id': '', 'artist': details['author']}
            query = ' '.join(filter(None, (details.get('title'), details.get('author')))).strip()
            if not query:
                return fallback_artist if fallback_artist['artist'] else None
            results = client.search(query, filter='songs', ignore_spelling=True) or []
            match = next((item for item in results if item.get('videoId') == video_id), None)
            if not match:
                return fallback_artist if fallback_artist['artist'] else None
            album = match.get('album') or {}
            album_id = album.get('id') or album.get('browseId') or ''
            if not album_id:
                artists = match.get('artists') or []
                return {
                    'artists': artists,
                    'artist_id': (artists[0].get('id') or artists[0].get('browseId') or '') if artists else fallback_artist['artist_id'],
                    'artist': artists[0].get('name') or '' if artists else fallback_artist['artist'],
                }
            artists = match.get('artists') or []
            return {
                'album_id': album_id,
                'album': album.get('name') or '',
                'artists': artists,
                'artist_id': (artists[0].get('id') or artists[0].get('browseId') or '') if artists else '',
                'artist': artists[0].get('name') or '' if artists else '',
            }

        for create_client in (catalog_client, anonymous_client):
            try:
                client = create_client()
                resolved = await asyncio.to_thread(resolve, client)
                if resolved:
                    return jsonify(resolved)
            except Exception as exc:
                logger.warning('[api/album/resolve/%s] lookup failed: %s', video_id, exc)
        return jsonify({'error': 'album unavailable'}), 404

    @app.route("/api/track/<video_id>/artwork", methods=["GET"])
    async def api_get_track_artwork(video_id):
        """Return the highest-quality artwork currently available for a track.

        The player initially receives the fast shelf thumbnail. It calls this
        endpoint only after detecting that the decoded rendition is too small for
        the expanded artwork view.
        """
        video_id = (video_id or '').strip()
        if not valid_video_id(video_id):
            return jsonify({'error': 'invalid videoId'}), 400

        # These standard renditions are available independently of the catalog
        # lookup. Keep them as a guaranteed fallback when ytmusicapi is slow or
        # temporarily unable to return video metadata. Ordered deliberately:
        # maxresdefault is the 16:9 video banner (square album art floating on a
        # blurred canvas), which when cover-cropped into the wide hero band leaves
        # that canvas visible as color blend on the left/right edges. It is kept
        # only as a last resort, after the 4:3 renditions.
        direct_urls = [
            'https://i.ytimg.com/vi/{}/{}.jpg'.format(video_id, rendition)
            for rendition in ('sddefault', 'hqdefault', 'maxresdefault')
        ]

        def _url_dims(url):
            # Parse width/height out of a ytimg URL. Catalog URLs carry them as
            # `=w<W>-h<H>-...` (or `-w<W>-h<H>-`); direct i.ytimg URLs carry them
            # in the rendition name. Fall back to (0, 0) when unknown.
            import re as _re
            m = _re.search(r'(?:=|-)w(\d+)(?:-h(\d+))?', url)
            if m:
                return (int(m.group(1)), int(m.group(2) or 0))
            for rend, w, h in (('maxresdefault', 1280, 720), ('sddefault', 640, 480),
                               ('hqdefault', 480, 360), ('mqdefault', 320, 180),
                               ('default', 120, 90)):
                if rend in url:
                    return (w, h)
            return (0, 0)

        def _shape_key(url):
            """Classify an artwork URL by aspect: 0 = square, 1 = 4:3-ish,
            2 = 16:9 video banner. The hero band is molded as a wide, short
            rectangle; only square (or near-square) album art stretches across it
            edge-to-edge without the banner canvas bleeding at the sides."""
            width, height = _url_dims(url)
            if width and height:
                ratio = width / float(height)
                if ratio <= 1.15:
                    return 0
                if ratio <= 1.45:
                    return 1
                return 2
            # Unknown geometry: prefer URLs that look like catalog square crops.
            if '.googleusercontent.com' in url or 'lh3.googleusercontent.com' in url or 'yt3.googleusercontent.com' in url:
                return 0
            return 2

        def find_artwork(client):
            song = client.get_song(video_id) or {}
            thumbs = ((song.get('videoDetails') or {}).get('thumbnail') or {}).get('thumbnails') or []
            candidates = [thumb for thumb in thumbs if isinstance(thumb, dict) and thumb.get('url')]
            if not candidates:
                return None

            def quality(thumb):
                url = thumb.get('url', '')
                width = int(thumb.get('width') or 0)
                height = int(thumb.get('height') or 0)
                if not width:
                    width, height = _url_dims(url)
                # Square album art wins even when a 16:9 banner is bigger in raw
                # pixels — the banner canvas is what paints the edge blend.
                shape = _shape_key(url)
                return (10 - shape, width * height, width, height)

            ranked = sorted(candidates, key=quality, reverse=True)
            urls = []
            for thumb in ranked:
                url = thumb['url']
                if url not in urls:
                    urls.append(url)

            # Some videos expose only a small rendition through the API even
            # though YouTube still serves a larger standard video thumbnail.
            # Add those URLs as fallbacks; the browser will verify which one
            # actually exists before painting it. The 16:9 banner goes last.
            catalog_direct_urls = [
                'https://i.ytimg.com/vi/{}/{}.jpg'.format(video_id, rendition)
                for rendition in ('sddefault', 'hqdefault', 'maxresdefault')
            ]
            return {'urls': [url for url in urls if url not in catalog_direct_urls]
                    + [url for url in catalog_direct_urls if url not in urls]}

        for create_client in (catalog_client, anonymous_client):
            try:
                client = create_client()
                artwork = await asyncio.to_thread(find_artwork, client)
                if artwork:
                    return jsonify({
                        'thumbnail': artwork['urls'][0],
                        'thumbnails': artwork['urls'],
                    })
            except Exception as exc:
                logger.warning('[api/track/%s/artwork] lookup failed: %s', video_id, exc)
        # Let the browser test the direct renditions even when the catalog lookup
        # failed. It will skip unavailable/low-resolution candidates itself.
        return jsonify({'thumbnail': direct_urls[0], 'thumbnails': direct_urls})

    @app.route("/api/album/<browse_id>", methods=["GET"])
    async def api_get_album(browse_id):
        """Fetch album details by browseId (e.g. MPREb_...).
        Returns a normalized dict the album.js render() function understands:
          { title, artist, channelId, year, thumbnail, description, tracks }
        Each track has: { videoId, title, artist, thumbnail, duration, duration_seconds }
        """
        browse_id = (browse_id or '').strip()
        if not browse_id:
            return jsonify({'error': 'invalid browseId'}), 400
        if not _detail_id_has_known_shape('album', browse_id):
            return jsonify({'error': {
                'code': 'not_found',
                'message': 'Album not found.',
            }}), 404
        # OLAK ids are the album playlist ids that YouTube Music album share
        # links carry. ytmusicapi's get_album() only accepts MPREb_* browse ids
        # ("Invalid album browseId provided, must start with MPRE"), so load the
        # album through get_playlist() and normalize the payload to the album
        # shape the browser renderer expects. Wrong OLAK ids fall through the
        # playlist classifier to a clean 404 instead of a 502 toast.
        if browse_id.upper().startswith('OLAK'):
            try:
                yt = catalog_client()
                raw_pl = await asyncio.to_thread(yt.get_playlist, browse_id, 100)
            except Exception as e:
                message = str(e)
                if "invalid argument" in message.lower():
                    logger.warning("YouTube OLAK album browse unavailable; retrying anonymously: %s", message)
                    try:
                        raw_pl = await asyncio.to_thread(anonymous_client().get_playlist, browse_id, 100)
                    except Exception as fallback_e:
                        return _album_provider_error_response(fallback_e, browse_id, 'OLAK playlist load failed')
                else:
                    return _album_provider_error_response(e, browse_id, 'OLAK playlist load failed')
            return jsonify(_normalize_olak_album(raw_pl, browse_id))
        try:
            yt = catalog_client()
            raw = await asyncio.to_thread(yt.get_album, browse_id)
        except Exception as e:
            message = str(e)
            lowered = message.lower()
            if "invalid argument" in lowered:
                logger.warning("YouTube album browse unavailable; retrying anonymously: %s", message)
                try:
                    raw = await asyncio.to_thread(anonymous_client().get_album, browse_id)
                except Exception as fallback_e:
                    fallback_message = str(fallback_e)
                    fallback_lowered = fallback_message.lower()
                    logger.error('[api/album/%s] anonymous fallback failed: %s', browse_id, fallback_message)
                    if _is_auth_error(fallback_e):
                        return jsonify({'error': {
                            'code': 'unauthorized',
                            'message': 'YouTube Music authentication required.',
                        }}), 401
                    if _is_missing_entity(fallback_e, (
                            'invalid argument', 'invalid id', 'http 400',
                            'status code 400', 'http 404', 'status code 404',
                            'unable to find', 'no content returned',
                            'album not found', 'no such album',
                            'album does not exist', 'cannot find album',
                            'not a valid album')):
                        return jsonify({'error': {
                            'code': 'not_found',
                            'message': 'Album not found.',
                        }}), 404
                    return jsonify({'error': {
                        'code': 'bad_gateway',
                        'message': 'Album provider unavailable.',
                    }}), 502
            else:
                logger.error('[api/album/%s] failed: %s', browse_id, e)
                if _is_auth_error(e):
                    return jsonify({'error': {
                        'code': 'unauthorized',
                        'message': 'YouTube Music authentication required.',
                    }}), 401
                if _is_missing_entity(e, (
                        'invalid id', 'http 400', 'status code 400',
                        'http 404', 'status code 404',
                        'unable to find', 'no content returned',
                        'album not found', 'no such album', 'album does not exist',
                        'cannot find album', 'not a valid album')):
                    return jsonify({'error': {
                        'code': 'not_found',
                        'message': 'Album not found.',
                    }}), 404
                return jsonify({'error': {
                    'code': 'bad_gateway',
                    'message': 'Album provider unavailable.',
                }}), 502

        # Normalise artist info
        raw_artists = raw.get('artists') or []
        artist_name = (raw_artists[0].get('name') or '') if raw_artists else ''
        channel_id = (raw_artists[0].get('id') or '') if raw_artists else ''

        # Normalise thumbnail
        thumbs = raw.get('thumbnails') or []
        thumbnail = thumbs[-1].get('url', '') if thumbs else ''

        # Normalise tracks
        tracks = []
        for t in (raw.get('tracks') or []):
            vid = t.get('videoId') or ''
            if not vid:
                continue
            t_artists = t.get('artists') or []
            t_artist = _artist_credit_from_list(t_artists, fallback=artist_name)
            t_thumbs = t.get('thumbnails') or thumbs
            t_thumb = t_thumbs[-1].get('url', '') if t_thumbs else thumbnail
            tracks.append({
                'videoId': vid,
                'video_id': vid,
                'title': t.get('title') or '',
                'artist': t_artist,
                'artists': t_artists,
                'thumbnail': t_thumb,
                'duration': t.get('duration') or '',
                'duration_seconds': t.get('duration_seconds') or 0,
            })

        return jsonify({
            'browseId': browse_id,
            'title': raw.get('title') or '',
            'artist': artist_name,
            'channelId': channel_id,
            'year': str(raw.get('year') or ''),
            'thumbnail': thumbnail,
            'description': raw.get('description') or '',
            'tracks': tracks,
        })
