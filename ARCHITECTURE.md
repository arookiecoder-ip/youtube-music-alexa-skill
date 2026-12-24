# Music Box backend architecture

Updated 2026-11-21 for production, podcast language selection, download race recovery and browser session rotation. See [security rollout and verification](docs/SECURITY-ROLLOUT.md) and the [account route contract](docs/api-security-contract.json).

## Runtime and authority

Each account owns its queue, output lease and provider sessions; browser/phone/Echo renderers operate within that account. Owners may invite restricted Jam guests. One Flask process is authoritative for shared queue and output state. The supported Docker image starts an aiohttp gateway in front of a 16-thread loopback Waitress listener plus a separate four-thread playback-control listener in the same process; ownership locks, leases, queue decisions, URL caches and in-memory counters are process-local. Multiple independent WSGI processes/replicas would split that authority.

```mermaid
flowchart TB
    Browser[Web / PWA controller and renderer] --> HTTPS[Caddy HTTPS]
    App[Native Android controller and renderer] --> HTTPS
    HTTPS --> Gateway[Async HTTP and event gateway]
    Gateway --> API[Flask API / shared state]
    API --> Store[SQLite persistence]
    API --> Catalog[ytmusicapi catalog / account data]
    API --> Resolver[Private Node YouTube.js resolver per credential]
    Resolver --> PO[Private PO-token provider]
    Resolver --> Media[YouTube media CDN]
    Media --> Relay[Python authenticated byte relay]
    Relay --> Browser
    Relay --> App
    Relay --> Echo[Echo renderer]
    API --> Amazon[AlexaPy / Amazon text command]
    Amazon --> Echo
    Echo --> Skill[Custom skill / Lambda]
    Skill --> Runtime[Persistent signed Alexa runtime]
    Runtime --> API
    API --> Auth[Private Chromium authentication sidecar]
```

An accepted HTTP request, prepared URL, opened proxy connection, `PlaybackStarted` event and audible output are separate stages. UI optimism must reconcile with renderer confirmation and cannot grant ownership.

## Components

