"""Library browsing, artist subscriptions and playlist editing."""

from catalog_errors import _detail_id_has_known_shape, _is_auth_error, _is_missing_entity
from flask import jsonify
from flask import request
import asyncio


def register_library_routes(app, runtime):
    @app.route("/api/library/", methods=["GET"])
    async def api_get_library():
        from ytmusicapi.auth.types import AuthType
        yt = runtime._get_ytmusic_home()
        if yt.auth_type == AuthType.UNAUTHORIZED:
            return jsonify({'playlists': [{'playlistId': 'LM', 'title': 'Liked Music'}] + runtime._local_library().get_library_playlists(), 'albums': []})
        runtime._sync_local_library(runtime._current_identity())
        try:
            playlists = await asyncio.to_thread(yt.get_library_playlists, 100)
            staged = runtime._local_library().get_library_playlists()
            pending_remote = {p.get('remote_id') for p in staged if p.get('remote_id')}
            playlists = [p for p in playlists or [] if p.get('playlistId') not in pending_remote]
            account = await asyncio.to_thread(yt.get_account_info)
            account_name = str((account or {}).get('accountName') or '').strip().casefold()
            for playlist in playlists or []:
                playlist_id = str(playlist.get('playlistId') or '').strip()
                author = playlist.get('author') or {}
                if isinstance(author, list):
                    author_names = {
                        str(item.get('name') or '').strip().casefold()
                        for item in author
                        if isinstance(item, dict)
                    }
                elif isinstance(author, dict):
                    author_names = {str(author.get('name') or '').strip().casefold()}
                else:
                    author_names = {str(author).strip().casefold()}
                # YouTube's writable user playlists use PL ids and are authored by
                # the active account. Auto playlists, Recaps, Liked Music, podcast
                # queues, and saved playlists owned by other channels stay hidden.
                playlist['editable'] = bool(
                    playlist_id.startswith('PL')
                    and account_name
                    and account_name in author_names
                )
            # Saved albums belong to the authenticated account, just like playlists.
            # Keep playlists usable if this optional browse surface is unavailable.
            try:
                albums = await asyncio.to_thread(yt.get_library_albums, 100)
            except Exception as album_error:
                runtime.logger.warning("YouTube saved albums unavailable: %s", album_error)
                albums = []
            return jsonify({"playlists": (playlists or []) + staged, "albums": albums or []})
        except Exception as e:
            # Browser-header auth may reject some browse endpoints; show LM fallback.
            message = str(e)
            if "invalid argument" in message.lower():
                runtime.logger.warning("YouTube library browse unavailable; showing Liked Music fallback: %s", message)
                return jsonify({
                    "playlists": [{
                        "playlistId": "LM",
                        "title": "Liked Music",
                        "description": "Your liked songs",
                    }],
                    "partial": True,
                })
            return jsonify({'error': str(e)}), 500

    def _normalize_youtube_artist_subscriptions(raw_artists):
        """Convert ytmusicapi subscription records to the UI's stable shape."""
        normalized = []
        seen = set()
        for artist in raw_artists or []:
            if not isinstance(artist, dict):
                continue
            channel_id = str(artist.get('browseId') or artist.get('channelId') or '').strip()
            name = str(artist.get('artist') or artist.get('name') or
                        artist.get('title') or '').strip()
            thumbnails = artist.get('thumbnails') or []
            thumbnail = thumbnails[-1].get('url', '') if thumbnails and isinstance(thumbnails[-1], dict) else ''
            identity = channel_id or name.casefold()
            if identity and identity not in seen:
                seen.add(identity)
                normalized.append({
                    'channel_id': channel_id,
                    'name': name,
                    'thumbnail': thumbnail,
                    'source': 'youtube_music',
                })
        return normalized

    def _youtube_subscription_error(error, method_name):
        """Return a safe, actionable response for an upstream subscription error."""
        if runtime.is_authentication_error(error):
            return jsonify({'error': {
                'code': 'youtube_auth_required',
                'message': 'Connect YouTube Music before changing artist subscriptions.',
            }}), 403
        runtime.logger.warning('YouTube Music %s failed: %s', method_name, error,
                       exc_info=True)
        return jsonify({'error': {
            'code': 'youtube_subscription_failed',
            'message': 'YouTube Music could not update the artist subscription. Try again.',
        }}), 502

    @app.route("/api/subscribed_artists/", methods=["GET", "POST", "DELETE"])
    async def api_subscribed_artists():
        """Read and mutate artist subscriptions in YouTube Music only."""
        runtime._ensure_db()

        from ytmusicapi.auth.types import AuthType
        if request.method == 'GET' and runtime._get_ytmusic_home().auth_type == AuthType.UNAUTHORIZED:
            return jsonify({'artists': [], 'youtube_count': 0})

        if request.method == 'GET':
            method_name = 'get_library_subscriptions'

            def fetch_subscriptions():
                yt = runtime._get_ytmusic_home()
                method = getattr(yt, method_name, None)
                if not callable(method):
                    raise LookupError(method_name)
                return _normalize_youtube_artist_subscriptions(
                    method(500, 'recently_added')
                )

            try:
                artists = await asyncio.to_thread(
                    runtime._with_youtube_auth_renewal, fetch_subscriptions
                )
            except LookupError as error:
                runtime.logger.warning('Configured ytmusicapi lacks %s', error)
                return jsonify({'error': {
                    'code': 'subscription_controls_unavailable',
                    'message': 'This server cannot read YouTube Music subscriptions.',
                }}), 502
            except Exception as error:
                return _youtube_subscription_error(error, method_name)
            return jsonify({'artists': artists, 'youtube_count': len(artists)})

        body = request.get_json(silent=True) or {}
        # DELETE request bodies are not reliably preserved by every proxy, so keep
        # accepting the identifier in the query string as well.
        channel_id = str(request.args.get('channel_id') or
                         body.get('channel_id') or body.get('id') or '').strip()
        if not channel_id:
            return jsonify({'error': 'channel_id is required'}), 400

        # ytmusicapi exposes both mutations as batch operations. In particular,
        # current releases provide subscribe_artists([id]), not subscribe_artist(id).
        method_name = ('subscribe_artists' if request.method == 'POST'
                       else 'unsubscribe_artists')
        expected_subscribed = request.method == 'POST'

        def mutate_subscription():
            yt = runtime._get_ytmusic_home()
            method = getattr(yt, method_name, None)
            if not callable(method):
                raise LookupError(method_name)
            # Both current mutation methods are batch operations. A completed call
            # means YouTube accepted the mutation; its library read can lag behind
            # that write for several seconds.
            return method([channel_id])

        try:
            await asyncio.to_thread(
                runtime._with_youtube_auth_renewal, mutate_subscription
            )
        except LookupError as error:
            runtime.logger.warning('Configured ytmusicapi lacks %s', error)
            return jsonify({'error': {
                'code': 'subscription_controls_unavailable',
                'message': 'This server cannot control YouTube Music subscriptions.',
            }}), 502
        except Exception as error:
            return _youtube_subscription_error(error, method_name)

        # Read-after-write is useful when YouTube has propagated the change, but it
        # is not a valid failure signal: get_library_subscriptions is eventually
        # consistent. Return the confirmed snapshot when available, otherwise
        # explicitly tell the client that the accepted mutation is still settling.
        response = {
            'subscribed': expected_subscribed,
            'pending_confirmation': True,
        }
        try:
            def fetch_after_mutation():
                yt = runtime._get_ytmusic_home()
                method = getattr(yt, 'get_library_subscriptions', None)
                if not callable(method):
                    raise LookupError('get_library_subscriptions')
                return _normalize_youtube_artist_subscriptions(
                    method(500, 'recently_added')
                )

            artists = await asyncio.to_thread(
                runtime._with_youtube_auth_renewal, fetch_after_mutation
            )
            present = any(a.get('channel_id') == channel_id for a in artists)
            if present == expected_subscribed:
                response.update({
                    'artists': artists,
                    'youtube_count': len(artists),
                    'pending_confirmation': False,
                })
        except Exception as error:
            runtime.logger.info('YouTube subscription accepted; confirmation read pending for %s: %s',
                        channel_id, error)
        return jsonify(response), 202 if response['pending_confirmation'] else 200

    @app.route("/api/library/playlists/", methods=["POST"])
    async def api_create_library_playlist():
        from ytmusicapi.auth.types import AuthType
        yt = runtime._get_ytmusic_home()
        if yt.auth_type == AuthType.UNAUTHORIZED:
            yt = runtime._local_library()
        body = request.get_json(silent=True) or {}
        name = (body.get("name") or "").strip()
        description = (body.get("description") or "").strip()
        if not name:
            return jsonify({'error': 'Name required'}), 400
        try:
            pl_id = await asyncio.to_thread(yt.create_playlist, name, description)
            return jsonify({"id": pl_id, "name": name, "description": description, "status": "created"})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route("/api/library/playlists/<pl_id>/tracks", methods=["POST"])
    async def api_add_library_playlist_track(pl_id):
        """Add one catalog track to a user's YouTube Music playlist."""
        from ytmusicapi.auth.types import AuthType
        yt = runtime._get_ytmusic_home()
        if yt.auth_type == AuthType.UNAUTHORIZED or pl_id.startswith('local_'):
            yt = runtime._local_library()

        pl_id = (pl_id or '').strip()
        body = request.get_json(silent=True) or {}
        video_id = str(body.get('video_id') or body.get('videoId') or '').strip()
        if not pl_id:
            return jsonify({'error': 'invalid playlist id'}), 400
        if pl_id.upper() == 'LM':
            return jsonify({'error': 'Use Like to add songs to Liked Music'}), 400
        if not runtime._valid_video_id(video_id):
            return jsonify({'error': 'invalid videoId'}), 400

        try:
            result = await asyncio.to_thread(
                yt.add_playlist_items,
                pl_id,
                [video_id],
                duplicates=False,
                **({'metadata': body} if isinstance(yt, runtime.LocalLibrary) else {}),
            )
            return jsonify({
                'playlist_id': pl_id,
                'video_id': video_id,
                'status': 'added',
                'result': result,
            })
        except Exception as e:
            runtime.logger.error('[api/library/playlists/%s/tracks] failed: %s', pl_id, e)
            return jsonify({'error': str(e)}), 500


    @app.route("/api/library/playlists/<pl_id>", methods=["GET"])
    async def api_get_library_playlist(pl_id):
        from ytmusicapi.auth.types import AuthType
        pl_id = (pl_id or '').strip()
        if not pl_id:
            return jsonify({'error': 'invalid playlist id'}), 400
        if pl_id.startswith('local_') or (pl_id.upper() == 'LM' and not runtime._has_own_youtube_session(runtime._current_identity())):
            if runtime._jam_guest():
                return runtime.error_response('This library is private.', 403)
            local = runtime._local_library()
            try:
                info = local.get_liked_songs(None) if pl_id.upper() == 'LM' else local.get_playlist(pl_id, None)
                from playlist_paging import playlist_page_request
                limit, offset = playlist_page_request(request.args)
                tracks = info.get('tracks', [])
                return jsonify(dict(info, title=info.get('title', 'Liked Music'), trackCount=len(tracks),
                                    tracks=tracks[offset:offset+limit], next_offset=offset+min(limit, max(0,len(tracks)-offset)),
                                    has_more=offset+limit<len(tracks)))
            except ValueError:
                return runtime.error_response('Playlist not found or invalid page.', 404)
        if not _detail_id_has_known_shape('playlist', pl_id):
            return jsonify({'error': {
                'code': 'not_a_playlist',
                'message': 'Playlist not found.',
            }}), 404
        # Search/home browse responses wrap public playlists and radio stations
        # as VLPL... / VLRD.... ytmusicapi accepts the canonical PL... / RD...
        # id instead. Keep this conversion at the API boundary so direct detail
        # links work as well as the Play button.
        if pl_id.startswith('VL') and pl_id[2:].startswith(('PL', 'RD', 'OLAK', 'LM')):
            pl_id = pl_id[2:]
        if runtime._jam_guest() and pl_id.upper() == 'LM':
            return jsonify({'error': 'Liked Music is private to the host account.'}), 403
        try:
            yt = runtime._catalog_client()
            from playlist_paging import playlist_page_request
            try:
                page_limit, page_offset = playlist_page_request(request.args)
            except (TypeError, ValueError):
                return jsonify({'error': 'Invalid playlist page parameters.'}), 400

            def page_response(info):
                """Return one browser page plus an explicit continuation signal."""
                result = dict(info or {})
                all_tracks = list(result.get('tracks') or [])
                fetched_count = len(all_tracks)
                reported_count = result.get('trackCount') or result.get('track_count') or 0
                try:
                    total = max(fetched_count, int(reported_count))
                except (TypeError, ValueError):
                    total = fetched_count
                result['tracks'] = all_tracks[page_offset:page_offset + page_limit]
                result['trackCount'] = total
                next_offset = page_offset + len(result['tracks'])
                result['next_offset'] = next_offset
                result['has_more'] = next_offset < fetched_count if request.args.get('playback') == '1' else (next_offset < fetched_count or next_offset < total)
                return result

            # 'LM' is the special Liked Music virtual playlist — requires auth.
            if pl_id.upper() == 'LM':
                if yt.auth_type == AuthType.UNAUTHORIZED:
                    return jsonify({'error': 'YouTube Music authentication required. Please visit /setup/'}), 403
                try:
                    # Fetch only enough of the continuation chain for this page;
                    # later scrolls extend the prefix as needed.
                    fetch_limit = None if request.args.get('playback') == '1' else page_offset + page_limit + 1
                    raw = await asyncio.to_thread(yt.get_liked_songs, fetch_limit)
                except Exception as liked_error:
                    if "invalid argument" in str(liked_error).lower():
                        runtime.logger.warning("YouTube Liked Music browse unavailable: %s", liked_error)
                        return jsonify({
                            'title': 'Liked Music',
                            'trackCount': 0,
                            'tracks': [],
                            'partial': True,
                            'message': 'YouTube does not expose Liked Music with current auth.',
                        })
                    raise
                tracks = []
                for t in (raw.get('tracks') or []):
                    video_id = t.get('videoId') or ''
                    if not video_id:
                        continue
                    tracks.append({
                        'videoId': video_id,
                        'title': t.get('title') or '',
                        'artists': t.get('artists') or [],
                        'thumbnails': t.get('thumbnails') or [],
                        'duration': t.get('duration') or '',
                        'duration_seconds': t.get('duration_seconds') or 0,
                    })
                return jsonify(page_response({
                    'title': raw.get('title') or 'Liked Music',
                    'trackCount': raw.get('trackCount') or len(tracks),
                    'tracks': tracks,
                }))
            try:
                fetch_limit = None if request.args.get('playback') == '1' else page_offset + page_limit + 1
                info = await asyncio.to_thread(yt.get_playlist, pl_id, fetch_limit)
            except Exception as browse_err:
                if "invalid argument" in str(browse_err).lower():
                    runtime.logger.warning("YouTube playlist browse unavailable; retrying anonymously: %s", browse_err)
                    try:
                        info = await asyncio.to_thread(runtime.YTMusic().get_playlist, pl_id, fetch_limit)
                        return jsonify(page_response(info))
                    except Exception:
                        info = await asyncio.to_thread(runtime.YTMusic().get_watch_playlist, playlistId=pl_id)
                        if 'title' not in info:
                            info['title'] = 'Curated Mix'
                        return jsonify(page_response(info))
                info = await asyncio.to_thread(yt.get_watch_playlist, playlistId=pl_id)
                if 'title' not in info:
                    info['title'] = 'Curated Mix'
            return jsonify(page_response(info))
        except Exception as e:
            # ytmusicapi surfaces a handful of phrases for ids that aren't a
            # playable playlist — most commonly an album browse_id (MPREb_xxx)
            # mis-routed from the search / explore shelves. Map matched phrases
            # to a clean JSON 404 so the SPA's 404-fallback can route the call
            # to /api/playlists/<id> (or to /api/album/<id> client-side).
            # AUTH-SHAPED FIRST. A ytmusicapi message like "401 Unauthorized" can
            # substring-match an *unrelated* playlist-not-found needle (e.g. if
            # ytmusicapi adds "playlist" to its auth error wording in the future).
            # Mapping it to 404 instead of 401 would send the SPA into its
            # 404-fallback loop (it would re-issue forever) instead of triggering
            # its auth gate. Catch auth-shape messages before the not-found
            # classifier so this can never regress.
            # Phrasing check: '401' alone covers HTTP-status wrapping; the other
            # phrases are human-string variants ytmusicapi / httpx / urllib emit.
            # None of these substring-matches any not-found needle below, so
            # reordering does not regress the existing 404 cases.
            if _is_auth_error(e):
                runtime.logger.warning('[api/library/playlists/%s] upstream auth: %s',
                               pl_id, e)
                return jsonify({'error': {
                    'code': 'unauthorized',
                    'message': 'YouTube Music authentication required.',
                }}), 401
            # Not-found-shaped: ytmusicapi raising one of these phrases on a
            # playlist id means it really isn't a playlist (often it's actually
            # an album id like `MPREb_*` that someone mis-routed — see the
            # client-side guard in search.js). Map to JSON 404 with code
            # `not_a_playlist` so the SPA can route to /api/album/<id> instead
            # of looping.
            # Needle choice: 'http 400' is preferred over bare 'bad request' which
            # collides with unrelated validation errors elsewhere in the request
            # lifecycle. The other phrasings are extracted from ytmusicapi's
            # observed wording across its httpx wrapper, urllib, and parsed JSON
            # error fallbacks.
            if _is_missing_entity(e, (
                    'invalid argument', 'invalid id',
                    'playlist not found', 'playlist does not exist',
                    'no such playlist', 'http 400',
                    'no content returned',
                    'cannot find playlist', 'not a valid playlist',
                    'unsupported playlist')):
                runtime.logger.info('[api/library/playlists/%s] upstream miss: %s',
                            pl_id, e)
                return jsonify({'error': {
                    'code': 'not_a_playlist',
                    'message': f'{pl_id!r} is not a playable playlist id.',
                }}), 404
            # Default: NEVER leak str(e) to the client. ytmusicapi phrasing
            # changes over time and a stale needle list must not surface a
            # raw exception string in the browser console (also: leaks
            # internal class names like `YTMusicError`, internal request IDs,
            # etc.). Log full exception server-side; return a sanitised 502.
            # Include pl_id in the message (in quotes, so the response body is
            # bounded) so a user reporting a 502 to support can search their
            # server logs by the exact id that surfaced the error.
            runtime.logger.error('[api/library/playlists/%s] upstream error: %s',
                         pl_id, e)
            return jsonify({'error': {
                'code': 'bad_gateway',
                'message': f'ytmusicapi error for {pl_id!r} (see server logs).',
            }}), 502

    @app.route("/api/playlists/<pl_id>", methods=["GET"])
    async def api_get_public_playlist(pl_id):
        """Public/curated playlist compatibility endpoint.

        Older frontend preloaders use this path after the authenticated library
        lookup returns 404. Keep it as a thin alias of the same provider-backed
        loader so valid public playlists still open and genuine misses preserve
        the structured 404 response.
        """
        return await api_get_library_playlist(pl_id)

    @app.route("/api/library/playlists/<pl_id>", methods=["PATCH"])

    async def api_rename_library_playlist(pl_id):
        """Rename a library playlist."""
        from ytmusicapi.auth.types import AuthType
        yt = runtime._get_ytmusic_home()
        if yt.auth_type == AuthType.UNAUTHORIZED or pl_id.startswith('local_'):
            yt = runtime._local_library()
        pl_id = (pl_id or '').strip()
        if not pl_id:
            return jsonify({'error': 'invalid playlist id'}), 400
        body = request.get_json(silent=True) or {}
        title = (body.get('title') or '').strip()
        description = (body.get('description') or '').strip()
        if not title:
            return jsonify({'error': 'Name required'}), 400
        try:
            await asyncio.to_thread(yt.edit_playlist, pl_id, title=title, description=description or None)
            return jsonify({'id': pl_id, 'title': title, 'status': 'renamed'})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route("/api/library/playlists/<pl_id>", methods=["DELETE"])
    async def api_delete_library_playlist(pl_id):
        """Delete a library playlist."""
        from ytmusicapi.auth.types import AuthType
        yt = runtime._get_ytmusic_home()
        if yt.auth_type == AuthType.UNAUTHORIZED or pl_id.startswith('local_'):
            yt = runtime._local_library()
        pl_id = (pl_id or '').strip()
        if not pl_id:
            return jsonify({'error': 'invalid playlist id'}), 400
        try:
            await asyncio.to_thread(yt.delete_playlist, pl_id)
            return jsonify({'id': pl_id, 'status': 'deleted'})
        except Exception as e:
            return jsonify({'error': str(e)}), 500
