"""Catalog queries, ranking and media resolution for the active account."""

from flask import has_request_context
from flask import request
from urllib.parse import quote
import asyncio
import difflib
import os
import re
import subprocess
import threading
import time


def build_music_provider(runtime):
    # words marking an alternate rendition; results carrying one get pushed down
    # the ranking — but only when the user asked for a plain song. If the request
    # itself names any rendition ("mashup", "cover"...), no penalty applies, since
    # uploaders use these words loosely (a "mashup" may be titled "megamix").
    _MODIFIER_TOKENS = {'cover', 'covers', 'karaoke', 'remix', 'remixes', 'instrumental',
                        'acoustic', 'unplugged', 'live', 'lofi', 'slowed', 'reverb',
                        'mashup', 'megamix', 'medley', 'remake', 'parody', '8d',
                        'nightcore', 'tribute', 'reprise'}

    # promo material is never what someone wants to *listen* to; penalize hard
    _PROMO_TOKENS = {'teaser', 'trailer', 'promo', 'preview', 'snippet', 'announcement'}

    class Supporting:
        @staticmethod
        def duration_ms(track):
            """Best-effort duration extraction from ytmusicapi result shapes."""
            if not isinstance(track, dict):
                return 0
            for key in ('duration_seconds', 'lengthSeconds'):
                try:
                    seconds = int(track.get(key) or 0)
                except (TypeError, ValueError):
                    seconds = 0
                if seconds > 0:
                    return seconds * 1000
            # get_watch_playlist's radio tracks store it as "length" (e.g. "3:40")
            # instead of "duration".
            duration = track.get('duration') or track.get('length')
            if not isinstance(duration, str) or not duration.strip():
                return 0
            try:
                parts = [int(p) for p in duration.strip().split(':')]
            except ValueError:
                return 0
            seconds = 0
            for part in parts:
                seconds = seconds * 60 + part
            return seconds * 1000

        @staticmethod
        def query_variants(text):
            return [text]

        @staticmethod
        def tokens(text):
            return re.findall(r"[a-z0-9]+", text.lower().replace('&', ' and '))

        @staticmethod
        def match_score(query_variants, text):
            # 0..1: how much of what the user said appears in the result's
            # title/artist/album, with fuzzy per-token matching for near-misses
            result_tokens = set(Supporting.tokens(text))
            if not result_tokens:
                return 0.0
            best = 0.0
            for query in query_variants:
                # "by" is utterance glue ("play X by Y"), not part of any name
                query_tokens = [t for t in Supporting.tokens(query) if t != 'by']
                if not query_tokens:
                    continue
                hit = 0.0
                for token in query_tokens:
                    if token in result_tokens:
                        hit += 1
                    else:
                        close = difflib.get_close_matches(token, result_tokens, n=1, cutoff=0.8)
                        if close:
                            hit += difflib.SequenceMatcher(None, token, close[0]).ratio()
                best = max(best, hit / len(query_tokens))
            return best

        @staticmethod
        def result_text(track):
            parts = [track.get('title') or '']
            parts += [a.get('name') or '' for a in track.get('artists') or []]
            album = track.get('album')
            if isinstance(album, dict):
                parts.append(album.get('name') or '')
            return ' '.join(parts)

        @staticmethod
        def artist_text(track):
            return ' '.join(a.get('name') or '' for a in track.get('artists') or [])

        @staticmethod
        async def get_radiolist(song_name: str):
            ytmusic = runtime.YTMusic()
            # "song by artist": boost results actually by that artist
            artist_hint = None
            lowered = song_name.lower()
            if ' by ' in lowered:
                artist_hint = song_name[lowered.rindex(' by ') + 4:].strip()

            # Mashups, mixes, covers, and remixes often exist only as videos, so
            # always search both catalogs (and both number spellings) and pick the
            # candidate that best matches what the user actually said.
            variants = Supporting.query_variants(song_name)
            plan = [(query, search_filter) for query in variants for search_filter in ('songs', 'videos')]
            results = await asyncio.gather(
                *[asyncio.to_thread(ytmusic.search, query=query, filter=search_filter, ignore_spelling=True)
                  for query, search_filter in plan],
                return_exceptions=True)

            requested_tokens = set().union(*[set(Supporting.tokens(v)) for v in variants])
            candidates = []
            for (_query, search_filter), tracks in zip(plan, results):
                if isinstance(tracks, BaseException) or not tracks:
                    continue
                for rank, track in enumerate(tracks[:10]):
                    if not track.get('videoId'):
                        continue
                    track_text = Supporting.result_text(track)
                    score = Supporting.match_score(variants, track_text)
                    if artist_hint and Supporting.match_score([artist_hint], Supporting.artist_text(track)) >= 0.8:
                        score += 0.15
                    track_tokens = set(Supporting.tokens(track_text))
                    # push down renditions the user didn't ask for (karaoke, remix, live...)
                    if not (_MODIFIER_TOKENS & requested_tokens):
                        score -= 0.12 * len(_MODIFIER_TOKENS & track_tokens)
                    score -= 0.3 * len(_PROMO_TOKENS & (track_tokens - requested_tokens))
                    # prefer catalog songs over videos, and earlier results, on near-ties
                    if search_filter == 'songs':
                        score += 0.05
                    score -= rank * 0.005
                    candidates.append((score, track))
            if not candidates:
                return None
            top = max(candidates, key=lambda c: c[0])[1]

            video_id = top.get('videoId')
            if not video_id:
                return None

            # Seed track built straight from the search hit, no extra round-trip.
            # This is all the device needs to START playing; the rest of the radio
            # queue (tracks 2+) is fetched lazily by the skill after playback starts
            # (see /get_radio/), so the user doesn't wait through a second YT Music
            # call before audio begins.
            seed = {
                'title': top.get('title') or '',
                'artist': runtime._artist_credit_from_list(top.get('artists')),
                'artists': runtime._artist_entries_from_item(top),
                'video_id': video_id,
                'thumbnail': (top.get('thumbnails') or [None])[-1],
                'duration_ms': Supporting.duration_ms(top),
            }
            return [seed]

        @staticmethod
        async def get_charts_queue():
            """Genre-agnostic trending tracks. Used as the discovery half of
            recommendations, and as the sole source on a true cold start (no
            history yet). Country defaults to India so a cold start doesn't show a
            US Top-40 list; falls back to the global chart if 'IN' isn't supported
            by the installed ytmusicapi."""
            ytmusic = runtime._get_ytmusic()
            charts = None
            for country in (runtime.CHARTS_COUNTRY, 'ZZ'):
                try:
                    charts = await asyncio.to_thread(ytmusic.get_charts, country)
                    if charts:
                        break
                except Exception:
                    runtime.logger.exception("")
                    charts = None
            songs = ((charts or {}).get('songs') or {}).get('items', [])
            if not songs:
                return None
            return [
                {
                    'title': track.get('title', ''),
                    'artist': runtime._artist_credit_from_list(track.get('artists')),
                    'artists': runtime._artist_entries_from_item(track),
                    'video_id': track.get('videoId', ''),
                    'thumbnail': track['thumbnails'][-1] if track.get('thumbnails') else None,
                    'duration_ms': 0,
                }
                for track in songs
                if track.get('videoId')
            ]

        @staticmethod
        async def get_radio_queue(video_id: str):
            """Full radio/autoplay queue seeded from one video. Used by /get_radio/
            for lazy queue expansion once playback has already started."""
            if not runtime._valid_video_id(video_id):
                return None
            try:
                # Select the client inside the worker that uses its requests session.
                def fetch():
                    return runtime._get_ytmusic_radio().get_watch_playlist(videoId=video_id, radio=True, limit=50)
                radio_results = await asyncio.to_thread(fetch)
            except Exception:
                runtime.logger.exception("")
                return None
            songs = radio_results.get('tracks', []) if isinstance(radio_results, dict) else []
            if not isinstance(songs, list) or not songs:
                return None
            # Use .get() throughout: a single malformed track (missing title/etc.)
            # must not KeyError and take down the whole radio (which would push
            # recommendations onto the generic fallback).
            out = []
            seen = set()
            for track in songs:
                if not isinstance(track, dict):
                    continue
                vid = track.get("videoId")
                if not runtime._valid_video_id(vid) or vid in seen:
                    continue
                seen.add(vid)
                thumbnails = track.get('thumbnail') or track.get('thumbnails')
                thumbnail = thumbnails[-1] if isinstance(thumbnails, list) and thumbnails else thumbnails if isinstance(thumbnails, dict) else None
                out.append({
                    'title': track.get("title", ""),
                    'artist': runtime._artist_credit_from_list(track.get("artists")),
                    'artists': runtime._artist_entries_from_item(track),
                    'video_id': vid,
                    'thumbnail': thumbnail,
                    'duration_ms': Supporting.duration_ms(track),
                })
            return out or None

        @staticmethod
        async def get_artist(artist_name: str):
            ytmusic = runtime._get_ytmusic()
            search_results = await asyncio.to_thread(ytmusic.search, query=artist_name, filter='songs', ignore_spelling=True)
            if not search_results:
                return None

            # surface songs actually by the requested artist first (stable sort
            # keeps YouTube's relevance order within equal scores)
            variants = Supporting.query_variants(artist_name)
            search_results = sorted(
                search_results,
                key=lambda track: Supporting.match_score(variants, Supporting.artist_text(track)),
                reverse=True)

            return [
                {
                    'title': track["title"],
                    'artist': runtime._artist_credit_from_list(track.get("artists"), fallback=artist_name),
                    'video_id': track["videoId"],
                    'thumbnail': track['thumbnails'][-1] if track.get('thumbnails') else None,
                    'duration_ms': Supporting.duration_ms(track),
                }
                for track in search_results
            ]

        @staticmethod
        async def get_album(album_name: str):
            ytmusic = runtime.YTMusic()
            search_results = await asyncio.to_thread(ytmusic.search, query=album_name, filter='albums', ignore_spelling=True)
            if not search_results:
                return None

            # pick the album whose title/artist best matches the request, not
            # just whatever YouTube ranks first
            variants = Supporting.query_variants(album_name)
            scored = [(Supporting.match_score(variants, Supporting.result_text(album)), rank, album)
                      for rank, album in enumerate(search_results[:10]) if album.get('browseId')]
            if not scored:
                return None
            browse_id = max(scored, key=lambda s: (s[0], -s[1]))[2]['browseId']

            album_results = await asyncio.to_thread(ytmusic.get_album, browseId=browse_id)
            songs = album_results.get("tracks", [])
            if not songs:
                return None

            return [
                {
                    'title': track["title"],
                    'artist': runtime._artist_credit_from_list(track.get("artists")),
                    'video_id': track["videoId"],
                    'thumbnail': track['thumbnails'][-1] if track.get('thumbnails') else None,
                    'duration_ms': Supporting.duration_ms(track),
                }
                for track in songs
            ]

        @staticmethod
        async def get_playlist_tracks(playlist_id: str):
            """Normalized track list for a playlist id, or None if unreadable/empty.
            Unavailable tracks (no videoId) are dropped.
            The special virtual playlist id 'LM' maps to the user's Liked Music,
            which is not fetchable via get_playlist(); route it to get_liked_songs()."""
            playlist_id = (playlist_id or '').strip()
            if not playlist_id:
                return None

            cache_key = (runtime._current_identity(), playlist_id.upper() if playlist_id.upper() == 'LM' else playlist_id)
            now = time.time()
            with runtime._playlist_tracks_cache_lock:
                cached = runtime._playlist_tracks_cache.get(cache_key)
                runtime._operational.cache('playlist_tracks', bool(cached and cached[0] >= now), item=cache_key,
                                   reason='expired' if cached and cached[0] < now else 'lookup')
                if cached and cached[0] >= now:
                    return cached[1]
                if cached:
                    runtime._playlist_tracks_cache.pop(cache_key, None)
                pending = runtime._playlist_tracks_pending.get(cache_key)
                if pending is None:
                    pending = threading.Event()
                    runtime._playlist_tracks_pending[cache_key] = pending
                    owns_fetch = True
                else:
                    owns_fetch = False

            if not owns_fetch:
                # Never block the request's asyncio loop while another worker owns
                # the upstream call. The timeout is defensive: a failed/killed
                # worker must not strand every later request for this playlist.
                await asyncio.to_thread(pending.wait, 15)
                with runtime._playlist_tracks_cache_lock:
                    cached = runtime._playlist_tracks_cache.get(cache_key)
                    if cached and cached[0] >= time.time():
                        return cached[1]
                return None

            yt_home = runtime._get_ytmusic_home()
            if playlist_id.startswith('local_') or (playlist_id.upper() == 'LM' and not runtime._has_own_youtube_session(runtime._current_identity())):
                yt_home = runtime._local_library()
            try:
                try:
                    if cache_key[1] == 'LM':
                        search_results = await asyncio.to_thread(yt_home.get_liked_songs, 1000)
                    else:
                        # Home can return account-only collections such as the
                        # seasonal Recap. Use the same authenticated client that
                        # produced the card; an anonymous client receives a
                        # noindex response and cannot read its tracks.
                        ytmusic = yt_home
                        # limit=None: fetch every track. The default limit=100 would
                        # truncate large playlists and break continuation paging.
                        search_results = await asyncio.to_thread(
                            ytmusic.get_playlist, playlistId=playlist_id, limit=None)
                except Exception:
                    try:
                        # Curated playlists (RDAMPL, RDTMAK) are watch playlists.
                        search_results = await asyncio.to_thread(
                            yt_home.get_watch_playlist, playlistId=playlist_id)
                    except Exception:
                        runtime.logger.exception("get_playlist_tracks: playlist %s failed", playlist_id)
                        return None

                playlist_raw = (search_results or {}).get('tracks')
                if not playlist_raw:
                    return None
                playlist = [
                    {
                        'title': track.get("title") or '',
                        'artist': runtime._artist_credit_from_list(track.get("artists")),
                        'artists': runtime._artist_entries_from_item(track),
                        'video_id': track.get("videoId"),
                        'thumbnail': track['thumbnails'][-1] if track.get('thumbnails') else None,
                        'duration_ms': Supporting.duration_ms(track),
                    }
                    for track in playlist_raw
                    if runtime._valid_video_id(track.get("videoId"))
                ]
                result = playlist or None
                if result:
                    with runtime._playlist_tracks_cache_lock:
                        runtime._playlist_tracks_cache[cache_key] = (
                            time.time() + runtime._PLAYLIST_TRACKS_CACHE_TTL, result)
                        # Bound memory even if a client probes many playlist ids.
                        if len(runtime._playlist_tracks_cache) > 32:
                            oldest = min(runtime._playlist_tracks_cache,
                                         key=lambda key: runtime._playlist_tracks_cache[key][0])
                            if oldest != cache_key:
                                runtime._playlist_tracks_cache.pop(oldest, None)
                runtime.logger.info("get_playlist_tracks: playlist %s returned %d tracks",
                            playlist_id, len(playlist))
                return result
            finally:
                with runtime._playlist_tracks_cache_lock:
                    runtime._playlist_tracks_pending.pop(cache_key, None)
                pending.set()

        @staticmethod
        async def stream_playlist(playlist_id: str):
            playlist = await Supporting.get_playlist_tracks(playlist_id)
            if not playlist:
                return None
            stream = await Supporting.get_stream(playlist[0]['video_id'])
            if not stream:
                return None
            return {'song_info': {'metadata': playlist[0], 'stream': stream}, 'playlist': playlist}

        def get_ytdlp_clients():
            # Prefer the normal cookie-authenticated client. On hosts challenged by
            # YouTube this avoids a guaranteed failed cookie-free android_vr probe
            # before every download. Keep android_vr second because it can expose
            # AAC/M4A formats when the authenticated default manifest is image-only.
            # YTDLP_CLIENT_ORDER (comma-separated) allows order trials without a code
            # change, e.g. tv_simply first when the bgutil provider is verified.
            # Unknown names are dropped; a fully-invalid value falls back to the
            # default instead of yielding zero clients (universal 502s).
            configured = os.environ.get("YTDLP_CLIENT_ORDER")
            if configured is not None:
                known = {"default", "android_vr", "web", "tv", "tv_simply",
                         "web_embedded", "ios", "mweb", "tv_embedded"}
                ordered = []
                for name in (c.strip() for c in configured.split(",")):
                    if name in known and name not in ordered:
                        ordered.append(name)
                if ordered:
                    return ordered
                runtime.logger.warning("yt-dlp: ignoring invalid YTDLP_CLIENT_ORDER %r",
                               configured)
            return ["default", "android_vr", "web", "tv"]


        @staticmethod
        def ytdlp_client_uses_cookies(client: str):
            return client not in {"android_vr", "ios"}

        @staticmethod
        def get_ytdlp_cookies_file(identity=None):
            """The download credential for every identity: the shared server jar first.

            One jar for all accounts means one credential generation instead of a
            per-account session/handshake. An account's own jar is only a fallback
            when the server jar is missing or unusable (or the server fallback is
            switched off). The owner's legacy candidates stay behind that same
            fallback so an existing install keeps working without a server login."""
            identity = identity or runtime._current_identity()
            if identity == runtime._SERVER_IDENTITY:
                path = runtime._server_download_cookie_path()
                return path if runtime.download_cookies.is_usable(path) else None
            server = runtime._server_cookie_fallback()
            if server:
                return server
            user_id = runtime.account_user_id(identity)
            if user_id:
                path = runtime._download_cookie_path(identity)
                return path if runtime.download_cookies.is_usable(path) else None
            configured = (os.environ.get("YTDLP_COOKIES_FILE")
                          or os.environ.get("YTDLP_COOKIES"))
            server_dir = os.path.dirname(os.path.abspath(__file__))
            candidates = [
                str(runtime.download_cookies.saved_path()),
                configured,
                os.path.join(server_dir, "cookies.txt"),
                os.path.join(os.path.dirname(server_dir), "cookies.txt"),
                os.path.join(os.getcwd(), "cookies.txt"),
            ]
            # `os.path.isfile` is not enough: the compose bind mount guarantees an
            # empty cookies.txt, and picking it made every anonymous-looking resolve
            # shadow the refreshed server jar.
            return next(
                (path for path in candidates if runtime.download_cookies.is_usable(path)), None
            )

        @staticmethod
        def add_ytdlp_cookies(command):
            """Attach an exported cookie file, falling back to browser extraction.

            Docker uses YTDLP_COOKIES=/app/cookies.txt while older deployments use
            YTDLP_COOKIES_FILE. For local runs, also discover cookies.txt beside
            flask-server or in the repository root.
            """
            cookies_file = Supporting.get_ytdlp_cookies_file()
            if cookies_file:
                runtime.provider_commands.attach_cookies(command, cookies_file)
                return
            if browser := os.environ.get("YTDLP_BROWSER"):
                command.extend(["--cookies-from-browser", browser])

        @staticmethod
        def add_ytdlp_js_runtime(command):
            """Enable an installed JS runtime for YouTube's EJS challenges."""
            import shutil
            configured = (os.environ.get("YTDLP_JS_RUNTIME") or "").strip().lower()
            runtimes = [configured] if configured else ["deno", "node", "bun", "qjs"]
            for runtime in runtimes:
                if runtime and (runtime_path := shutil.which(runtime)):
                    command.extend(["--js-runtimes", f"{runtime}:{runtime_path}"])
                    return runtime
            return None

        @staticmethod
        def get_bgutil_pot_base_url():
            """Base URL of the bgutil-ytdlp-pot-provider HTTP server, if configured.

            Some PO-token failure modes (YouTube returning HTTP 403 / "GVS PO
            Token not provided" once formats are already listed) are fixed by
            supplying a valid PO token via this sidecar. Note this does NOT fix
            every "Video unavailable"/UNPLAYABLE case: YouTube's separate "bind
            GVS PO Token to video ID" experiment rejects the player API request
            itself before formats exist, for every non-browser client (including
            `web` with valid cookies) -- yt-dlp upstream has confirmed there is no
            token or extractor-arg workaround for that specific experiment
            (https://github.com/yt-dlp/yt-dlp/issues/16225, closed not-planned).
            bgutil-provider is a small sidecar (see docker-compose/README) that
            mints PO tokens; this env var points the `getpot_bgutil` yt-dlp
            plugin at it. Defaults to the container-name address used when the
            sidecar is reachable from ytmusic's network namespace (see the
            "bgutil-provider" service note in this project's deployment docs).
            """
            return (os.environ.get("YTDLP_BGUTIL_BASE_URL")
                    or "http://bgutil-provider:4416")

        @staticmethod
        def add_ytdlp_pot_provider(command):
            """Append a --extractor-args flag wiring the bgutil PO-token provider,
            unless explicitly disabled.

            This must be its own `--extractor-args youtubepot-bgutilhttp:...`
            flag, not merged into the `youtube:...` extractor-args string built
            alongside it: yt-dlp scopes `--extractor-args` per ie_key, and
            `youtubepot-bgutilhttp` is a distinct ie_key from `youtube`.

            Set YTDLP_BGUTIL_BASE_URL="" (empty) to opt out, e.g. for a local dev
            run with no sidecar; any other value (or leaving it unset, which uses
            the default above) enables it.
            """
            if os.environ.get("YTDLP_BGUTIL_BASE_URL") == "":
                return
            base_url = Supporting.get_bgutil_pot_base_url()
            command.extend(["--extractor-args", f"youtubepot-bgutilhttp:base_url={base_url}"])

        def resolve_direct_url(video_id: str):
            if not runtime._valid_video_id(video_id):
                return None

            clients = Supporting.get_ytdlp_clients()
            last_error = ""
            for client in clients:
                extractor_args = []
                if client != "default":
                    extractor_args.append(f"youtube:player_client={client}")
                    if po_token := os.environ.get("YTDLP_PO_TOKEN"):
                        extractor_args.append(f"youtube:po_token=mweb.gvs+{po_token}")
                command = ["yt-dlp", "--get-url", "--no-playlist", "--quiet", "-f", "ba",
                           "--remote-components", "ejs:github",
                           "--retries", "2", "--socket-timeout", "10"]
                Supporting.add_ytdlp_js_runtime(command)
                Supporting.add_ytdlp_pot_provider(command)
                if Supporting.ytdlp_client_uses_cookies(client):
                    Supporting.add_ytdlp_cookies(command)
                if extractor_args:
                    command.extend(["--extractor-args", ",".join(extractor_args)])
                command += ["--", video_id]
                try:
                    result = runtime.provider_commands.run(command, capture_output=True, text=True)
                except (subprocess.TimeoutExpired, OSError):
                    continue
                if result.returncode == 0:
                    return result.stdout.strip()
                last_error = result.stderr.strip()

            runtime.logger.error("yt-dlp get-url failed: %s", last_error)
            return None

        def probe_metadata(video_id: str):
            """Best-effort title/artist/thumbnail/duration via yt-dlp, for videos
            ytmusicapi doesn't know (arbitrary YouTube links aren't in the YT Music
            catalog, so get_song returns nothing). Returns a metadata dict or None.
            "--" ends option parsing so an id can never be read as a flag."""
            if not runtime._valid_video_id(video_id):
                return None
            # Tab-separated so a title containing the delimiter can't split fields.
            fmt = "%(title)s\t%(uploader)s\t%(thumbnail)s\t%(duration)s"
            clients = Supporting.get_ytdlp_clients()
            for client in clients:
                extractor_args = []
                if client != "default":
                    extractor_args.append(f"youtube:player_client={client}")
                    if po_token := os.environ.get("YTDLP_PO_TOKEN"):
                        extractor_args.append(f"youtube:po_token=mweb.gvs+{po_token}")
                command = ["yt-dlp", "--no-playlist", "--quiet", "--no-warnings",
                           "--remote-components", "ejs:github",
                           "--print", fmt]
                Supporting.add_ytdlp_js_runtime(command)
                Supporting.add_ytdlp_pot_provider(command)
                if Supporting.ytdlp_client_uses_cookies(client):
                    Supporting.add_ytdlp_cookies(command)
                if extractor_args:
                    command.extend(["--extractor-args", ",".join(extractor_args)])
                command += ["--", video_id]
                try:
                    result = runtime.provider_commands.run(command, capture_output=True, text=True, timeout=25)
                    if result.returncode == 0:
                        break
                except (subprocess.SubprocessError, OSError):
                    pass
            else:
                return None
            parts = (result.stdout.strip().split('\t') + ['', '', '', ''])[:4]
            title, uploader, thumbnail, duration = parts
            if not title or title == 'NA':
                return None
            if uploader == 'NA':
                uploader = ''
            if uploader.endswith(' - Topic'):
                uploader = uploader[:-len(' - Topic')]
            try:
                duration_ms = int(float(duration)) * 1000
            except (TypeError, ValueError):
                duration_ms = 0
            return {
                'title': title,
                'artist': uploader,
                'video_id': video_id,
                'thumbnail': runtime._thumbnail_metadata(thumbnail if thumbnail != 'NA' else None),
                'duration_ms': duration_ms,
            }





        def ytdlp_download_command(video_id: str, output, client: str = "default",
                                    retries: int = 2, socket_timeout: int = 10):
            """Build a yt-dlp command for either cached or streaming playback.

            Streaming playback passes a shorter timeout and no retries so a stalled
            client profile can fall through to the next profile before Alexa's
            roughly 11-second proxy deadline. Background cache downloads retain the
            more tolerant defaults above.
            """
            extractor_args = []
            if client != "default":
                extractor_args.append(f"youtube:player_client={client}")
                if po_token := os.environ.get("YTDLP_PO_TOKEN"):
                    extractor_args.append(f"youtube:po_token=mweb.gvs+{po_token}")

            command = ["yt-dlp", "--no-playlist", "--quiet",
                       # 140 first (smallest m4a), then any audio-only, then anything
                       # with audio, then anything at all. The trailing `best`
                       # matters: SABR-only / client-specific manifests can have no
                       # `bestaudio` entry with a URL (web client:
                       # "Requested format is not available"), while a muxed
                       # `best` still carries playable audio.
                       "-f", "140/bestaudio[ext=m4a]/bestaudio/best",
                       "--remote-components", "ejs:github",
                       # A dead TCP/TLS session (VPN blip, YouTube edge reset) used
                       # to cost up to 10 retries per client before falling through
                       # -- multiple minutes of dead air across 4 client profiles.
                       # Fail fast instead: 2 retries here is enough to absorb a
                       # single transient blip, and the client-profile fallback
                       # loop is what actually recovers from a persistent failure.
                       "--retries", str(max(0, int(retries))),
                       "--socket-timeout", str(max(1, int(socket_timeout)))]

            Supporting.add_ytdlp_js_runtime(command)
            Supporting.add_ytdlp_pot_provider(command)
            if Supporting.ytdlp_client_uses_cookies(client):
                Supporting.add_ytdlp_cookies(command)

            if extractor_args:
                command.extend(["--extractor-args", ",".join(extractor_args)])
            command += ["-o", output, "--", video_id]
            return command


        async def get_stream(video_id: str):
            # Direct googlevideo URLs are bound to the server's egress IP. An Echo
            # cannot use them. When deployment omits PUBLIC_BASE_URL, use the
            # incoming public HTTPS origin instead of returning an IP-locked URL.
            base = runtime.PUBLIC_BASE_URL
            if not base and has_request_context():
                # Caddy terminates TLS; its internal request may be plain HTTP.
                # Echo AudioPlayer still requires the public HTTPS origin.
                base = 'https://' + request.host
            if base:
                # Answer immediately; pre-warm the cache so the device's fetch is fast.
                runtime._ensure_audio_ready_for_play(video_id)
                if runtime._multiuser_layer is not None:
                    user_id = runtime._identity_account_id(runtime._current_identity())
                    if not user_id:
                        raise ValueError('An authorized account is required for Echo playback')
                    binding = request.environ.get('musicbox.alexa_binding') if has_request_context() else None
                    with runtime._np_lock:
                        intent = runtime._now_playing.get('alexa_intent_at')
                        revision = ('i' + format(int(intent * 1000000), 'x')
                                    if intent and runtime._now_playing.get('video_id') == video_id else None)
                    cap = runtime._multiuser_layer.alexa_identity.stream_token(user_id, video_id, binding=binding,
                                                                     control_revision=revision)
                    url = f"{base}/proxy/?video_id={video_id}&cap={quote(cap)}"
                    # A manual selection or resume needs a seekable response even
                    # if an earlier enqueue warmed HLS for the same song.
                    if revision is None and runtime._echo_hls.get(runtime._audio_job_key(video_id), pin=True):
                        url += '&hls=audio.m3u8'
                    return {'audio_url': url}
                key_param = f"&key={runtime.API_KEY}" if runtime.API_KEY else ""
                return {'audio_url': f"{base}/proxy/?video_id={video_id}{key_param}"}
            url = await asyncio.to_thread(Supporting.resolve_direct_url, video_id)
            if not url:
                return None
            return {'audio_url': url}


        @staticmethod
        async def find_stream_list(query: str, filter: str = 'songs'):
            if filter == 'songs':
                playlist = await Supporting.get_radiolist(query)
            elif filter == 'artists':
                playlist = await Supporting.get_artist(query)
            elif filter == 'albums':
                playlist = await Supporting.get_album(query)
            else:
                raise Exception(f'Unknown filter "{filter}"')

            if not playlist:
                return None

            stream = await Supporting.get_stream(playlist[0]['video_id'])
            if not stream:
                return None
            return {'song_info': {'metadata': playlist[0], 'stream': stream}, 'playlist': playlist}

        @staticmethod
        def playlist_url_to_encoded_id(url):
            match = re.match(r"^[\w-]+", url.split('list=')[-1])
            if not match:
                return None
            return Supporting.encode_to_hex(match.group())

        @staticmethod
        def encode_to_hex(string):
            return ''.join([hex(ord(c))[2:].zfill(2) for c in string])

        async def get_playlist_info(playlist_id: str):
            ytmusic = runtime.YTMusic()
            try:
                playlist_raw = await asyncio.to_thread(ytmusic.get_playlist, playlist_id)
            except Exception:
                runtime.logger.exception("")
                return None
            if not playlist_raw or not playlist_raw.get('id'):
                return None

            return {'id': playlist_raw['id'], 'title': playlist_raw.get('title', 'Untitled')}

    return Supporting
