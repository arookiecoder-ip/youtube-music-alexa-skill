(function() {
  'use strict';

  const deviceEl = window.deviceEl || document.getElementById('device');
  const loginSection = document.getElementById('login-section');
  const loginBtn = document.getElementById('login-btn');
  let loginPoll;
  let _firstShow = true;

  function state() { return window.__appState; }
  function toast() {
    if (window._sessionExpired && window._sessionExpired()) return;
    return window.toast && window.toast.apply(window, arguments);
  }
  function api() { return window.api.apply(window, arguments); }
  function isYoutubeLinkLike(value) {
    return /^(https?:\/\/)?(www\.|m\.|music\.)?(youtube\.com\/|youtu\.be\/)/i.test((value || '').trim());
  }

  function showJamEnded(title, msg) {
    if (window.stopSSE) window.stopSSE();
    const overlay = document.getElementById('jam-ended-overlay');
    if (!overlay) return;
    if (title) document.getElementById('jam-ended-title').textContent = title;
    if (msg) document.getElementById('jam-ended-msg').textContent = msg;
    overlay.style.display = 'flex';
    // Everything behind this panel is unreachable now, so the keyboard goes with it.
    const card = overlay.querySelector('.jam-ended-card');
    if (card) card.focus();
  }

  async function leaveJam() {
    if (window.stopSSE) window.stopSSE();
    try { await api('/logout/', {}); } catch (_) { /* best-effort */ }
    showJamEnded('You left the jam', "Open the jam link again to rejoin while it's still live.");
  }

  async function doSignOut(everywhere) {
    const result = await api('/logout/', everywhere ? { everywhere: true } : {});
    if (result.ok !== true) throw new Error('Could not sign out. Try again.');
    if (window.stopSSE) window.stopSSE();
    try {
      localStorage.removeItem(window.CACHE_DEVICES_KEY || 'cachedDevices');
      localStorage.removeItem(window.CACHE_NP_KEY || 'cachedNowPlaying');
    } catch (_) {}
    try { await caches.delete('mb-pages-v1'); } catch (_) {}
    window.location.replace('/login/');
  }

  function selectedSerial() {
    if (window.jamPlaybackState?.active) return 'jam';
    if (!deviceEl.value) { toast('Pick a device first.', 'error'); return null; }
    return deviceEl.value;
  }

  function selectedDeviceOnline() {
    const opt = deviceEl.selectedOptions && deviceEl.selectedOptions[0];
    return !opt || opt.dataset.online !== '0';
  }

  const deviceIcons = {
    alexa: '<rect x="5" y="5" width="14" height="14" rx="4"/><path d="M10 15h4"/><circle cx="12" cy="10" r="1" fill="currentColor" stroke="none"/>',
    browser: '<rect x="3" y="5" width="18" height="12" rx="2"/><path d="M3 9h18m-12 12h6m-3-4v4"/>',
    mobile: '<rect x="7" y="3" width="10" height="18" rx="2"/><path d="M11 17h2"/>',
  };

  function deviceIcon(value) {
    if (!value || value === 'jam') return '';
    const kind = value.startsWith('mobile:browser-') ? 'browser' :
      value.startsWith('mobile:') ? 'mobile' : 'alexa';
    return '<svg class="cs-device-icon" data-device-kind="' + kind +
      '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true">' +
      deviceIcons[kind] + '</svg>';
  }

  function syncCustomDropdown() {
    const wrapper = document.getElementById('device-wrapper');
    const trigger = document.getElementById('device-trigger');
    const menu = document.getElementById('device-menu');
    if (!wrapper || !trigger || !menu || !deviceEl) return;
    const triggerLabel = trigger.querySelector('span');
    menu.innerHTML = '';
    for (const opt of deviceEl.options) {
      const item = document.createElement('div');
      item.className = 'custom-select-option' + (opt.selected ? ' selected' : '');
      // Keep focus inside the picker between pointerdown and click.
      item.tabIndex = -1;
      item.setAttribute('role', 'option');
      item.dataset.value = opt.value;
      item.classList.toggle('logged-out', opt.dataset.loggedOut === '1');
      const isOffline = opt.dataset.online === '0';
      item.innerHTML = deviceIcon(opt.value) + '<span class="cs-device-name">' +
        window.escHtml(opt.textContent) + '</span>' +
        (opt.value && isOffline ? '<span class="cs-dot offline"></span>' : '');
      item.addEventListener('click', () => {
        if (opt.dataset.loggedOut === '1') { toast('Sign in to Amazon to control Alexa.', 'error'); return; }
        deviceEl.value = opt.value;
        deviceEl.dispatchEvent(new Event('change'));
        closeDropdown();
        updateTriggerLabel();
      });
      menu.appendChild(item);
    }
    if (triggerLabel) updateTriggerLabel();
  }

  function updateTriggerLabel() {
    const trigger = document.getElementById('device-trigger');
    const menu = document.getElementById('device-menu');
    if (!trigger || !menu) return;
    const triggerLabel = trigger.querySelector('span');
    const sel = deviceEl.selectedOptions[0];
    if (triggerLabel) {
      triggerLabel.textContent = sel ? sel.textContent : 'Select device';
      trigger.querySelector('.cs-device-icon')?.remove();
      if (sel?.value) triggerLabel.insertAdjacentHTML('beforebegin', deviceIcon(sel.value));
    }
    for (const item of menu.children) {
      item.classList.toggle('selected', item.dataset.value === deviceEl.value);
    }
  }

  function closeDropdown() {
    const wrapper = document.getElementById('device-wrapper');
    if (wrapper) wrapper.classList.remove('open');
  }

  window.addEventListener('amazon-access', event => {
    if (event.detail === false) {
      window._connectEchoDevices = [];
      if (deviceEl) { deviceEl.replaceChildren(); syncCustomDropdown(); }
      try { localStorage.removeItem(window.CACHE_DEVICES_KEY || 'cachedDevices'); } catch (_) {}
      if (loginSection) loginSection.hidden = true;
    }
  });

  async function loadDevices(refresh) {
    if (document.body.dataset.alexaEnabled === 'false') return;
    const showStatusToast = !!refresh;
    if (showStatusToast) toast('Loading devices...');
    const prevSerial = deviceEl.value || localStorage.getItem('selectedSerial') || '';
    deviceEl.innerHTML = '<option value="">Loading...</option>';
    try {
      const data = await api('/alexa/devices/' + (refresh ? '?refresh=1' : ''));
      const ok = window._applyDevices(data.devices || [], prevSerial);
      if (!ok) {
        return;
      }
      if (showStatusToast) toast(data.devices.length + ' device' + (data.devices.length > 1 ? 's' : '') + ' found', 'ok');
      if (window.connectSSE) window.connectSSE();
      if (window.refreshVolume) window.refreshVolume(true);
    } catch (e) {
      deviceEl.innerHTML = '<option value="">Unavailable</option>';
      if (!window._sessionExpired || !window._sessionExpired()) toast(e.message, 'error');
    }
  }

  async function playDirectLink(query) {
    const serial = selectedSerial();
    if (!serial) return;
    state().lastActionAt = Date.now();
    if (window.progress && window.progress.resetPending) window.progress.resetPending();
    toast('Resolving link...');
    try {
      const data = await api('/alexa/play/', { serial, query });
      const npInfo = data.now_playing || { title: query, artist: '', thumbnail: '' };
      state()._lastPlayAttemptVideoId = data.video_id || npInfo.video_id;
      if (window.preloadNowPlayingArtwork) window.preloadNowPlayingArtwork(npInfo);
      if (window.showNowPlaying) window.showNowPlaying(npInfo);
      // A pasted link is an explicit play intent: reveal the playback overlay
      // on both desktop and mobile so the user immediately sees what started.
      if (window.navigateTo) window.navigateTo('#now-playing');
      if (window.progress) window.progress.resetPending(npInfo.video_id);
      state().isPlaying = true;
      state().lastActionIntent = true;
      if (window.syncPlayPause) window.syncPlayPause();
      toast('Playing', 'ok');
      window._lastQueueJson = '';
      if (window.schedulePollNowPlaying) window.schedulePollNowPlaying(3000);
    } catch (e) {
      if (window.progress && window.progress.cancelPending) window.progress.cancelPending();
      toast(e.message, 'error');
    }
  }

  // Dismiss the search UI when a pasted link plays directly: collapse the
  // mobile search panel, drop the suggestion dropdown, and leave the search
  // results screen so the now-playing overlay slides over Home (and closing
  // it returns Home instead of stale results).
  function closeSearchForDirectPlay() {
    document.body.classList.remove('mobile-search-open');
    if (window.closeSearchSuggestions) window.closeSearchSuggestions();
    const input = document.getElementById('query');
    if (input) input.blur();
    if (window.getRoute && window.getRoute().indexOf('#search?') === 0 && window.navigateTo) {
      window.navigateTo('#home');
    } else if (window.closeResults) {
      window.closeResults();
    }
  }

  // Single entry point for anything submitted through the search/play box
  // (the header search bar's Enter key, the legacy GO button, etc.). A pasted
  // YouTube / YT Music link plays directly; plain text runs a search.
  function submitPlayQuery(query) {
    query = (query || '').trim();
    if (!query) { toast('Type something', 'error'); return; }
    if (typeof window._recordSearchHistory === 'function') window._recordSearchHistory(query);
    if (isYoutubeLinkLike(query)) {
      if (!window.JAM_GUEST && query.includes('list=') && confirm('This looks like a playlist. Do you want to save it to your Playlists?')) {
        const name = prompt('Enter a name for this playlist:', 'Imported Playlist');
        if (name) {
          api('/api/playlists/', { name: name, source_url: query }).then(res => {
            toast('Playlist saved. Syncing...', 'ok');
            if (typeof window.syncPlaylist === 'function') window.syncPlaylist(res.id);
          }).catch(() => toast('Failed to save playlist', 'error'));
          return;
        }
      }
      closeSearchForDirectPlay();
      playDirectLink(query);
    } else if (window.runSearch) {
      window.runSearch(query);
    }
  }

  function playStartupReveal() {
    document.body.classList.remove('startup-reveal');
    void document.body.offsetWidth;
    document.body.classList.add('startup-reveal');
    clearTimeout(playStartupReveal._timer);
    playStartupReveal._timer = setTimeout(() => {
      document.body.classList.remove('startup-reveal');
    }, 520);
  }

  function showControls(loggedIn) {
    const canBrowse = !!loggedIn || (!window.JAM_GUEST && !!window.browserPlayback);
    if (loginSection) loginSection.hidden = canBrowse;
    document.body.classList.toggle('app-logged-in', canBrowse);
    for (const el of document.querySelectorAll('.needs-login')) el.hidden = !canBrowse;
    for (const el of document.querySelectorAll('.auth-only')) el.hidden = (!canBrowse || !window.IS_AUTHENTICATED);
    state()._loggedIn = canBrowse;
    state()._alexaLoggedIn = !!loggedIn;
    if (!canBrowse && window.closeResults) window.closeResults();
    if (window.syncHistoryTriggerVisibility) window.syncHistoryTriggerVisibility();
    if (canBrowse && window.loadHistory) window.loadHistory();
    if (canBrowse && window.loadLibrary) window.loadLibrary();
    else {
      const recs = document.getElementById('recs-section');
      if (recs) recs.hidden = true;
    }
    if (window.syncUiState) window.syncUiState();

    if (_firstShow) {
      _firstShow = false;
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          document.body.classList.remove('preload');
        });
      });
    }
  }

  function _applyDevices(devices, preferSerial) {
    window._connectEchoDevices = devices.filter(d => !String(d.serial).startsWith('mobile:'));
    devices = devices.filter(d => d.online);
    deviceEl.innerHTML = '';
    if (!devices.length) {
      deviceEl.innerHTML = '<option value="">No devices found</option>';
      syncCustomDropdown();
      return false;
    }
    for (const d of devices) {
      const o = document.createElement('option');
      o.value = d.serial;
      o.textContent = d.name + (d.logged_out ? ' (logged out)' : (d.online ? '' : ' (offline)'));
      o.dataset.loggedOut = d.logged_out ? '1' : '0';
      o.dataset.online = d.online ? '1' : '0';
      deviceEl.appendChild(o);
    }
    if (!window.JAM_GUEST) {
      try { localStorage.setItem(window.CACHE_DEVICES_KEY || 'cachedDevices', JSON.stringify(devices)); } catch (_) {}
    }
    if (preferSerial && [...deviceEl.options].some(o => o.value === preferSerial)) deviceEl.value = preferSerial;
    if (deviceEl.value && !selectedDeviceOnline()) toast('Selected device is offline.', 'error');
    syncCustomDropdown();
    return true;
  }

  async function refreshAuth() {
    if (document.body.dataset.alexaEnabled === 'false') { showControls(false); return false; }
    try {
      const s = await api('/alexa/status/');
      if (!s.configured && !window.browserPlayback) {
        showControls(false);
        if (loginBtn) loginBtn.disabled = true;
        toast('Server missing PUBLIC_BASE_URL config.', 'error');
        return false;
      }
      showControls(!!s.logged_in);
      if (s.logged_in) loadDevices(false);
      else if (!window.browserPlayback) toast('Not connected to Amazon.', 'error');
      return !!s.logged_in;
    } catch (e) {
      if (!window._sessionExpired || !window._sessionExpired()) toast(e.message, 'error');
      return false;
    }
  }

  async function initPage() {
    if (window.JAM_GUEST) {
      showControls(true);
      _applyDevices([{ serial: 'jam', name: 'Jam', online: true }], 'jam');
      return;
    }

    const savedSerial = localStorage.getItem('selectedSerial') || '';
    try {
      const data = await api('/alexa/init/' + (savedSerial ? '?serial=' + encodeURIComponent(savedSerial) : ''));
      if (data.alexa_access_enabled === false) {
        window.updateAmazonAccess?.(false);
        window._connectEchoDevices = [];
        window._applyDevices([], '');
        if (window.connectSSE) window.connectSSE();
        return;
      }
      const s = data.status || {};
      if (!s.configured && !window.browserPlayback) {
        showControls(false);
        if (loginBtn) loginBtn.disabled = true;
        toast('Server missing PUBLIC_BASE_URL config.', 'error');
        return;
      }
      showControls(!!s.logged_in);
      if (!s.logged_in) {
        if (window.browserPlayback) {
          window._applyDevices(data.devices || [], savedSerial || data.serial);
          if (data.now_playing && window.handleNpUpdate) window.handleNpUpdate(data.now_playing);
          if (window.connectSSE) window.connectSSE();
        } else toast('Not connected to Amazon.', 'error');
        return;
      }

      const ok = window._applyDevices(data.devices || [], savedSerial || data.serial);
      if (!ok) return;

      if (data.now_playing && window.handleNpUpdate) {
        window.handleNpUpdate(data.now_playing);
        if (!state()._paintedFromCache) requestAnimationFrame(playStartupReveal);
      }

      if (window.connectSSE) window.connectSSE();
      if (window.refreshVolume) window.refreshVolume(true);
    } catch (e) {
      // A 401 is already surfaced once by api.js. Do not toast it again or
      // retry /alexa/status; that retry was the second half of the startup loop.
      if (!window._sessionExpired || !window._sessionExpired()) {
        toast(e.message, 'error');
        refreshAuth();
      }
    }
  }

  async function startProxyLogin(email, password) {
    const data = await api('/alexa/form_login/', { email, password });
    document.getElementById('login-password').value = '';
    clearInterval(loginPoll);
    if (data.state === 'connected') {
      toast('Connected', 'ok');
      if (loginBtn) loginBtn.disabled = false;
      showControls(true);
      loadDevices(false);
      return;
    }
    // Amazon wants a code, a captcha or an approval: that conversation lives
    // on the sign-in page, and this login continues there without retyping.
    if (data.state === 'need_code' || data.state === 'need_captcha' ||
        data.state === 'need_choice' || data.state === 'need_approval') {
      location.assign('/accounts/amazon');
      return;
    }
    if (loginBtn) loginBtn.disabled = false;
    toast(data.message || 'Amazon sign-in failed. Try again.', 'error');
  }

  function clearUiAfterPlaybackReset() {
    const mainEl = document.querySelector('main');
    const resultsSection = document.getElementById('results-section');
    const queueSection = document.getElementById('queue-section');
    const input = document.getElementById('query');
    const wasShowingResults = state()._resultsOpen && resultsSection && !resultsSection.hidden;
    const wasShowingQueue = mainEl && queueSection && mainEl.classList.contains('has-queue') && !queueSection.hidden;
    const shouldStageExit = wasShowingResults || wasShowingQueue;

    if (input) {
      input.value = '';
      input.dispatchEvent(new Event('input'));
    }
    window._searchSeq = (window._searchSeq || 0) + 1;
    window._searchResults = [];
    window._lastQueueJson = '';
    window._lastQueueIndex = -1;

    if (resultsSection) {
      clearTimeout(resultsSection._hideTimer);
      clearTimeout(resultsSection._showTimer);
      resultsSection.classList.remove('is-visible');
    }
    if (queueSection) {
      clearTimeout(queueSection._hideTimer);
      queueSection.classList.remove('is-visible');
    }

    const finish = () => window.animatePlaySectionLayout(() => {
      state()._resultsOpen = false;
      if (resultsSection) resultsSection.hidden = true;
      if (queueSection) queueSection.hidden = true;
      if (mainEl) mainEl.classList.remove('has-queue');
      if (window.showNowPlaying) window.showNowPlaying(null);
      if (window.progress) window.progress.update({});
      if (window.syncUiState) window.syncUiState();
    });

    if (shouldStageExit) setTimeout(finish, 320);
    else finish();
  }

  async function doClearAll() {
    const serial = (window.activeAlexaSerial ? window.activeAlexaSerial() : deviceEl.value) || null;
    toast('Clearing...');
    try {
      const data = await api('/alexa/clear/', serial ? { serial } : {});
      state().isPlaying = false;
      state().lastActionIntent = false;
      if (window.syncPlayPause) window.syncPlayPause();
      clearUiAfterPlaybackReset();
      if (window._closeQueueModal) window._closeQueueModal();
      if (data.stop_error) toast('Cleared here, but the device may still be playing: ' + data.stop_error, 'error');
      else toast('Cleared', 'ok');
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  function bindUiHandlers() {
    const refreshBtn = document.getElementById('refresh');
    if (refreshBtn) refreshBtn.onclick = () => loadDevices(true);

    const trigger = document.getElementById('device-trigger');
    const wrapper = document.getElementById('device-wrapper');
    if (trigger && wrapper) {
      trigger.addEventListener('click', (e) => {
        e.stopPropagation();
        wrapper.classList.toggle('open');
      });
      document.addEventListener('click', (e) => {
        if (!wrapper.contains(e.target)) closeDropdown();
      });
      if (window.MutationObserver && deviceEl) new MutationObserver(() => syncCustomDropdown()).observe(deviceEl, { childList: true });
      deviceEl.addEventListener('change', updateTriggerLabel);
      syncCustomDropdown();
    }

    const playBtn = document.getElementById('play-query');
    if (playBtn) {
      playBtn.onclick = () => {
        const queryEl = document.getElementById('query');
        queryEl.blur();
        submitPlayQuery(queryEl.value);
      };
    }

    const clearOverlay = document.getElementById('confirm-clear');
    const clearBtn = document.getElementById('clear-all-btn');
    if (clearOverlay && clearBtn) {
      const cancelBtn = document.getElementById('confirm-clear-cancel');
      const yesBtn = document.getElementById('confirm-clear-yes');
      clearBtn.addEventListener('click', () => clearOverlay.classList.add('open'));
      if (cancelBtn) cancelBtn.addEventListener('click', () => clearOverlay.classList.remove('open'));
      clearOverlay.addEventListener('click', (e) => { if (e.target === clearOverlay) clearOverlay.classList.remove('open'); });
      if (yesBtn) yesBtn.addEventListener('click', () => { clearOverlay.classList.remove('open'); doClearAll(); });
    }

    if (loginBtn) {
      loginBtn.onclick = async () => {
        const email = document.getElementById('login-email').value.trim();
        const password = document.getElementById('login-password').value;
        if (!email || !password) { toast('Enter email and password.', 'error'); return; }
        loginBtn.disabled = true;
        toast('Opening Amazon login...');
        try {
          await startProxyLogin(email, password);
        } catch (e) {
          toast(e.message, 'error');
          loginBtn.disabled = false;
        }
      };
    }
  }

  (function bindSignOutConfirm() {
    const overlay = document.getElementById('confirm-signout');
    if (!overlay) return;
    const cancelBtn = document.getElementById('confirm-signout-cancel');
    const yesBtn = document.getElementById('confirm-signout-yes');
    const everywhereEl = document.getElementById('confirm-signout-everywhere');
    function showConfirm() {
      if (window.JAM_GUEST) { leaveJam(); return; }
      everywhereEl.checked = false;
      overlay.classList.add('open');
    }
    function hideConfirm() { overlay.classList.remove('open'); }
    const logoutBtn = document.getElementById('player-signout');
    if (logoutBtn) logoutBtn.onclick = () => showConfirm();
    if (cancelBtn) cancelBtn.addEventListener('click', hideConfirm);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) hideConfirm(); });
    if (yesBtn) yesBtn.addEventListener('click', async () => {
      yesBtn.disabled = true;
      hideConfirm();
      try {
        await doSignOut(everywhereEl.checked);
      } catch (error) {
        toast(error.message, 'error');
        yesBtn.disabled = false;
      }
    });
    window._showSignOutConfirm = showConfirm;
  })();

  (function bindJamModal() {
    const dialog = document.getElementById('jam-modal');
    const inactiveEl = document.getElementById('jam-inactive');
    const activeEl = document.getElementById('jam-active');
    const people = document.getElementById('jam-session-people');
    const linkEl = document.getElementById('jam-link');
    const startBtn = document.getElementById('jam-start-btn');
    const refreshBtn = document.getElementById('jam-refresh-btn');
    const refreshDialog = document.getElementById('jam-refresh-dialog');
    const endDialog = document.getElementById('jam-end-dialog');
    const sidebarJamBtn = document.getElementById('sidebar-jam-btn');
    const shareBtn = document.getElementById('jam-share-btn');
    const qrBtn = document.getElementById('jam-qr-btn');
    const qrDialog = document.getElementById('jam-qr-dialog');
    const qrStatus = document.getElementById('jam-qr-status');
    const qrImg = document.getElementById('jam-qr-img');
    if (!dialog || !inactiveEl || !activeEl || !linkEl) return;
    let jamQrObjectUrl = '';
    let qrRequest;

    function resetJamQr() {
      refreshDialog?.close();
      qrDialog?.close();
      qrRequest?.abort();
      qrRequest = null;
      if (jamQrObjectUrl) URL.revokeObjectURL(jamQrObjectUrl);
      jamQrObjectUrl = '';
      if (qrImg) {
        qrImg.removeAttribute('src');
        qrImg.hidden = true;
      }
    }

    function setJamLiveIndicator(active) {
      if (!sidebarJamBtn) return;
      sidebarJamBtn.classList.toggle('jam-live', active);
      sidebarJamBtn.title = active ? 'Jam is live' : 'Jam';
      sidebarJamBtn.setAttribute('aria-label', sidebarJamBtn.title);
    }

    function renderJam(stateValue) {
      const active = !!(stateValue && stateValue.active);
      if (stateValue) {
        window.jamIsHost = !!stateValue.host;
        [refreshBtn, qrBtn].forEach(btn => { if(btn) btn.hidden = active && !stateValue.host; });
        const end = document.getElementById('jam-end-btn');
        if(end) end.textContent = stateValue.host ? 'End Jam' : 'Leave Jam';
      }
      inactiveEl.hidden = active;
      activeEl.hidden = !active;
      if (people) people.hidden = !active;
      if (!active) endDialog?.close();
      if (stateValue) {
        setJamLiveIndicator(active);
        window.jamPlaybackState = stateValue;
        window.syncJamPlayback?.(stateValue);
        if (!active && window.JAM_GUEST) {
          closeJamModal();
          showJamEnded();
        }
      }
      if (active) {
        if (linkEl.value !== (stateValue.url || '')) resetJamQr();
        linkEl.value = stateValue.url || '';
      } else {
        linkEl.value = '';
        resetJamQr();
      }
    }

    function openJamModal() {
      if (!dialog.open) dialog.showModal();
    }
    function closeJamModal() {
      endDialog?.close();
      refreshDialog?.close();
      qrDialog?.close();
      dialog.close();
    }

    async function loadJam() {
      try { renderJam(await api('/api/jam/state/')); }
      catch (e) { toast(e.message, 'error'); }
    }

    if (sidebarJamBtn) sidebarJamBtn.addEventListener('click', () => {
      if (window._closeSidebar) window._closeSidebar();
      openJamModal();
    });
    const closeBtn = document.getElementById('jam-modal-close');
    if (closeBtn) closeBtn.addEventListener('click', closeJamModal);

    if (startBtn) startBtn.addEventListener('click', async () => {
      startBtn.disabled = true;startBtn.setAttribute('aria-busy','true');
      const deviceId = window.browserPlayback ? window.browserPlayback.id : '';
      try {
        const jam = await api('/alexa/jam/start/', { device_id: deviceId });
        renderJam({ ...jam, host: true });
      }
      catch (e) { toast(e.message, 'error'); }
      finally { startBtn.disabled = false;startBtn.removeAttribute('aria-busy'); }
    });

    if (refreshBtn && refreshDialog) {
      refreshBtn.addEventListener('click', () => {
        if (!window.jamIsHost || !linkEl.value || refreshDialog.open) return;
        refreshDialog.returnValue = '';
        refreshDialog.showModal();
      });
      refreshDialog.addEventListener('close', async () => {
        if (refreshDialog.returnValue !== 'replace' || !window.jamIsHost || !linkEl.value) return;
        refreshBtn.disabled = true;
        refreshBtn.setAttribute('aria-busy', 'true');
        const deviceId = window.browserPlayback ? window.browserPlayback.id : '';
        try {
          const jam = await api('/alexa/jam/start/', { device_id: deviceId });
          renderJam({ ...jam, host: true });
          toast('Jam invite replaced', 'ok');
        } catch (error) {
          toast(error.message, 'error');
        } finally {
          refreshBtn.disabled = false;
          refreshBtn.removeAttribute('aria-busy');
        }
      });
    }

    const copyBtn = document.getElementById('jam-copy-btn');
    if (copyBtn) copyBtn.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(linkEl.value);
        toast('Link copied', 'ok');
      } catch (_) {
        linkEl.focus();
        linkEl.select();
        toast('Press Ctrl+C to copy', 'error');
      }
    });

    if (shareBtn) shareBtn.addEventListener('click', async () => {
      const url = linkEl.value;
      if (!url) return;
      if (navigator.share) {
        try {
          await navigator.share({ title: 'Join my Music Box jam', text: 'Join my jam', url });
          return;
        } catch (e) {
          if (e && e.name === 'AbortError') return;
        }
      }
      try {
        await navigator.clipboard.writeText(url);
        toast('Share link copied', 'ok');
      } catch (_) {
        linkEl.focus();
        linkEl.select();
        toast('Press Ctrl+C to copy', 'error');
      }
    });

    if (qrBtn && qrDialog && qrStatus && qrImg) {
      qrBtn.addEventListener('click', async () => {
        if (!linkEl.value || qrDialog.open) return;
        qrStatus.hidden = !!jamQrObjectUrl;
        qrImg.hidden = !jamQrObjectUrl;
        qrDialog.showModal();
        if (jamQrObjectUrl || qrRequest) return;

        const request = new AbortController();
        qrRequest = request;
        qrStatus.textContent = 'Loading QR code…';
        try {
          const response = await fetch('/alexa/jam/qr/', {
            credentials: 'same-origin', cache: 'no-store', signal: request.signal
          });
          if (!response.ok) throw new Error('Could not load the QR code.');
          const image = await response.blob();
          if (request.signal.aborted) return;
          jamQrObjectUrl = URL.createObjectURL(image);
          qrImg.src = jamQrObjectUrl;
          qrImg.hidden = false;
          qrStatus.hidden = true;
        } catch (error) {
          if (!request.signal.aborted) qrStatus.textContent = error.message || 'Could not load the QR code.';
        } finally {
          if (qrRequest === request) qrRequest = null;
        }
      });
    }

    const endBtn = document.getElementById('jam-end-btn');
    if (endBtn && endDialog) {
      endBtn.addEventListener('click', () => {
        const host = window.jamIsHost;
        document.getElementById('jam-end-title').textContent = host ? 'End Jam?' : 'Leave Jam?';
        document.getElementById('jam-end-description').textContent = host
          ? 'Everyone will be disconnected from this Jam.'
          : 'You can use the invite link to rejoin while the Jam is still active.';
        document.getElementById('jam-confirm-end-btn').textContent = host ? 'End Jam' : 'Leave Jam';
        endDialog.returnValue = '';
        endDialog.showModal();
      });
      endDialog.addEventListener('close', async () => {
        if (endDialog.returnValue !== 'end' || !window.jamPlaybackState?.active) return;
        const host = window.jamIsHost;
        endBtn.disabled = true;
        endBtn.setAttribute('aria-busy', 'true');
        try {
          const params = host && window.browserPlayback ? { device_id: window.browserPlayback.id } : {};
          await api(host ? '/alexa/jam/stop/' : '/api/jam/leave/', params);
          if (window.JAM_GUEST) {
            closeJamModal();
            showJamEnded('You left the Jam', 'Open the invite to join again.');
          } else {
            toast(host ? 'Jam ended' : 'You left the Jam', 'ok');
          }
          if (window.JAM_GUEST) window.syncJamPlayback?.({ active: false });
          else renderJam({ active: false });
        } catch (e) {
          toast(e.message, 'error');
        } finally {
          endBtn.disabled = false;
          endBtn.removeAttribute('aria-busy');
        }
      });
    }

    if (window.OPEN_JAM_ON_LOAD) openJamModal();
    loadJam();

    window.closeJamModal = closeJamModal;
    window.renderJam = renderJam;
    window.setJamLiveIndicator = setJamLiveIndicator;
  })();

  bindUiHandlers();

  window.showJamEnded = showJamEnded;
  window.leaveJam = leaveJam;
  window.doSignOut = doSignOut;
  window.selectedSerial = selectedSerial;
  window.selectedDeviceOnline = selectedDeviceOnline;
  window.loadDevices = loadDevices;
  window.playDirectLink = playDirectLink;
  window.submitPlayQuery = submitPlayQuery;
  window.playStartupReveal = playStartupReveal;
  window.showControls = showControls;
  window._applyDevices = _applyDevices;
  window.refreshAuth = refreshAuth;
  window.initPage = initPage;
  window.startProxyLogin = startProxyLogin;
  window.clearUiAfterPlaybackReset = clearUiAfterPlaybackReset;
  window.doClearAll = doClearAll;
  window.syncCustomDropdown = syncCustomDropdown;
  window.updateTriggerLabel = updateTriggerLabel;
  window.closeDropdown = closeDropdown;
})();

