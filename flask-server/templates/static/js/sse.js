(function() {
  'use strict';
  // Historical filename/API retained for cached clients. Transport is finite
  // HTTP polling, never a persistent EventSource on threaded Waitress.

  const deviceEl = window.deviceEl || document.getElementById('device');
  let _evtSource = null;
  let _evtSourceSerial = '';
  let _livePollTimer = null;
  let _livePollIntervalMs = 0;
  let _lastHistoryVideoId = null;
  let _queueVersion = null;
  let _rafQueuedData = null;
  let _rafQueuedIndex = -1;
  let _rafPending = false;
  let _pollNowPlayingInFlight = false;
  let _pollNowPlayingRetry = false;
  let _pollNowPlayingTimer = null;
  let _pollNowPlayingDueAt = 0;
  let _pollGeneration = 0;
  let _pollController = null;
  const _seenPlaybackErrors = new Set();
  let _pollStopped = false;
  let _pollFailures = 0;
  let _background = false;
  let _lastProcessing = false;

  function state() { return window.__appState; }
  function storeQueue(index, json) {
    if (window.playbackStore) return window.playbackStore.queue(index, json);
    window._lastQueueIndex = state()._lastQueueIndex = index;
    if (json !== undefined) window._lastQueueJson = state()._lastQueueJson = json;
  }
  function pollingDelay() {
    return window.playbackStore ? window.playbackStore.pollDelay(_background, state().isPlaying,
      _lastProcessing, _pollFailures) : (_background ? 10000 : 3000);
  }
  function updatePollingCadence() {
    if (_pollStopped) return;
    const delay = pollingDelay();
    if (_livePollTimer && delay === _livePollIntervalMs) return;
    if (_livePollTimer) clearInterval(_livePollTimer);
    _livePollIntervalMs = delay;
    _livePollTimer = setInterval(pollNowPlaying, delay);
  }

  function handleNpUpdate(np) {
    const localMedia = arguments[1] === true;
    if (!np) return;
    const jam = np.jam_playback === true;
    if (window.jamPlaybackState?.active && !jam) return;
    if (!jam && window.browserPlayback && window.browserPlayback.mediaState) {
      const media = window.browserPlayback.mediaState(np);
      if (media) np = Object.assign({}, np, media);
    }
    const npVideoId = (np && np.video_id) || null;
    // Drop snapshots describing a track the user has already clicked away
    // from. The server needs a moment to catch up after each click, so during
    // a rapid A → B → C burst its in-flight SSE pushes and poll responses still
    // report A or B; applying them made the UI show C, then B, then C again,
    // and made the queue's selected-row highlight jump around. Volume is still
    // synced below because it is track-independent.
    if (window.playIntentSupersedes && window.playIntentSupersedes(npVideoId)) {
      if (np && np.volume !== undefined && np.volume !== null && window.syncVolume) {
        window.syncVolume(np.volume);
      }
      return;
    }
    if (!jam && !localMedia && window.playbackStore && !window.playbackStore.accept(np)) return;
    if (!jam && window.observeSharedOutput && window.observeSharedOutput(np) === false) return;
    window.updateAlexaControlState?.(jam ? {playback_output: 'jam'} : np);
    _lastProcessing = np.playback_processing === true;
    if (!jam && np.queue_version !== undefined && np.queue !== undefined) _queueVersion = np.queue_version;
    // The server agrees with local intent (or intent has expired): stop
    // outranking it, so a later genuine track change — the queue advancing on
    // its own, a voice command — is applied immediately.
    if (window.settlePlayIntent && npVideoId) window.settlePlayIntent(npVideoId);
    if (!jam && window._cacheNowPlaying) window._cacheNowPlaying(np);
    // Broadcast to other tabs via PWA BroadcastChannel
    if (!jam && window.broadcastNpUpdate && np && np.title) window.broadcastNpUpdate(np);
    if (window.checkLikedVersion) window.checkLikedVersion(np);
    if (!window.JAM_GUEST && npVideoId && npVideoId !== _lastHistoryVideoId) {
      _lastHistoryVideoId = npVideoId;
      if (window.loadHistory) setTimeout(window.loadHistory, 1500);
    }
    if (!jam && (np.playback_output !== 'phone' || (window.mobileOutputSelected && window.mobileOutputSelected(np))) && np.playing && window.selectedDeviceOnline && !window.selectedDeviceOnline()) {
      np = Object.assign({}, np, { playing: false });
    }
    if (np.volume !== undefined && np.volume !== null && window.syncVolume) window.syncVolume(np.volume);
    const errorKey = np.playback_error_id;
    if (np.playback_error && (!errorKey || !_seenPlaybackErrors.has(errorKey))) {
      if (errorKey) {
        _seenPlaybackErrors.add(errorKey);
        if (_seenPlaybackErrors.size > 64) _seenPlaybackErrors.delete(_seenPlaybackErrors.values().next().value);
      }
      var errType = (typeof np.playback_error === 'object') ? (np.playback_error.type || 'unknown') : 'unknown';
      var errMsg = (typeof np.playback_error === 'object') ? (np.playback_error.message || '') : np.playback_error;
      // 'buffering' is informational, not a failure: the watchdog is still
      // waiting on confirmation and hasn't given up. Showing it as an 'error'
      // toast (and flipping isPlaying off) would make a slow-but-successful
      // start look like a dead end. Terminal error types (dispatch_error,
      // timeout, unavailable, rate_limited, ...) keep the original behavior.
      var isTerminal = (typeof np.playback_error !== 'object') || np.playback_error.terminal !== false;
      if (!isTerminal) {
        if (window.toast) window.toast(errMsg, 'info');
      } else {
        state()._lastPlaybackError = { type: errType, message: errMsg };
        if (window.toast) window.toast(errMsg, 'error', 'Error code: ' + errType + ' - ' + errMsg, state()._lastPlayAttemptVideoId);
        state().isPlaying = false;
        state().lastActionIntent = false;
        if (window.progress && window.progress.cancelPending) window.progress.cancelPending();
        if (window.syncPlayPause) window.syncPlayPause();
      }
    }
    // A switch briefly reports the stopped source / preparing destination.
    // Keep its previous play icon without treating preparation as confirmation.
    const preserveHandoff = !jam && !!(window.preserveHandoffPlayback && window.preserveHandoffPlayback(np));
    // A paused track still has a title — keep showing it. Only a missing
    // title means there is genuinely nothing to display.
    if (np.title) {
      if (window.showNowPlaying) window.showNowPlaying(np);
      if (np.playing !== undefined) {
        const inGrace = (Date.now() - state().lastActionAt) < state().GRACE_MS;
        const serverPlaying = (np.playback_output !== 'phone' || (window.mobileOutputSelected && window.mobileOutputSelected(np))) && np.playing === true && np.playback_confirmed === true;
        const contradictsIntent = inGrace && state().lastActionIntent !== null && serverPlaying !== state().lastActionIntent;
        // Always feed snapshots to the play/pause waiter: it keys off fresh
        // revision/marker/sequence, and the server stages play-intents as
        // playing=true (pause-intents as playing=false), so a staging
        // snapshot can never falsely resolve the opposite direction's waiter.
        // Dropping snapshots here starved the waiter of exactly the freshness
        // markers it needs and left it hanging until timeout (stuck spinner).
        // Only the on-screen icon stays guarded during the grace window.
        if (window._notifyPlayPauseServerState) {
          window._notifyPlayPauseServerState(serverPlaying, np.state_updated_at || np.updated_at || np.confirmed_at, np.playback_revision, np.playback_confirmed, np.playback_processing);
        }
        if (!preserveHandoff && (!contradictsIntent || state().lastActionIntent === null) &&
            (serverPlaying || !inGrace || state().lastActionIntent === null)) {
          state().isPlaying = serverPlaying;
          if (window.syncPlayPause) window.syncPlayPause();
        }
      }
    } else {
      // Only clear the now-playing UI if we're not in a grace window where the
      // user just issued a play command (Alexa confirmation still pending).
      const inGrace = (Date.now() - state().lastActionAt) < state().GRACE_MS;
      const expectingPlay = inGrace && state().lastActionIntent === true;
      if (!expectingPlay) {
        if (window.showNowPlaying) window.showNowPlaying(null);
      }
      if (np.playing !== undefined) {
        const contradictsIntent = inGrace && state().lastActionIntent !== null && np.playing !== state().lastActionIntent;
        // Same split as above: the waiter always gets the snapshot; only the
        // icon update is grace-guarded.
        if (window._notifyPlayPauseServerState) {
          window._notifyPlayPauseServerState((np.playback_output !== 'phone' || (window.mobileOutputSelected && window.mobileOutputSelected(np))) && np.playing && np.playback_confirmed === true, np.state_updated_at || np.updated_at || np.confirmed_at, np.playback_revision, np.playback_confirmed, np.playback_processing);
        }
        if (!preserveHandoff && (!contradictsIntent || state().lastActionIntent === null) &&
            (!inGrace || state().lastActionIntent === null)) {
          state().isPlaying = (np.playback_output !== 'phone' || (window.mobileOutputSelected && window.mobileOutputSelected(np))) && np.playing === true && np.playback_confirmed === true;
          if (window.syncPlayPause) window.syncPlayPause();
        }
      }
    }
    if (window.updateQueuePlaying) window.updateQueuePlaying(state().isPlaying);
    if (window.progress) window.progress.update(np);
    window.syncLyricsBoundary?.(np);
    // Keep the legacy window mirror and the shared app state in lockstep.
    // Queue controls use appState while the SSE renderer historically used
    // window properties; letting those drift makes the reopened queue point
    // at a different row than the now-playing banner.
    var reportedQueueIndex = np.queue_index ?? -1;
    if (np.queue !== undefined && np.queue !== null) {
      _rafQueuedData = np.queue;
      // queue_index can arrive from an older SSE/poll response than the
      // now-playing track. Prefer the track identity whenever it is present;
      // this prevents the highlight from sticking to a different song after
      // playback changes.
      var reportedItem = (reportedQueueIndex >= 0 && reportedQueueIndex < np.queue.length)
        ? np.queue[reportedQueueIndex] : null;
      var resolvedIndex = (npVideoId && reportedItem && reportedItem.video_id === npVideoId)
        ? reportedQueueIndex
        : npVideoId ? np.queue.findIndex(function (item) {
            return item && item.video_id === npVideoId;
          }) : -1;
      var effectiveQueueIndex = resolvedIndex >= 0 ? resolvedIndex : reportedQueueIndex;
      storeQueue(effectiveQueueIndex);
      _rafQueuedIndex = effectiveQueueIndex;
      if (!_rafPending) {
        _rafPending = true;
        // requestAnimationFrame never fires while the tab is hidden, so a
        // background tab would queue the update and never flush it until
        // refocus — leaving the header/title stale. Use a timer fallback.
        const flush = () => {
          _rafPending = false;
          window.warmNextTrack?.(_rafQueuedData, _rafQueuedIndex);
          const qJson = JSON.stringify(_rafQueuedData);
          if (qJson !== window._lastQueueJson) {
            storeQueue(_rafQueuedIndex, qJson);
            if (window.showQueue) window.showQueue(_rafQueuedData, _rafQueuedIndex);
            // Also update the inline queue on the now-playing page if visible
            const npSection = document.getElementById('now-playing-section');
            if (npSection && !npSection.hidden && window.renderNpQueue) {
              window.renderNpQueue(_rafQueuedData, _rafQueuedIndex);
            }
            refreshQueueModalIfOpen();
            // Broadcast queue update to other tabs via PWA BroadcastChannel
            if (!jam && window.broadcastQueueUpdate) window.broadcastQueueUpdate(_rafQueuedData, _rafQueuedIndex);
          } else if (window.updateQueueActive) {
            window.updateQueueActive(_rafQueuedIndex);
            // Same queue, only the active index moved (natural advance). Keep
            // the mobile queue sheet's highlight in step too, exactly like the
            // queue-omitted branch below does.
            if (window.updateQueueModalActive) window.updateQueueModalActive(_rafQueuedIndex);
            const npSection = document.getElementById('now-playing-section');
            if (npSection && !npSection.hidden && window.renderNpQueue && window._lastQueueJson) {
              try { window.renderNpQueue(JSON.parse(window._lastQueueJson), _rafQueuedIndex); } catch(_) {}
            }
          }
        };
        if (document.hidden) setTimeout(flush, 0);
        else requestAnimationFrame(flush);
      }
    } else {
      // Queue omitted means only playback state changed. Resolve the active
      // row by the latest known video id as well, rather than trusting a
      // possibly stale queue_index from the device.
      var knownQueueJson = window._lastQueueJson || state()._lastQueueJson;
      if (npVideoId && knownQueueJson) {
        try {
          var knownQueue = JSON.parse(knownQueueJson);
          var reportedKnownItem = (reportedQueueIndex >= 0 && reportedQueueIndex < knownQueue.length)
            ? knownQueue[reportedQueueIndex] : null;
          var knownIndex = (reportedKnownItem && reportedKnownItem.video_id === npVideoId)
            ? reportedQueueIndex
            : knownQueue.findIndex(function (item) { return item && item.video_id === npVideoId; });
          if (knownIndex >= 0) {
            storeQueue(knownIndex);
            window.warmNextTrack?.(knownQueue, knownIndex);
          }
        } catch (_) {}
      }
      for (const id of ['np-queue-list', 'queue-list', 'queue-modal-body']) {
        const container = document.getElementById(id);
        if (container && container._lazyQueue && window._renderedQueueRows &&
            window._lastQueueIndex >= window._renderedQueueRows(container).length &&
            window._appendLazyQueueRows) {
          window._appendLazyQueueRows(container, window._lastQueueIndex + 11);
        }
      }
      if (window.updateQueueActive) window.updateQueueActive(window._lastQueueIndex);
      if (window.updateQueueModalActive) window.updateQueueModalActive(window._lastQueueIndex);
      // An unchanged queue is intentionally omitted by SSE when Alexa only
      // advances its active index. Desktop rows can be toggled in place, but
      // the mobile inline queue displays only the current-and-later slice, so
      // it must be advanced from the cached queue as well. renderNpQueue keeps
      // the desktop prefix intact and only rebuilds the shorter mobile slice.
      const npSection = document.getElementById('now-playing-section');
      if (npSection && !npSection.hidden && window.renderNpQueue && knownQueueJson) {
        try { window.renderNpQueue(JSON.parse(knownQueueJson), window._lastQueueIndex); } catch (_) {}
      }
    }
  }

  function refreshQueueModalIfOpen() {
    const overlay = document.getElementById('queue-modal-overlay');
    if (overlay && overlay.classList.contains('open') && window._renderQueueModal) {
      window._renderQueueModal();
    }
  }

  function connectSSE(background) {
    const serial = deviceEl.value;
    if (!serial) return;
    const wantBackground = !!background || document.hidden;
    if (_livePollTimer && _evtSourceSerial === serial && _background === wantBackground) return;
    stopSSE();
    _pollStopped = false;
    _background = wantBackground;
    _pollFailures = 0;
    _evtSourceSerial = serial;
    // Waitress is a threaded WSGI server: every EventSource connection pins
    // one worker, and rapid page reloads leave old streams alive until their
    // next heartbeat. Enough reloads starve normal API calls such as Search.
    // Short polling uses existing endpoint/state handling without holding a
    // worker between updates. Playback actions schedule faster one-off polls.
    // Background tabs keep polling at a slower rate (browsers throttle hidden
    // timers anyway) so the tab title / now-playing header still follows track
    // changes made by Alexa, auto-advance, or another tab. Stopping entirely
    // here left background tabs stuck on the old song until refocus.
    pollNowPlaying();
    updatePollingCadence();
  }

  function stopSSE() {
    _pollGeneration++;
    if (_pollController) _pollController.abort();
    _pollStopped = true;
    clearTimeout(_pollNowPlayingTimer);
    _pollNowPlayingTimer = null;
    _pollNowPlayingRetry = false;
    _queueVersion = null;
    if (_evtSource) { _evtSource.close(); _evtSource = null; }
    if (_livePollTimer) { clearInterval(_livePollTimer); _livePollTimer = null; }
    _evtSourceSerial = '';
    _livePollIntervalMs = 0;
  }

  async function pollNowPlaying() {
    if (window.jamPlaybackState?.active) return;
    const serial = deviceEl.value;
    if (!serial) return;
    if (_pollNowPlayingInFlight) {
      _pollNowPlayingRetry = true;
      return;
    }
    _pollNowPlayingInFlight = true;
    const generation = _pollGeneration;
    const intent = state()._playIntentSeq;
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    _pollController = controller;
    try {
      const sentAt = performance.now();
      const np = await window.api('/alexa/now_playing/?error_events=1&serial=' + encodeURIComponent(serial) + (_queueVersion === null ? '' : '&queue_version=' + encodeURIComponent(_queueVersion)), undefined, controller ? { signal: controller.signal } : undefined);
      if (generation !== _pollGeneration || serial !== deviceEl.value || intent !== state()._playIntentSeq) return;
      _pollFailures = 0;
      // The server samples position before the response reaches the browser.
      // Account for the return trip, bounded so a stalled poll can't seek.
      if (np.playback_output === 'alexa' && np.playing && np.playback_confirmed &&
          !np.playback_processing && !np.handoff_pending && Number.isFinite(np.position_ms)) {
        np.position_ms += Math.min(250, Math.max(0, performance.now() - sentAt) / 2);
      }
      handleNpUpdate(np);
      updatePollingCadence();
      if (window.refreshVolume) window.refreshVolume(false);
    } catch (_) {
      // Finite polling retries on the next tick or explicit user action.
      if (generation === _pollGeneration && serial === deviceEl.value && !(controller && controller.signal.aborted)) {
        _pollFailures++;
        updatePollingCadence();
      }
    } finally {
      if (_pollController === controller) _pollController = null;
      _pollNowPlayingInFlight = false;
      if (_pollNowPlayingRetry && !_pollStopped) {
        _pollNowPlayingRetry = false;
        schedulePollNowPlaying(300);
      }
    }
  }

  function schedulePollNowPlaying(delayMs) {
    // A command/media event needs fresh state, not a response begun before it.
    if (delayMs === 0 && _pollNowPlayingInFlight && _pollController) {
      _pollNowPlayingRetry = true;
      _pollController.abort();
    }
    const dueAt = Date.now() + delayMs;
    if (_pollNowPlayingTimer && _pollNowPlayingDueAt <= dueAt) return;
    clearTimeout(_pollNowPlayingTimer);
    _pollNowPlayingDueAt = dueAt;
    _pollNowPlayingTimer = setTimeout(() => {
      _pollNowPlayingTimer = null;
      _pollNowPlayingDueAt = 0;
      pollNowPlaying();
    }, delayMs);
  }

  // Restart live polling whenever the user comes back to the page. Mobile
  // browsers can restore a backgrounded tab (or bfcache entry) with
  // `document.hidden` still true when `visibilitychange`/`pageshow` fire, and
  // sometimes don't fire those events at all after a long background, leaving
  // the poller stopped and the player stuck on stale state. The `focus` event
  // is the reliable "you returned" signal, so all three paths reconnect —
  // `connectSSE` is idempotent, so this never double-polls.
  function reconnectPlayback() {
    if (!deviceEl.value) return;
    connectSSE();
    schedulePollNowPlaying(0);
  }

  document.addEventListener('visibilitychange', () => {
    // During a mixed service-worker cache update, `sse.js` can briefly run
    // alongside an older progress controller. Browsers may also expose the
    // #progress element as window.progress before player.js replaces it.
    if (window.progress && typeof window.progress.syncLoop === 'function') {
      window.progress.syncLoop();
    }
    // Flip the tab title immediately from the cached track; the poll below
    // then corrects it if the track actually changed while away.
    if (window.syncPageTitle) window.syncPageTitle();
    if (document.hidden) {
      // Drop to the slower background cadence instead of stopping: a hidden
      // tab must still learn about track changes (Alexa voice, auto-advance,
      // another tab) so its header/tab title stays current.
      reconnectPlayback();
    } else {
      reconnectPlayback();
      if (window.refreshVolume) window.refreshVolume(true);
    }
  });
  window.addEventListener('pagehide', stopSSE);
  // pageshow fires on bfcache restore / back-navigation too: reconnect even if
  // document.hidden is briefly true so the poller is never left stopped.
  window.addEventListener('pageshow', reconnectPlayback);
  window.addEventListener('focus', () => {
    reconnectPlayback();
    if (window.syncPageTitle) window.syncPageTitle();
    if (window.refreshVolume) window.refreshVolume(false);
  });

  if (deviceEl) {
    deviceEl.addEventListener('change', () => {
      if (deviceEl.value) {
        if (window.SERIAL_KEY) localStorage.setItem(window.SERIAL_KEY, deviceEl.value);
        if (window.selectedDeviceOnline && !window.selectedDeviceOnline() && window.toast) {
          window.toast('That device is offline. Commands may not reach it.', 'error');
        }
        connectSSE();
        if (window.refreshVolume) window.refreshVolume(true);
      }
    });
  }

  window.handleNpUpdate = handleNpUpdate;
  window.refreshQueueModalIfOpen = refreshQueueModalIfOpen;
  window.connectSSE = connectSSE;
  window.stopSSE = stopSSE;
  window.pollNowPlaying = pollNowPlaying;
  window.schedulePollNowPlaying = schedulePollNowPlaying;
})();
