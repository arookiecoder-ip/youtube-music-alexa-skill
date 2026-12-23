(function() {
  'use strict';

  // Legacy key-in-URL entry: capture before router.js canonicalizes the
  // address, then attach only to same-origin application requests.
  var _legacyApiKey = new URL(location.href).searchParams.get('key') || '';
  window.browserAudioUrl = function (videoId) {
    var url = new URL('/audio/', location.origin);
    url.searchParams.set('video_id', videoId);
    url.searchParams.set('wait', '1');
    if (_legacyApiKey) url.searchParams.set('key', _legacyApiKey);
    return url.pathname + url.search;
  };
  function _withApiKey(path) {
    if (!_legacyApiKey) return path;
    var target;
    try { target = new URL(path, location.href); } catch (_) { return path; }
    if (target.origin !== location.origin) return path;
    if (!/^\/(?:alexa|api|history|recommendations|get_radio)(?:\/|$)/.test(target.pathname)) return path;
    target.searchParams.set('key', _legacyApiKey);
    return target.pathname + target.search + target.hash;
  }

  // Shared 401 handling for api/apiDelete/apiPatch. For a jam guest a 401
  // usually means the host ended the jam, but it can also be a forbidden action.
  // Several startup requests can fail together when the session expires. Never
  // navigate from a background API failure: if the cookie is being rejected,
  // redirecting to the app again only creates an infinite refresh cycle.
  var _sessionExpired = false;

  function _onUnauthorized() {
    if (window.JAM_GUEST) {
      // `/alexa/status/` is owner-only, so probing it always returned 401 for
      // a live guest and falsely displayed the "Jam ended" overlay whenever
      // any forbidden account endpoint was touched. The guest session endpoint
      // is the actual liveness check.
      fetch('/api/jam/session/', { credentials: 'same-origin', cache: 'no-store' })
        .then((r) => {
          if (r.status === 401 && window.showJamEnded) window.showJamEnded();
          else if (window.toast) window.toast("That action isn't available in a jam.", 'error');
        })
        .catch(() => { /* network hiccup: leave the UI alone */ });
      return new Error('Not available in this jam');
    }
    if (_sessionExpired) return new Error('Session expired');
    _sessionExpired = true;
    if (window.clearPrivateBrowserState) window.clearPrivateBrowserState();
    if (window.toast) window.toast('Session expired - please log in again.', 'error');
    // Deliberately do not auto-redirect. This request may be one of several
    // startup calls, and a missing Secure cookie on HTTP would otherwise make
    // /login/ → /home → 401 → /login/ repeat forever. The user can use the
    // explicit login control without losing the current page state.
    return new Error('Session expired');
  }

  // Phase 12: Extract error message from both old (string) and new (structured) envelope.
  function _extractError(json) {
    if (!json) return '';
    var err = json.error;
    if (typeof err === 'string') return err;
    if (err && typeof err.message === 'string') return err.message;
    return '';
  }

  function _isWebSessionFailure(res, json) {
    if (res.redirected && res.url.includes('/login')) return true;
    if (res.status !== 401 || !json) return false;
    var err = json.error;
    return !!(err && typeof err === 'object' &&
      err.code === 'web_session_required');
  }

  // Generous: a cold /api/home build or a slow search can take >15s server-side.
  var API_TIMEOUT_MS = 30000;

  // v3.1: Shared error response handler — throws appropriate Error for 429, 502/503, and other statuses.
  function _handleErrorResponse(res, json) {
    var errMsg = _extractError(json);
    var message = errMsg || ('HTTP ' + res.status);
    if (res.status === 429) {
      var retryAfter = res.headers.get('Retry-After');
      message = errMsg || ('Server is busy.' + (retryAfter ? ' Try again in ' + retryAfter + 's.' : ''));
    } else if (res.status === 502 || res.status === 503) {
      message = errMsg || 'Device is offline or unreachable.';
    }
    var error = new Error(message);
    error.status = res.status;
    var responseError = json && json.error;
    error.code = responseError && typeof responseError === 'object'
      ? (responseError.code || '') : '';
    throw error;
  }

  function isNotFoundError(error) {
    if (!error) return false;
    if (error.status === 404) return true;
    return error.code === 'not_found' || error.code === 'not_a_playlist';
  }

  // Detail bundles may be invoked by the router during a hot reload before
  // their shared API bundle has reattached the exported helper. Keep the
  // entity-miss contract available to every loader without treating 401/502
  // provider failures as a page-not-found.
  window._isNotFoundError = isNotFoundError;

  function showNotFoundPage() {
    // Let Flask render the canonical 404 template. This is only called after
    // a detail API explicitly identified the requested entity as missing,
    // never for network/session/provider errors.
    window.location.replace('/__not_found__');
  }

  let _activeRequests = 0;
  let _progressTimeout = null;

  function _backgroundPlaybackRequest(url) {
    return /^\/api\/track\/[^/]+\/(?:lyrics|artwork)(?:[/?]|$)/.test(url) ||
      /^\/api\/jam\/(?:presence|state)(?:[/?]|$)/.test(url) ||
      /\/(?:alexa\/(?:status|now_playing|command|jam\/status|volume|seek)|api\/app\/(?:devices|output|queue|sleep-timer))(?:[/?]|$)/.test(url);
  }

  function _showProgress(url) {
    if (_backgroundPlaybackRequest(url)) return;
    _activeRequests++;
    if (_activeRequests === 1) {
      const bar = document.getElementById('top-progress-bar');
      if (bar) {
        clearTimeout(_progressTimeout);
        bar.classList.remove('done');
        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            if (_activeRequests > 0) bar.classList.add('loading');
          });
        });
      }
    }
  }

  function _hideProgress(url) {
    if (_backgroundPlaybackRequest(url)) return;
    _activeRequests = Math.max(0, _activeRequests - 1);
    if (_activeRequests === 0) {
      const bar = document.getElementById('top-progress-bar');
      if (bar) {
        bar.classList.remove('loading');
        bar.classList.add('done');
        _progressTimeout = setTimeout(() => {
          bar.classList.remove('done');
          bar.style.width = '0';
        }, 400);
      }
    }
  }

  // Phase 12: Fetch helper with AbortController timeout.
  function _fetchWithTimeout(url, opts) {
    _showProgress(url);
    var controller = new AbortController();
    var cookieProbe = url.includes("/api/youtube/download-cookies") || url.includes("/api/profile_status");
    // A scripted Amazon sign-in is a chain of real Amazon round trips and can
    // legitimately run for minutes, like the cookie probe but longer.
    var signinRequest = url.includes("/alexa/form_login");
    const externalSignal = opts && opts.signal;
    const abort = () => controller.abort();
    if (externalSignal) {
      if (externalSignal.aborted) abort();
      else externalSignal.addEventListener('abort', abort, { once: true });
    }
    const statusRequest = url.includes('/alexa/now_playing') || url.includes('/api/app/queue/');
    var timer = setTimeout(abort, signinRequest ? 150000 : cookieProbe ? 75000 : statusRequest ? 5000 : API_TIMEOUT_MS);
    return fetch(url, Object.assign({}, opts, { signal: controller.signal }))
      .then(async function(res) {
        // Keep the deadline active through the response body, not just headers.
        const json = await res.json().catch(error => {
          if (error.name === 'AbortError') throw error;
          return {};
        });
        clearTimeout(timer);
        if (externalSignal) externalSignal.removeEventListener('abort', abort);
        _hideProgress(url);
        return { ok: res.ok, status: res.status, headers: res.headers,
          redirected: res.redirected, url: res.url, json: async () => json };
      })
      .catch(function(err) {
        clearTimeout(timer);
        if (externalSignal) externalSignal.removeEventListener('abort', abort);
        _hideProgress(url);
        if (err.name === 'AbortError') {
          var timeoutErr = new Error('Request timed out. Check your connection and try again.');
          timeoutErr._isTimeout = true;
          throw timeoutErr;
        }
        throw err;
      });
  }

  async function api(path, body, requestOptions) {
    const opts = body === undefined
      ? { credentials: 'same-origin', cache: 'no-store' }
      : {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        };
    if (requestOptions && requestOptions.signal) opts.signal = requestOptions.signal;
    // Let browser presence close even when navigation destroys the document.
    if (path === '/api/app/devices/' && body && body.action === 'offline') opts.keepalive = true;
    let res;
    try {
      res = await _fetchWithTimeout(_withApiKey(path), opts);
    } catch (e) {
      throw new Error(e._isTimeout
        ? e.message
        : "Can't reach the server. Check your connection and try again.");
    }
    const json = await res.json().catch(() => ({}));
    if (_isWebSessionFailure(res, json)) throw _onUnauthorized();
    if (!res.ok) _handleErrorResponse(res, json);
    return json;
  }

  function escHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  // Catalog endpoints expose length in different shapes. Keep every song row
  // consistent: prefer the ready-to-display string, otherwise format seconds.
  window.formatTrackDuration = function(track) {
    if (!track) return '';
    var value = track.duration || track.length || '';
    if (typeof value === 'string' && /^\d{1,2}:\d{2}(?::\d{2})?$/.test(value.trim())) return value.trim();
    var seconds = Number(track.duration_seconds || track.lengthSeconds || 0);
    if (!seconds && track.duration_ms) seconds = Number(track.duration_ms) / 1000;
    seconds = Math.floor(seconds || 0);
    if (!seconds) return '';
    var hours = Math.floor(seconds / 3600);
    var minutes = Math.floor((seconds % 3600) / 60);
    var secs = seconds % 60;
    return hours
      ? hours + ':' + String(minutes).padStart(2, '0') + ':' + String(secs).padStart(2, '0')
      : minutes + ':' + String(secs).padStart(2, '0');
  };

  async function apiDelete(path, body) {
    let res;
    try {
      res = await _fetchWithTimeout(_withApiKey(path), {
        method: 'DELETE',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
      });
    } catch (e) {
      throw new Error(e._isTimeout
        ? e.message
        : "Can't reach the server. Check your connection and try again.");
    }
    const json = await res.json().catch(() => ({}));
    if (_isWebSessionFailure(res, json)) throw _onUnauthorized();
    if (!res.ok) _handleErrorResponse(res, json);
    return json;
  }

  async function apiPatch(path, body) {
    let res;
    try {
      res = await _fetchWithTimeout(_withApiKey(path), {
        method: 'PATCH',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
      });
    } catch (e) {
      throw new Error(e._isTimeout
        ? e.message
        : "Can't reach the server. Check your connection and try again.");
    }
    const json = await res.json().catch(() => ({}));
    if (_isWebSessionFailure(res, json)) throw _onUnauthorized();
    if (!res.ok) _handleErrorResponse(res, json);
    return json;
  }

  window.api = api;
  window.apiDelete = apiDelete;
  window.apiPatch = apiPatch;
  window.escHtml = escHtml;
  window._onUnauthorized = _onUnauthorized;
  window._sessionExpired = function() { return _sessionExpired; };
  window._sessionExpiredMessage = 'Session expired - please log in again.';
  window._showNotFoundPage = showNotFoundPage;

  // Globally hide broken images
  window.addEventListener('error', function(e) {
    if (e.target && e.target.tagName === 'IMG') {
      e.target.style.opacity = '0';
    }
  }, true);

  // Fix protocol-relative URLs in API responses
  function fixUrls(obj) {
    if (!obj) return obj;
    if (Array.isArray(obj)) {
      for (let i = 0; i < obj.length; i++) obj[i] = fixUrls(obj[i]);
    } else if (typeof obj === 'object') {
      for (const k in obj) {
        if (typeof obj[k] === 'string') {
          if (obj[k].startsWith('//')) {
            obj[k] = 'https:' + obj[k];
          } else if (!obj[k].startsWith('http') && !obj[k].startsWith('/') && (obj[k].includes('googleusercontent.com') || obj[k].includes('ggpht.com'))) {
            obj[k] = 'https://' + obj[k];
          }
        } else if (typeof obj[k] === 'object') {
          obj[k] = fixUrls(obj[k]);
        }
      }
    }
    return obj;
  }

  // Wrap the original api to fix URLs
  const originalApi = api;
  window.api = async function(path, body, requestOptions) {
    const json = await originalApi(path, body, requestOptions);
    return fixUrls(json);
  };
})();
