(function() {
  'use strict';

  const prefix = window.BROWSER_SCOPE && !window.JAM_GUEST ? 'mb-user:' + window.BROWSER_SCOPE + ':' : '';
  const CACHE_DEVICES_KEY = prefix && prefix + 'devices';
  const CACHE_NP_KEY = prefix && prefix + 'nowPlaying';
  window.SEARCH_HISTORY_KEY = prefix && prefix + 'searches';
  window.SERIAL_KEY = prefix && prefix + 'selectedSerial';

  // Remove legacy global values and any other login's data on account switch.
  function clearPrivateState(keepCurrent) {
    try {
      for (const key of Object.keys(localStorage)) {
        if (['searchHistory', 'cachedDevices', 'cachedNowPlaying', 'selectedSerial'].includes(key) ||
            (key.startsWith('mb-user:') && !(keepCurrent && prefix && key.startsWith(prefix)))) {
          localStorage.removeItem(key);
        }
      }
    } catch (_) {}
  }
  if (prefix) clearPrivateState(true);
  window.clearPrivateBrowserState = async function () {
    clearPrivateState(false);
    window.SERIAL_KEY = window.SEARCH_HISTORY_KEY = window.CACHE_DEVICES_KEY = window.CACHE_NP_KEY = '';
    try {
      const names = await caches.keys();
      await Promise.all(names.filter(name => name.startsWith('mb-pages-')).map(name => caches.delete(name)));
    } catch (_) {}
  };
  if (document.currentScript?.hasAttribute('data-sign-in')) {
    window.clearPrivateBrowserState();
    return;
  }
  // A restored back/forward page can predate sign-out or an account switch.
  window.addEventListener('pageshow', event => {
    if (event.persisted) location.reload();
  });

  let _npCacheKey = '';

  if (!window.__appState) window.__appState = {};
  if (window.__appState._paintedFromCache === undefined) window.__appState._paintedFromCache = false;

  function _cacheNowPlaying(np) {
    if (!window.CACHE_NP_KEY) return;
    if (!np || !np.title) return;
    const key = (np.video_id || '') + ':' + (np.queue ? np.queue.length : 'nq') + ':' + (np.queue_index ?? -1);
    if (key === _npCacheKey) return;
    _npCacheKey = key;
    try {
      const slim = {
        title: np.title,
        artist: np.artist || '',
        thumbnail: np.thumbnail || '',
        video_id: np.video_id || '',
        duration_ms: np.duration_ms || 0,
        position_ms: 0,
        playing: false,
        playback_confirmed: false,
        queue_index: np.queue_index ?? -1,
      };
      if (np.queue) {
        slim.queue = np.queue.slice(0, 50);
      } else {
        const prev = JSON.parse(localStorage.getItem(CACHE_NP_KEY) || 'null');
        if (prev && prev.queue) slim.queue = prev.queue;
      }
      localStorage.setItem(CACHE_NP_KEY, JSON.stringify(slim));
    } catch (_) {}
  }

  function restoreFromCache() {
    if (!window.CACHE_NP_KEY) return;
    try {
      const devices = JSON.parse(localStorage.getItem(CACHE_DEVICES_KEY) || 'null');
      if (!devices || !devices.length) return;
      window.__appState._paintedFromCache = true;
      if (window.showControls) window.showControls(true);
      if (window._applyDevices) window._applyDevices(devices, (window.SERIAL_KEY && localStorage.getItem(window.SERIAL_KEY)) || '');
      const np = JSON.parse(localStorage.getItem(CACHE_NP_KEY) || 'null');
      if (np && np.title) {
        if (window.handleNpUpdate) window.handleNpUpdate(np);
        if (window.playStartupReveal) requestAnimationFrame(window.playStartupReveal);
      }
    } catch (_) {}
  }

  window.CACHE_DEVICES_KEY = CACHE_DEVICES_KEY;
  window.CACHE_NP_KEY = CACHE_NP_KEY;
  window._cacheNowPlaying = _cacheNowPlaying;
  window.restoreFromCache = restoreFromCache;
})();