| Path | Responsibility |
| --- | --- |
| [server.py](flask-server/server.py) | Flask app, startup, shared account registries, identity binding, access checks, provider lifecycle and feature registration. |
| [login_routes.py](flask-server/login_routes.py), [profile_routes.py](flask-server/profile_routes.py), [amazon_routes.py](flask-server/amazon_routes.py) | Sign-in, second factors, sign-out, profile status and Amazon authentication. |
| [youtube_browser_routes.py](flask-server/youtube_browser_routes.py), [youtube_form_routes.py](flask-server/youtube_form_routes.py) | Browser lifecycle, account selection, verification challenges and sign-in leases. |
| [catalog_clients.py](flask-server/catalog_clients.py), [music_provider.py](flask-server/music_provider.py) | Per-worker provider sessions, credential changes, ranking, playlists and stream resolution. |
| [library_routes.py](flask-server/library_routes.py), [like_routes.py](flask-server/like_routes.py), [track_routes.py](flask-server/track_routes.py) | Personal libraries, subscriptions, likes, track metadata, listens and lyrics. |
| [search_routes.py](flask-server/search_routes.py), [play_routes.py](flask-server/play_routes.py), [queue_routes.py](flask-server/queue_routes.py) | Search, armed play lookup, play requests and queue edits. |
| [output_routes.py](flask-server/output_routes.py), [mobile_routes.py](flask-server/mobile_routes.py), [app_queue_routes.py](flask-server/app_queue_routes.py) | Output handoff, phone and browser presence, and versioned phone queue commands. |
| [skill_identity_routes.py](flask-server/skill_identity_routes.py), [skill_playlist_routes.py](flask-server/skill_playlist_routes.py), [skill_radio_routes.py](flask-server/skill_radio_routes.py) | Account linking, armed payloads, readiness, playlist windows and radio navigation. |
| [echo_command_routes.py](flask-server/echo_command_routes.py), [echo_event_routes.py](flask-server/echo_event_routes.py), [echo_dispatch.py](flask-server/echo_dispatch.py) | Echo transport, seeking, playback callbacks and authorization failures. |
| [queue_advance.py](flask-server/queue_advance.py), [queue_transition.py](flask-server/queue_transition.py) | Metadata recovery, radio refresh, neighbor selection and delivery-based advancement. |
| [playback_confirmation.py](flask-server/playback_confirmation.py), [playback_recovery.py](flask-server/playback_recovery.py) | Buffering feedback, confirmation deadlines, retry limits and failover. |
| [audio_routes.py](flask-server/audio_routes.py), [now_playing_routes.py](flask-server/now_playing_routes.py) | Audio relay, delivery evidence, polling and event snapshots. |
| [status_routes.py](flask-server/status_routes.py), [timer_routes.py](flask-server/timer_routes.py) | Operator status, journal APIs and sleep timer expiration. |
| [album_routes.py](flask-server/album_routes.py), [artist_routes.py](flask-server/artist_routes.py), [explore_routes.py](flask-server/explore_routes.py) | Album details, artwork, artist profiles, releases, Explore, moods and search suggestions. |
| [catalog_errors.py](flask-server/catalog_errors.py), [track_metadata.py](flask-server/track_metadata.py) | Shared identifier checks, error classification, artist credits and thumbnails. |
| [history_routes.py](flask-server/history_routes.py) | Provider listening history and verified removal of an individual listen. |
| [feed_cache.py](flask-server/feed_cache.py), [home_sources.py](flask-server/home_sources.py), [recommendations.py](flask-server/recommendations.py) | Account-scoped refreshes, Home shelves, history-seeded radio and chart fallback. |
| [jam_routes.py](flask-server/jam_routes.py), [jam_discovery.py](flask-server/jam_discovery.py) | Room and invite HTTP handlers and anonymous guest discovery. [jam_rooms.py](flask-server/jam_rooms.py) applies queue and output transitions. |
| [server_storage.py](flask-server/server_storage.py) | SQLite connections, serialized migrations and one-time schema checks for each Jam repository. |
| [pwa_routes.py](flask-server/pwa_routes.py) | Web manifest, versioned static assets and a neutral offline page. |
| [youtube_stream.py](flask-server/youtube_stream.py) | Bounded worker RPC, authenticated progressive relay, ranges, stream capacity and sanitized errors. |
| [youtube-stream/resolver.mjs](flask-server/youtube-stream/resolver.mjs) | Persistent YouTube.js YTMUSIC session, pinned AAC format, bounded/coalesced URL resolution and credential/player reset. |
| [current_audio.py](flask-server/current_audio.py) | One temporary current-track file, sparse range accounting, validators and generation-fenced retention. |
| [audio_jobs.py](flask-server/audio_jobs.py) | Bounded, keyed URL-preparation pool with foreground priority and limited speculative work. |
| [playback_output.py](flask-server/playback_output.py), [playback_contract.py](flask-server/playback_contract.py) | Output tokens/leases/revisions and monotonic failed-command rollback. |
| [queue_commands.py](flask-server/queue_commands.py) | Bounded idempotent command replay protection. |
| [playback_store.py](flask-server/playback_store.py) | Per-account queue versions, cancellation generations, Echo delivery evidence, stable queue occurrences and durable metadata writes. |
| [mobile_devices.py](flask-server/mobile_devices.py), [playback_failover.py](flask-server/playback_failover.py) | Device presence, command delivery, bounded waits and eligible disconnected-owner fallback. |
| [audio_credentials.py](flask-server/audio_credentials.py) | Audio-only session credentials and validation. |
| [alexa_remote.py](flask-server/alexa_remote.py) | Amazon session/login proxy, online device checks and custom-skill transport dispatch. |
| [youtube_browser_session.py](flask-server/youtube_browser_session.py), [browser-auth](browser-auth) | Owner-protected browser session, captured headers and persistent Chromium profile. |
| [playlist_paging.py](flask-server/playlist_paging.py), [artist_releases.py](flask-server/artist_releases.py), [home_feed.py](flask-server/home_feed.py) | Provider normalization, catalog paging and feed assembly. |
| [status_monitor.py](flask-server/status_monitor.py), [status_journal.py](flask-server/status_journal.py) | Bounded process/request/resource telemetry and operational journal. |
| [templates/static/js](flask-server/templates/static/js) | Web state acceptance, local browser rendering, device presence and UI. |
| [lambda/lambda_function.py](lambda/lambda_function.py), [player.py](lambda/mediaUtils/player.py) | Custom-skill intents, AudioPlayer events, exact armed plays and authoritative successor requests. |

