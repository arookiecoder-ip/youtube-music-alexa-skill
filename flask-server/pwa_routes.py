"""Installation metadata and versioned static cache for the web player."""
import json
import os

from flask import Response


# ---------- PWA (installable web remote) ----------
# Served inline (no template) so the remote can be "Add to Home Screen" /
# installed as a standalone app. The manifest + service worker are listed in
# _PUBLIC_PATHS because the browser fetches them without the ?key= param.

_MANIFEST = {
    "name": "Music Box Remote",
    "short_name": "Music Box",
    "description": "Control YouTube Music playback on your Alexa devices.",
    "id": "/",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    # A tap on the icon should focus the already-running remote, not spawn a
    # second window with its own SSE stream.
    "launch_handler": {"client_mode": "navigate-existing"},
    # Let the tablet follow its physical orientation. Forcing portrait here
    # makes an installed PWA keep the narrow mobile layout even in landscape.
    "orientation": "any",
    "background_color": "#0a0a0a",
    "theme_color": "#0a0a0a",
    "categories": ["music", "entertainment"],
    "icons": [
        {"src": "/static/icons/icon-192.svg", "sizes": "192x192", "type": "image/svg+xml", "purpose": "any"},
        {"src": "/static/icons/icon-512.svg", "sizes": "512x512", "type": "image/svg+xml", "purpose": "any maskable"},
    ],
}


def manifest():
    # Installed PWAs may retain the manifest independently of normal page
    # assets. Do not let the old portrait lock survive an orientation change.
    response = Response(json.dumps(_MANIFEST), mimetype="application/manifest+json")
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


# Cache versioned assets only. Navigations must revalidate the session
# online, and get a neutral page offline.
_SERVICE_WORKER_TEMPLATE = """\
const VERSION = '__VERSION__';
const STATIC_CACHE = 'mb-static-' + VERSION;
const PRECACHE = __PRECACHE_JSON__;

self.addEventListener('install', (e) => {
  e.waitUntil((async () => {
    const cache = await caches.open(STATIC_CACHE);
    await Promise.allSettled(PRECACHE.map(
      async (u) => {
        const response = await fetch(u + '?v=' + VERSION, { cache: 'no-cache' });
        if (response.ok) await cache.put(u, response);
      }));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (e) => {
  e.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith('mb-static-') && key !== STATIC_CACHE) await caches.delete(key);
      if (key.startsWith('mb-pages-')) await caches.delete(key);
    }
    await self.clients.claim();
    // Notify all clients about the update
    const claimClients = await self.clients.matchAll();
    claimClients.forEach(function(c) {
      c.postMessage({ type: 'sw-update' });
    });
  })());
});

const OFFLINE_HTML = '<!doctype html><meta charset="utf-8">'
  + '<meta name="viewport" content="width=device-width,initial-scale=1">'
  + '<title>Music Box</title>'
  + '<body style="background:#0a0a0a;color:#eee;font-family:system-ui;display:grid;place-items:center;height:100vh;margin:0">'
  + '<div style="text-align:center"><h1 style="font-weight:600">Offline</h1>'
  + '<p>Music Box needs a connection to reach your speakers.</p></div>';

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;

  // A newer HTML shell can be served before its worker takes control.
  // Requests for a different version must bypass this worker's asset cache.
  if (PRECACHE.includes(url.pathname)) {
    if (url.search && url.search !== '?v=' + VERSION) return;
    e.respondWith((async () => {
      const cache = await caches.open(STATIC_CACHE);
      const cached = await cache.match(url.pathname);
      if (cached) return cached;
      const resp = await fetch(url.pathname + '?v=' + VERSION);
      if (resp.ok) await cache.put(url.pathname, resp.clone());
      return resp;
    })());
    return;
  }

  // Authenticated HTML contains account state. Only static assets may be cached.
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).catch(() =>
      new Response(OFFLINE_HTML, { headers: { 'Content-Type': 'text/html' } })));
  }
  // Everything else (API, SSE stream, audio proxy) goes straight to the
  // network — no respondWith, so the browser handles it natively.
});
"""
def _app_shell_asset_paths(static_dir):
    """Pathnames of the external CSS/JS the shell loads (no ?v= query).

    The page references these with ?v=<asset_v>; the service worker precaches
    bare pathnames. Only unversioned requests and requests for the worker's
    own version may use that precache.
    """
    paths = []
    for rel in ('css', 'js'):
        subdir = os.path.join(static_dir, rel)
        try:
            names = sorted(os.listdir(subdir))
        except OSError:
            continue
        for name in names:
            if name.endswith(('.css', '.js')):
                paths.append('/static/%s/%s' % (rel, name))
    if os.path.isfile(os.path.join(static_dir, 'playlists.js')):
        paths.append('/static/playlists.js')
    return paths


def register_pwa(app, static_dir, static_version):
    app.add_url_rule('/manifest.webmanifest', view_func=manifest)
    assets = (
        ['/static/icons/icon-192.svg', '/static/icons/icon-512.svg',
         '/favicon.ico', '/manifest.webmanifest']
        + _app_shell_asset_paths(static_dir)
    )
    worker = (_SERVICE_WORKER_TEMPLATE
              .replace('__VERSION__', static_version)
              .replace('__PRECACHE_JSON__', json.dumps(assets, indent=2)))

    @app.route("/service-worker.js")
    def service_worker():
        # Served from the origin root so its scope covers the whole site.
        # no-cache: the browser revalidates this file on navigations, so a new
        # static_version rolls out to installed PWAs promptly.
        return Response(worker, mimetype="application/javascript",
                        headers={"Cache-Control": "no-cache"})