/* The device picker is built from divs. Its native <select> is display:none and the
   trigger was never focusable, so changing device had exactly one route: click it.
   This gives both instances the keyboard contract their appearance already promises.
   Choosing still fires the option's own click handler, so no selection logic is
   duplicated here — the keyboard is one more way in, not a second implementation. */
(() => {
  const PAIRS = [
    ['device-wrapper', 'device-trigger', 'device-menu'],
    ['device-sidebar-wrapper', 'device-sidebar-trigger', 'device-sidebar-menu'],
  ];

  for (const [wrapperId, triggerId, menuId] of PAIRS) {
    const wrapper = document.getElementById(wrapperId);
    const trigger = document.getElementById(triggerId);
    const menu = document.getElementById(menuId);
    if (!wrapper || !trigger || !menu) continue;

    trigger.setAttribute('role', 'button');
    trigger.setAttribute('tabindex', '0');
    trigger.setAttribute('aria-haspopup', 'listbox');
    trigger.setAttribute('aria-controls', menuId);
    menu.setAttribute('role', 'listbox');

    const items = () => [...menu.children];
    const isOpen = () => wrapper.classList.contains('open');

    // Every open path is a class toggle, whoever toggles it, so the state the
    // trigger reports is read off the wrapper rather than set alongside it.
    new MutationObserver(() => {
      const open = isOpen();
      trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (!open) items().forEach((o) => o.removeAttribute('aria-selected'));
    }).observe(wrapper, { attributes: true, attributeFilter: ['class'] });

    function focusItem(index) {
      const list = items();
      if (!list.length) return;
      const i = ((index % list.length) + list.length) % list.length;
      list.forEach((o, n) => {
        o.setAttribute('role', 'option');
        o.tabIndex = -1;
        o.setAttribute('aria-selected', String(n === i));
      });
      list[i].focus();
    }

    const selectedIndex = () => {
      const i = items().findIndex((o) => o.classList.contains('selected'));
      return i < 0 ? 0 : i;
    };

    trigger.addEventListener('keydown', (event) => {
      const keys = ['Enter', ' ', 'ArrowDown', 'ArrowUp'];
      if (!keys.includes(event.key)) return;
      event.preventDefault();
      wrapper.classList.add('open');
      focusItem(event.key === 'ArrowUp' ? items().length - 1 : selectedIndex());
    });

    menu.addEventListener('keydown', (event) => {
      const list = items();
      const at = list.indexOf(document.activeElement);
      if (at < 0) return;
      if (event.key === 'Enter' || event.key === ' ') {
        // Reuse the click path: offline and logged-out options guard themselves there.
        event.preventDefault();
        list[at].click();
        trigger.focus();
      } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp'
        || event.key === 'Home' || event.key === 'End') {
        event.preventDefault();
        const next = event.key === 'Home' ? 0
          : event.key === 'End' ? list.length - 1
            : at + (event.key === 'ArrowDown' ? 1 : -1);
        focusItem(next);
      } else if (event.key === 'Escape') {
        event.preventDefault();
        wrapper.classList.remove('open');
        trigger.focus();
      }
    });

    // Tabbing out of an open list closes it, the way the existing outside-click
    // handler closes a mouse session.
    wrapper.addEventListener('focusout', (event) => {
      if (isOpen() && !wrapper.contains(event.relatedTarget)) {
        wrapper.classList.remove('open');
      }
    });
  }
})();