## Server startup and playback locks

The gateway still loads one Flask application. Each feature registers its views on that application at startup. The runtime argument points to the running server module so that worker threads, account registries and provider clients have one owner even when the entry point runs as `__main__`. Route modules must use the supplied runtime for shared state. Importing the server from a route risks creating a second application.

Queue writers hold the current account's playback lock and install a new list when the queue changes. Copy the affected rows before editing metadata. This keeps earlier snapshots stable while the HTTP response is encoded outside the lock. The revision tracker skips normalization when it sees the same list again. Duplicate tracks retain their individual entry IDs. Queue versions, prefetch evidence, seek timestamps and cancellation generations are discarded when that account's player is purged.

Use `python scripts/run-regressions.py --results /tmp/musicbox-results` to run the isolated backend and browser logic suites. The separate `python flask-server/tests/mutation_check.py` exercises playback fault detection in a temporary source copy.

## Feed refresh and account isolation

The Home page calls `/api/home/`. Jam guests use `/api/jam/home/` and an anonymous catalog client. The separate `/recommendations/` endpoint supplies a radio mix to clients that request one. Loading Home does not automatically start five radio requests.

A cache hit returns immediately. A refresh can serve earlier results from the same account and credential generation for up to 15 minutes. Home marks such responses as stale so the web player can check again. Changing or revoking credentials invalidates the old feed. A late worker cannot publish after its job has been replaced or dropped.

| Feed | Normal lifetime | Minimum forced refresh interval | Cold request wait | Maximum concurrent builds |
| --- | --- | --- | --- | --- |
| Account Home | 180 seconds | 30 seconds | 8 seconds | 4 |
| Radio mix | 180 seconds | 60 seconds | 2 seconds | 4 |
| Public Jam Home | 300 seconds | No force option | 5 seconds | 1 |

Limits apply per process and per feed. Each account cache holds at most 64 entries. Provider calls run outside the cache lock under the requesting playback identity. A wait limit releases the HTTP request while an unfinished worker retains its slot until it returns. A failed build backs off for five seconds without extending the age of old data.

## Progressive audio

1. A controller selects a video/collection. Generation/intent is captured before slow metadata or URL work.
2. Python sends bounded RPC to a private persistent Node worker, initialized in the background. The worker resolves the chosen video's playable URL with the current cookie/session generation.
3. The resolver pins AAC/MP4 itag 140 and returns private media metadata to Python. Signed upstream URLs remain internal in the supported proxied deployment.
4. Python authorizes the caller and relays upstream bytes progressively, including HEAD/ranges/validators and response validation. The caller need not wait for a complete file.
5. Received bytes may be reused for the confirmed current track only. Next-track URL warming and Echo prebuffering cannot evict the song still audible.

`/audio/` is the app/browser path and must not acquire Echo playback. `/proxy/` serves Echo with its playback/ownership confirmation rules. `info=1` is metadata; `prefetch=1` prepares a URL; `wait=1` remains compatible without imposing download-first behavior. Explicit downloads stream as client downloads rather than creating a server song library.

The normal Docker playback path uses YouTube.js, not a fresh yt-dlp process per song. yt-dlp remains in legacy/provider validation/diagnostic integrations and dependency/configuration names; it is not evidence that current progressive playback downloads an entire song first. Resolver startup/cookie rotation, provider decipher changes, network cold starts and worker recovery can still add latency. Warmup prepares session/player/URLs, not a permanent collection of audio files.

## Retention, bounds and failure handling

