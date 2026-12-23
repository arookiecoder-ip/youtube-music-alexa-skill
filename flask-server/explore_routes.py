"""Explore, mood categories and type-ahead search suggestions."""
import asyncio
import logging

from flask import jsonify, request
import home_feed

logger = logging.getLogger(__name__)


def register_explore_routes(app, *, catalog_client, signed_in_client):
    @app.route("/api/explore/", methods=["GET"])
    async def api_get_explore():
        try:
            # Keep Explore separate from Home.  get_home contains account-specific
            # shelves such as Liked Music and Listen again; those belong on Home,
            # not in the public discovery browser.
            ytm = signed_in_client()
            explore = await asyncio.to_thread(ytm.get_explore)
            return jsonify(explore or {})
        except Exception as e:
            message = str(e)
            if "invalid argument" in message.lower():
                logger.warning("YouTube Explore request failed: %s", message)
            return jsonify({'error': str(e)}), 500

    @app.route("/api/explore/moods/", methods=["GET"])
    async def api_get_explore_moods():
        """Return the playlists behind a YouTube Music mood or genre category."""
        params = (request.args.get('params') or '').strip()
        title = (request.args.get('title') or '').strip()[:100]
        if not params:
            return jsonify({'error': 'A mood or genre is required.'}), 400
        try:
            # Each concurrent provider operation needs its own thread-local session.
            def call(method, *args):
                return getattr(signed_in_client(), method)(*args)

            featured_playlists, community_playlists, songs, albums = await asyncio.gather(
                asyncio.to_thread(call, 'get_mood_playlists', params),
                asyncio.to_thread(call, 'search', f'{title or "music"} music', 'playlists', None, 24),
                asyncio.to_thread(call, 'search', f'{title or "music"} music', 'songs', None, 15),
                asyncio.to_thread(call, 'search', f'{title or "music"} music', 'albums', None, 12),
                return_exceptions=True,
            )
            if isinstance(featured_playlists, Exception):
                # YouTube occasionally serves a renderer that older ytmusicapi
                # releases cannot parse (for example musicTwoRowItemRenderer).
                # Do not make the entire mood page unavailable: a focused playlist
                # search is a useful, stable fallback for that category.
                logger.warning("Mood playlist parser failed; using search fallback: %s", featured_playlists)
                try:
                    featured_playlists = await asyncio.to_thread(
                        call, 'search', f'{title or "music"} music', 'playlists', None, 24
                    )
                except Exception as playlist_search_error:
                    logger.warning("Mood playlist fallback failed: %s", playlist_search_error)
                    featured_playlists = []
            if isinstance(community_playlists, Exception):
                logger.warning("Mood community playlist lookup failed: %s", community_playlists)
                community_playlists = []
            if isinstance(songs, Exception):
                logger.warning("Mood song lookup failed: %s", songs)
                songs = []
            if isinstance(albums, Exception):
                logger.warning("Mood album lookup failed: %s", albums)
                albums = []
            # Normalize discovery playlists to the same public card schema used by
            # Home and the Library.  The client can now use one playlist route and
            # preload path regardless of whether a playlist came from the library,
            # Home, search, or a mood category.
            normalized_featured_playlists = [
                normalized for normalized in (home_feed.normalize_playlist(item) for item in (featured_playlists or []))
                if normalized
            ]
            featured_ids = {
                playlist.get('playlistId') or playlist.get('id') or playlist.get('browseId')
                for playlist in normalized_featured_playlists
            }
            normalized_community_playlists = [
                normalized for normalized in (home_feed.normalize_playlist(item) for item in (community_playlists or []))
                if normalized and (normalized.get('playlistId') or normalized.get('id') or normalized.get('browseId')) not in featured_ids
            ]
            return jsonify({
                # Keep playlists for older clients while the UI moves to the
                # explicit shelves below.
                'playlists': normalized_featured_playlists,
                'featured_playlists': normalized_featured_playlists,
                'community_playlists': normalized_community_playlists,
                'songs': songs or [],
                'albums': albums or [],
            })
        except Exception as e:
            logger.warning("Explore mood lookup failed: %s", e)
            return jsonify({'error': str(e)}), 500

    @app.route("/alexa/suggest/", methods=["GET"])
    async def alexa_suggest():
        """Return YouTube Music search suggestions for the remote's search bar.
        Client-side JS can't call YT Music directly (CORS / no public key), so we
        proxy get_search_suggestions() here."""
        query = (request.args.get("q") or "").strip()
        if not query:
            return jsonify({'suggestions': []})
        try:
            # Never use the host's authenticated YouTube Music session for a
            # guest's suggestions.
            ytmusic = catalog_client()
            raw = await asyncio.to_thread(ytmusic.get_search_suggestions, query)
        except Exception as e:
            logger.error("[alexa/suggest] failed: %s", e)
            return jsonify({'suggestions': []})
        # get_search_suggestions returns a list of strings (or dicts with 'text'
        # when detailed=True). Normalise to plain strings, keep the top few.
        suggestions = []
        for item in raw or []:
            if isinstance(item, str):
                suggestions.append(item)
            elif isinstance(item, dict) and item.get("text"):
                suggestions.append(item["text"])
            if len(suggestions) >= 8:
                break
        return jsonify({'suggestions': suggestions})
