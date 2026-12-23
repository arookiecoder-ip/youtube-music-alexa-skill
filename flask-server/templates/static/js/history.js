(function () {
  'use strict';
  const state = window.__appState = window.__appState || {};
  if (state._loggedIn === undefined) state._loggedIn = false;
  if (state._historyCache === undefined) state._historyCache = [];
  // Track whether the history fetch has resolved at least once. Distinguishes
  // "still loading" (show skeleton) from "loaded empty" (show the actual
  // empty state). Flipped by `loadHistory` on either outcome.
  if (state._historyLoaded === undefined) state._historyLoaded = false;

let historyRevision = 0;
async function loadHistory() {
  if (!state._loggedIn || window.JAM_GUEST) return;
  const revision = ++historyRevision;
  try {
    const history = await api('/history/?limit=100');
    if (revision !== historyRevision) return;
    if (!Array.isArray(history)) throw new Error('Unexpected history response');
    state._historyCache = history.filter(e => e && e.video_id);
    state._historyError = '';
  } catch (error) {
    if (revision !== historyRevision) return;
    state._historyError = error.status === 403
      ? 'Connect YouTube Music to view history.' : 'Could not refresh history.';
    if (error.status === 403) state._historyCache = [];
  }
  state._historyLoaded = true;
  syncHistoryTriggerVisibility();
  const page = document.getElementById('history-page');
  if (page && !page.hidden) renderHistoryModalList(state._historyCache);
}

function _historyDateBucket(now, playedAt) {
  const today = new Date(now * 1000);
  today.setHours(0, 0, 0, 0);
  const todaySec = today.getTime() / 1000;
  const yesterdayStart = todaySec - 86400;
  const dayOfWeek = today.getDay();
  const mondayOffset = dayOfWeek === 0 ? 6 : dayOfWeek - 1;
  const weekStart = todaySec - mondayOffset * 86400;
  if (playedAt >= todaySec) return 'Today';
  if (playedAt >= yesterdayStart) return 'Yesterday';
  if (playedAt >= weekStart) return 'This Week';
  return 'Older';
}

function syncHistoryTriggerVisibility() {
  const show = state._loggedIn && !window.JAM_GUEST;
  document.getElementById('history-modal-btn').hidden = !show;
}

function _buildHistoryRow(entry) {
  const el = document.createElement('div');
  el.className = 'history-item';
  el.dataset.videoId = entry.video_id || '';
  el._songContextTrack = {
    video_id: entry.video_id || '',
    title: entry.title || '',
    artist: entry.artist || '',
    thumbnail: entry.thumbnail_url || '',
    duration: entry.duration || '',
    duration_seconds: entry.duration_seconds || 0
  };

  const thumbHtml = entry.thumbnail_url
    ? `<img class="queue-thumb" src="${escHtml(entry.thumbnail_url)}" alt="" loading="lazy" onload="this.classList.add('loaded')">`
    : `<div class="queue-thumb history-thumb-placeholder">
         <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
           <path d="M12 3v10.55A4 4 0 1 0 14 17V7h4V3h-6z"/>
         </svg>
       </div>`;

  var isLikedHistory = typeof _playlistsData !== 'undefined' && _playlistsData.liked_songs && _playlistsData.liked_songs.includes(entry.video_id);
  var duration = window.formatTrackDuration ? window.formatTrackDuration(entry) : '';
  var heartSvgHistory = isLikedHistory
    ? '<svg viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11h11.28a2 2 0 0 0 2-1.7l1.38-9a2 2 0 0 0-2-2.3zM7 22H4a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2h3"/></svg>'
    : '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11h11.28a2 2 0 0 0 2-1.7l1.38-9a2 2 0 0 0-2-2.3zM7 22H4a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2h3"/></svg>';
  el.innerHTML = `
    ${thumbHtml}
    <div class="queue-info">
      <div class="queue-title">${escHtml(entry.title || 'Unknown title')}</div>
      <div class="queue-artist">${window.artistLinksHtml(entry.artist, Array.isArray(entry.artists) && entry.artists.length
        ? entry.artists.map(a => (a && (a.id || a.browseId || a.channelId || a.channel_id)) || '')
        : (entry.channelId || entry.channel_id || ''), entry.video_id || entry.videoId || '')}${entry.play_count > 1 ? '<span class="play-count-badge">\u00d7' + entry.play_count + '</span>' : ''}</div>
    </div>
    ${duration ? `<span class="track-duration">${escHtml(duration)}</span>` : ''}
    <button class="result-like-btn history-like-btn${isLikedHistory ? ' liked' : ''}" type="button" title="${isLikedHistory ? 'Unlike' : 'Like'}">${heartSvgHistory}</button>
  `;

  // Artist name clicks: navigate on desktop (stopping the row's play
  // action); on mobile let the tap fall through so it still plays the row.
  window.wireArtistLinks(el);

  // Like button: stop propagation to prevent history item's play action
  var historyLikeBtn = el.querySelector('.history-like-btn');
  if (historyLikeBtn) {
    historyLikeBtn.addEventListener('click', function(e) {
      e.stopPropagation();
      // History rows carry thumbnail_url; toggleLike expects .thumbnail.
      if (typeof toggleLike === 'function') toggleLike({
        video_id: entry.video_id,
        title: entry.title || '',
        artist: entry.artist || '',
        thumbnail: entry.thumbnail_url || '',
      }, this);
    });
  }

  if (entry.history_id) {
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.textContent = '×';
    remove.className = 'result-like-btn';
    remove.title = 'Remove this listen from history';
    remove.setAttribute('aria-label', remove.title);
    remove.addEventListener('click', async (event) => {
      event.stopPropagation();
      if (!window.confirm('Remove this listen from YouTube Music history?')) return;
      remove.disabled = true;
      try {
        const result = await window.apiDelete('/history/' + encodeURIComponent(entry.video_id),
          { history_id: entry.history_id });
        if (!result.ok) throw new Error('Removal was not confirmed');
        state._historyCache = state._historyCache.filter(row => row.history_id !== entry.history_id);
      } catch (error) {
        if (window.toast) window.toast(error.message, 'error');
      } finally {
        remove.disabled = false;
        await loadHistory();
      }
    });
    el.appendChild(remove);
  }
  el.addEventListener('click', () => {
    playFromQueue({
      video_id: entry.video_id,
      title: entry.title || '',
      artist: entry.artist || '',
      thumbnail: entry.thumbnail_url || '',
    });
  });
  return el;
}

function _renderHistorySkeletonRow() {
  return '<div class="history-skeleton-row" aria-hidden="true">' +
    '<span class="skeleton-square"></span>' +
    '<span class="history-skeleton-info">' +
      '<span class="skeleton-line skeleton-line-title"></span>' +
      '<span class="skeleton-line skeleton-line-artist"></span>' +
    '</span>' +
    '<span class="skeleton-line history-skeleton-duration"></span>' +
    '<span class="skeleton-line history-skeleton-like"></span>' +
  '</div>';
}

function _renderHistorySkeletonBucket(rows) {
  return '<div class="history-skeleton-bucket">' +
    '<span class="skeleton-line skeleton-line-heading"></span>' +
    _renderHistorySkeletonRow().repeat(rows) +
  '</div>';
}

function renderHistoryPageSkeleton(body) {
  // Real pages bucket rows by Today / Yesterday / This Week / Older. Until
  // the data lands, we can’t know the exact split; show two buckets (Today +
  // Yesterday) with sizes that approximate a typical browsing session.
  body.innerHTML = '' +
    '<div class="history-page-skeleton" role="status" aria-label="Loading listening history">' +
      _renderHistorySkeletonBucket(6) +
      _renderHistorySkeletonBucket(4) +
    '</div>';
}

function renderHistoryModalList(history) {
  const body = document.getElementById('history-page-body');
  const items = Array.isArray(history) ? history.filter(e => e && e.video_id) : [];
  if (!body) return;
  body.replaceChildren();
  if (state._historyError) {
    const retry = document.createElement('button');
    retry.className = 'history-page-empty';
    retry.textContent = state._historyError + ' Retry';
    retry.onclick = loadHistory;
    body.appendChild(retry);
    if (!items.length) return;
  }
  if (items.length === 0) {
    // Until the first fetch resolves we cannot tell "empty" apart from
    // "still loading". Render a content-shaped skeleton (matching real
    // .history-list rows) so the page doesn't flash a stray "No listening
    // history yet" message during the initial load.
    if (!state._historyLoaded) {
      renderHistoryPageSkeleton(body);
      return;
    }
    body.innerHTML = '<div class="history-page-empty">No listening history yet</div>';
    return;
  }
  const now = Date.now() / 1000;
  const buckets = new Map();
  for (const entry of items) {
    const label = entry.played || (entry.played_at > 0 ? _historyDateBucket(now, entry.played_at) : 'Recent listens');
    if (!buckets.has(label)) buckets.set(label, []);
    buckets.get(label).push(entry);
  }
  const list = document.createElement('div');
  list.className = 'history-list';
  for (const [label, group] of buckets) {
    const header = document.createElement('div');
    header.className = 'history-date-header';
    header.textContent = label;
    list.appendChild(header);
    for (const entry of group) list.appendChild(_buildHistoryRow(entry));
  }
  body.appendChild(list);
}

(function () {
  const page = document.getElementById('history-page');
  const openBtn = document.getElementById('history-modal-btn');

  function openHistoryPage(fromRoute) {
    renderHistoryModalList(state._historyCache);
    page.hidden = false;
  }

  function closeHistoryPage() {
    page.hidden = true;
    if (window.getRoute() === '#history') {
      // Switch to home view directly — skip navigateTo to avoid a full
      // route re-render that would flash blank and reload data.
      document.body.classList.remove('history-route');
      if (window.__route !== undefined) window.__route = '#home';
      if (window.history && window.history.replaceState) {
        window.history.replaceState(null, '', '/home');
      }
      var home = document.getElementById('home-section');
      if (home && window.__appState && window.__appState._homeLoaded) {
        home.hidden = false;
      }
      var idleHero = document.getElementById('idle-hero');
      if (idleHero) idleHero.hidden = true;
      if (typeof syncUiState === 'function') syncUiState();
    }
  }

  openBtn.addEventListener('click', () => window.navigateTo('#history'));
  window._closeHistoryModal = closeHistoryPage;
  window.openHistoryPage = openHistoryPage;
  if (window.getRoute() === '#history') openHistoryPage(true);
})();

/* ---- Recommendations (blank-state, mixed history + discovery) ---- */

  window.loadHistory = loadHistory;
  window.renderHistoryModalList = renderHistoryModalList;
  window.syncHistoryTriggerVisibility = syncHistoryTriggerVisibility;
  window._buildHistoryRow = _buildHistoryRow;
})();