| Resource | Current bound / behavior |
| --- | --- |
| Current audio bytes | One anonymous temporary file per active account relay, at most 64 MiB retained bytes and 512 tracked ranges. Sparse holes are never served as valid audio. |
| URL cache | Up to 128 entries; at most five minutes and less near signed expiry. Bound to cookie/session generation. |
| Resolver work | Eight concurrent resolutions per credential worker; duplicate requests coalesce. A 12-second total deadline precedes the Python 15-second RPC deadline; optional PO-token work is limited to 1.5 seconds. |
| Active audio responses | Eight global slots by default (`AUDIO_GLOBAL_STREAMS`) plus eight per account relay; capacity exhaustion is retryable. Retired relays free temporary retention; busy resolvers are not evicted. |
| Preparation pool | Four workers, at most 16 unique queued/running jobs; speculation limited to two workers/jobs, with demand promotion. |
| Device presence | 15-second TTL; negotiated waits up to eight seconds do not themselves renew a disconnected device. |
| Command/error/diagnostic history | Bounded stores/journal/payloads; no unbounded request-thread fan-out for preparation. |

Disk-full or retention-cap errors can disable further temporary retention while streaming continues. Old-generation writers cannot recreate retired current audio. Process exit releases its anonymous file. This is not a persistent LRU or a 5/10 GiB song budget.

An upstream 403/410 can refresh the signed URL once before sending audio. After bytes have been sent, the relay does not silently splice another encoding or restart from byte zero. Disconnects close upstream sockets and release capacity. Interrupted players retry with ranges; unavailable/unsupported content and temporary provider/network errors have distinct bounded error contracts. Cookie replacement resets worker/session/URL state. Worker death/hang and decipher refresh are bounded; rate limits suppress speculative storms.

The phone's rolling current/next-five cache and explicit offline downloads are independent client stores. Browser media buffering and Home/catalog/artwork caches are also separate from server current-audio retention.

## Shared queue and output protocol

Queue entries have stable occurrence IDs, so the second instance of video A is different from the first. Publications carry exact cursor/index, command ID and expected revision as appropriate. Queue mutation checks, application and replay recording are serialized; malformed/stale operations fail before mutation. Full phone publications remain authoritative while that phone owns the valid token.

Output state carries mode, owner/receiver, opaque token, epoch and revision. Playback snapshots have a revision within that output generation. Lower revisions are rejected; a rejected mutation can restore previous content only with a newer revision. New server epochs can reset local counters, while retired-epoch snapshots stay rejected by clients.

Handoffs preserve source occurrence, cursor and play intent. Destination authorization/preparation and source pause acknowledgment are token-bound. A native source can acknowledge its actual pause directly rather than waiting for another slow poll. An expired/superseded acknowledgment cannot reset destination progress or release a different owner's audio. Presence/lease renewal remains active during preparation, independent of UI loading.

SQLite persists shared queue/cursor/output preference through coalesced writes. Restart restores **paused metadata**, not an active phone lease or proof that any device is still playing. Online recovery revalidates ownership; disconnected devices cannot be globally exclusive until communication resumes.

## Browser refresh, close and remote control

[ui-state.js](flask-server/templates/static/js/ui-state.js) is the web snapshot acceptance boundary. [browser-player.js](flask-server/templates/static/js/browser-player.js) renders audio locally with the same output/token/acknowledgment protocol as phones. It binds seeks to song/occurrence, retains pending seeks while loading and avoids clamping a catalog duration to the exact media end in a way that accidentally advances the queue.

A refresh reuses the browser identity within a short reconnect grace rather than immediately declaring the renderer offline. A real close/unload or expired presence can move active playback to an eligible foreground receiver under a checked transfer; it must not arbitrarily select another online device on refresh or auto-play a merely saved/paused queue. Lost unload delivery falls back to TTL behavior.

Native and browser clients can subscribe to the bounded, cookie-authenticated `/api/app/events/` WebSocket. The async gateway waits on playback events without occupying Waitress threads, checks origins and subscription identity, and uses a separate bounded control/snapshot pool. Finite JSON reads and backoff remain available for refresh/recovery; the legacy `/alexa/now_playing/stream` route emits one snapshot and closes. There is one process-local playback authority, not one independent authority per listener.

The Android client independently uses presence-triggered state refresh plus a 5-second healthy foreground backup, fast processing/unhealthy fallbacks and its own local clock. Do not apply one client's poll constants to every renderer.

## Alexa dispatch, buffering and final-second recovery

The remote arms an exact video ID and offset, then sends a short NLU-safe custom-skill text command through AlexaPy. The skill consumes `/armed_play/`; sensitive IDs/offsets do not depend on speech recognition parsing. Default dispatch debounce is 150 ms, with an in-flight-trigger guard, coalescing and bounded confirmation retry. HTTP acknowledgment is not playback confirmation.

AudioPlayer callbacks include the exact stream token and original event timestamp. Tokens distinguish repeated songs/same-song restarts. An old stop/finish/failure cannot replace a newer stream or poison the event watermark. Pending Next/seek state is staged before sending a command, so a very fast start event is not overwritten when dispatch returns.

For next-track buffering:

1. The skill requests `/next_track/` with its current token/protocol context.
2. The backend resolves the successor from the live queue and returns a decision tied to output token, intent, occurrence and queue signature/revision.
3. The skill validates again after stream lookup before emitting ENQUEUE. It does not resurrect its stale local window on an authoritative queue end or failed lookup.
4. A queue edit can request token-checked replacement of the buffered successor. If the old buffered song nevertheless starts at delivery time, at most one fenced correction resolves the currently desired successor.

A custom skill cannot emit Play from `PlaybackStarted` or `PlaybackFinished`; normal next-stream directives belong in `PlaybackNearlyFinished`. Starting/seeking inside the final window can therefore miss an enqueue opportunity. The server's finish-recovery grace is 1.5 seconds: if no real start/user action supersedes it, it checks song, stream token, intent and output ownership again. It promotes only valid prefetch evidence or dispatches the **current live successor** as an unconfirmed transition. A deleted buffered row cannot be promoted. Valid loop prefetch remains accepted, finite queues do not invent a wrap, and explicit Pause/new selection/phone ownership cancels recovery.

Repeated callbacks cannot skip arbitrary extra songs. Provider/device failure auto-advance has a separate bounded budget (up to five consecutively failed songs); new transport intent cancels delayed recovery. Device presence is refreshed/expired rather than treating a stale cached Echo entry as reachable.

Absolute seek uses Play with `offsetInMilliseconds`, so stream/skill/device startup remains. Paused seeks change the frozen cursor without starting audio; resume uses that cursor. See the [official AudioPlayer reference](https://developer.amazon.com/en-US/docs/alexa/custom-skills/audioplayer-interface-reference.html) and [queue protocol notes](docs/alexa-queue-reconciliation.md).

## Authentication boundaries

Owner web sessions, optional TOTP, JSON mutation/CSRF checks and live-session revocation protect account/control APIs. Jam is a restricted guest capability, not an owner login. Status details and error acknowledgment retain owner authorization even when subroutes are called directly.

`audio_credentials.py` issues scoped audio tokens after account/owner-session authentication (two hours playback, 24 hours downloads). Account tokens bind the live account session and credential generation and establish that tenant before routing. They do not authorize account or queue mutations. In multi-user mode the updated skill supplies verified Alexa user/device headers and pairs each Echo using a short-lived account code. Stream URLs carry video-bound account-generation capabilities. Key-only legacy skill owner behavior is an explicit opt-in (`ALLOW_LEGACY_SKILL_OWNER=1`), not the default; current Android BuildConfig embeds no global server key. Audio authorization and range delivery remain in Flask rather than exposing temporary media directly through Caddy.

Catalog account headers and audio cookies have separate validation/replacement paths. The private sidecar launches ordinary Chromium for interactive Google login, captures a signed-in browse request after handoff, validates it and atomically promotes headers. The responsive `/accounts/youtube` page uses an owner-bound, short-lived lease for X11 browser frames, bounded touch/keyboard input, capture and cancellation; the UI no longer opens the legacy noVNC viewer. The controller token is private between services. Account revocation/challenges require renewed login. Amazon’s responsive account page embeds its browser-driven login proxy. Replacement credentials are staged independently and promoted after verification, preserving the prior session on cancellation/failure. The profile indicator uses lightweight session checks, without triggering audio download probes.

Avoid logging/exporting cookie values, signed URLs, session credentials, captured headers or browser profiles. Stable session signing uses the configured secret or a persisted generated secret beside the database. Preserve the database, auth and profile volumes independently of temporary audio.

## Deployment and source layout

Flask remains on public ingress; Chromium and its controller/viewer use a dedicated internal `browser-private` network. Flask and Chromium run as non-root UID 10001; a network-isolated one-shot service migrates existing volume ownership. Chromium requires host support for its sandbox; an explicit compatibility override is documented in the rollout guide. Caddy reaches the application and browser directly by service name, with owner `forward_auth` on the desktop route. A separate private gateway binds only its internal-network interface and establishes outbound HTTP/CONNECT tunnels through an authenticated endpoint in the optional Gluetun namespace. VPN connection failures use direct egress before any request body is forwarded. A bounded cooldown restores VPN preference on subsequent connections; in-flight tunnels are never replayed. The lifecycle timer reattaches only the VPN endpoint after container restart/recreation. Application ingress, browser-controller access, startup and direct egress remain independent of VPN availability. Other Caddy site blocks remain independent services.

Artist details expose optional normalized `playlists` and `featured` shelves. The upstream parser omits some artist playlist headings, so a bounded per-client cache extracts them from the original browse response. Optional-shelf failure does not fail the artist page. Additional playable artist shelves retain their item types instead of being silently discarded. Home fetches up to forty native shelves with a combined safety cap of sixty-four, preserves single-item shelves and distinguishes same-title shelves by content. Both clients hide empty shelves and use the existing bounded `/api/artist/<id>/releases?kind=...` pagination contract. Website collection state is encoded as `/artist?channel=...&collection=albums|singles|playlists|featured`, with stale-navigation fencing and retry controls.

A bridge-mode deployment must change upstreams and namespace/controller wiring together. Do not publish Chromium debugging, VNC or controller ports as public substitutes for the protected routes. Use one authoritative Flask process; scale-out needs an explicit redesign of shared ownership/storage, not just more workers.

Rebuild/recreate only `ytmusic` for backend changes that do not alter sidecar/proxy infrastructure. Retain persistent volumes and stable credential paths. Deploy matching backend protocol support before an Android client that relies on scoped credentials or newer handoff responses. Keep the Alexa skill compatible during rollout; code history does not itself prove a Lambda deployment occurred.

## Diagnostics and verification

[STATUS_PANEL.md](docs/STATUS_PANEL.md) describes owner-only request/resource/stream/cookie/journal diagnostics. Current UI has no saved-song cache inventory. Counters are per process; request latency may stop at response headers rather than stream completion. Cookie file shape/expiry and a locally loaded Amazon session do not establish provider acceptance or online audio reachability.

The [regression workflow](.github/workflows/alexa-regressions.yml) runs Node resolver tests, isolated server and JavaScript files, Lambda/controller SDK tests, Python compilation and browser checks. Isolation matters because older test modules install mutually incompatible import stubs. Run [scripts/run-regressions.py](scripts/run-regressions.py) rather than combining all those fixtures in one Python process.

Snapshot evidence: [841 Python tests, 31 JavaScript files, 44 skill tests and 35 browser tests passed](https://github.com/arookiecoder-ip/youtube-music-alexa-skill/actions/runs/40127521237). The companion app passed 444 JVM and 30 API 35 interaction checks. The deterministic boundary suite reproduces deleted-successor, same-song seek/stop, Next/finish, explicit-pause, finite-end and loop-prefetch cases.

A single live probe observed roughly 90 ms seek HTTP acknowledgment and 3.7 seconds to server playback confirmation. That is not audible-output timing or a latency distribution. Its longer boundary attempt was interrupted by a separate Pause request; the original queue/paused position was restored, and no successful live boundary transition is claimed. Streaming notes' first-byte measurements exclude Alexa command/device startup. Physical Samsung/carrier/Bluetooth behavior and battery/FPS improvements require device-specific measurements.

## Security lifecycle and operations

Schema version 7 adds credential generations, persistent second-factor attempt limits, staged email replacement, session-bound authenticator setup, and Echo pairing. Password/factor/address/role/status changes retire older proofs; user sessions and scoped capabilities check live account state. Login replaces the complete browser identity, so a rejected account credential cannot fall back to retained legacy owner fields. A temporary password grants a restricted session until changed.

All email-change entry points share the service policy: current password plus recovery-mailbox proof, then confirmation of the proposed new mailbox before promotion. Removing/replacing a live authenticator requires password plus an independent recovery-email code. Magic-link GET only displays confirmation; POST consumes the link, and enrolled TOTP remains required.

`browser_coordination.py` serializes access to the physical browser across interactive, scripted and automatic flows. Commands and queued work carry an attempt capability; captured candidates are generation-fenced. Amazon form promotion revalidates the active login after network waits. `auth_sessions.py`, `alexa_identity.py`, `stream_pools.py` and `provider_commands.py` move security/lifecycle boundaries out of HTTP composition; continue extracting playback coordination incrementally while retaining one authoritative process.

Public `/health/live` and `/health/ready` expose only liveness/readiness. Readiness checks local storage and configured authentication, not optional provider uptime. Status diagnostics report effective global stream admission separately from per-account capacity. Builds use hashed Python locks, pinned container/action digests, non-root execution and bounded resources. Security CI runs advisory, container, secret, capability and restore checks. Offline encrypted backup/restore and key rotation live in `scripts/security_storage.py`; restoring retires sessions, email proofs, pairing and scoped capabilities. A browser/provider login and physical Echo test are still required for a deployment-specific rollout.

## Podcast representations and resolver recovery

`resolver.mjs` filters stable AAC itag 140 formats and prefers an original, non-DRC track before localized defaults. Language metadata is a public-safe subset of the provider response. Explicit selection uses an exact provider audio-track ID; a missing track fails instead of silently changing language. Resolver URL cache/coalescing keys include credential generation, video and track. Python representation ETags include the chosen track so byte-range recovery cannot splice languages even when lengths match. Explicit language requests do not read retained original-track bytes.

A request deadline aborts work, releases pending capacity and prevents late results entering the URL cache. A timed-out session handshake is discarded. These bounds complement Python's worker timeout/restart and the Android buffering-stall recovery; an upstream outage must not permanently exhaust resolver slots.

## Session rotation and error reporting

`auth_sessions.create_browser_session` validates or creates a signed, random installation cookie. `AccountService.create_session` atomically retires matching sessions for that account before inserting a fresh authentication token. Migration 16 adds the hashed installation column/index. Device identity never uses IP or user-agent heuristics and conveys no access. Authentication replacement clears session state while retaining the separate device cookie. Android persists this cookie across sign-out but excludes it from authentication checks.

`status_journal.Journal` applies its existing secret redaction before passing an error row to `error_alerts.ErrorAlerts`. Producers only use a bounded in-memory queue. A dedicated worker batches duplicate errors by level/source/message/trace/route, includes occurrence counts and timestamps, and sends through the existing mail configuration without an application logger. Failed deliveries retain bounded groups for retry. Queue overflow is counted; pending emails do not survive process termination. Journal retention and email delivery are independent.

## Android download attempt ownership

Android's `DownloadManager` still owns file transfer and resume, while Room owns manifests. `DownloadAttempts` assigns each queued attempt an identity, and every OS transfer uses a unique destination file. Cancelling invalidates that identity before a retry can start. A late old enqueue is removed without touching its successor, and its `finally` block cannot remove the newer queue entry. Completed-file validation rechecks membership after IO so cancellation during validation cannot resurrect a download. Mutations wait for manifest restoration. Collection membership survives removal, allowing explicit retry.

## Persistent Alexa transport

When configured, the Lambda entrypoint uses `runtime_relay.py` to send signed, size-bounded envelopes to the private `/alexa/skill/relay/` service. The relay separates request/response signatures, timestamp and nonce checks, and skill/account/device binding. The persistent runtime uses bounded actor locks and a replay ledger and keeps the ASK runtime warm; DynamoDB reads/writes and AWS credentials stay in Lambda. The legacy/bootstrap path remains supported. The audit ran both the Lambda SDK and persistent endpoint suites; this change did not require a Lambda code rollout.
