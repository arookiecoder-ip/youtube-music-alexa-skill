(function () {
  'use strict';
  const state = window.__appState = window.__appState || {};
  if (state._resultsOpen === undefined) state._resultsOpen = false;
  if (state._currentVideoId === undefined) state._currentVideoId = '';
  if (state._hasTrack === undefined) state._hasTrack = false;
  if (state._searchCategorized === undefined) state._searchCategorized = {};
  if (state._activeCategory === undefined) state._activeCategory = 'songs';
  if (state._resultsPage === undefined) state._resultsPage = {};
  if (state._searchSeq === undefined) state._searchSeq = 0;
  if (state._searchPreservePreviousView === undefined) state._searchPreservePreviousView = false;
  if (state._searchPreviousViewVisible === undefined) state._searchPreviousViewVisible = false;
  if (state._searchPreviousHomeVisible === undefined) state._searchPreviousHomeVisible = false;
  if (state._searchPreviousRoute === undefined) state._searchPreviousRoute = '';
  if (state._searchHandoffQuery === undefined) state._searchHandoffQuery = '';
  if (state._searchHandoffData === undefined) state._searchHandoffData = null;
  if (state._searchHandoffSeq === undefined) state._searchHandoffSeq = 0;
  if (state._searchSourceRoute === undefined) state._searchSourceRoute = '';
  if (state._searchSourceScrollY === undefined) state._searchSourceScrollY = null;

const RESULTS_PER_PAGE = 10;

async function runSearch(query, options) {
  // Paint a skeleton that mirrors the real "All" results layout: a Top Result
  // hero card, a Songs shelf with 4 rows, then horizontal artist, album and
  // playlist shelves. Reusing the same geometry as the final render avoids
  // layout shift.
  function renderSearchLoadingState() {
    // The hero is almost always a song (a video Top result is promoted to its
    // song version before render), and a song hero shows a single Play button
    // — not the two-button Shuffle/Radio pair of an artist hero.
    const hero =
      '<div class="search-skeleton-hero" aria-hidden="true">' +
        '<div class="search-skeleton-hero-art"></div>' +
        '<div class="search-skeleton-hero-copy">' +
          '<div class="search-skeleton-line search-skeleton-hero-title"></div>' +
          '<div class="search-skeleton-line search-skeleton-hero-subtitle"></div>' +
          '<div class="search-skeleton-hero-actions">' +
            '<span class="search-skeleton-btn"></span>' +
          '</div>' +
        '</div>' +
      '</div>';

    // Mirrors .result-item-inner: thumb + title/subtitle + duration + the
    // like/queue/more trailing actions.
    let songRows = '';
    for (let i = 0; i < 4; i++) {
      songRows += '<div class="search-skeleton-row" aria-hidden="true">' +
        '<span class="search-skeleton-thumb"></span>' +
        '<span class="search-skeleton-copy"><span class="search-skeleton-line search-skeleton-line-title"></span><span class="search-skeleton-line search-skeleton-line-subtitle"></span></span>' +
        '<span class="search-skeleton-duration"></span>' +
        '<span class="search-skeleton-row-actions">' +
          '<span class="search-skeleton-action"></span>' +
          '<span class="search-skeleton-action"></span>' +
          '<span class="search-skeleton-action search-skeleton-action-more"></span>' +
        '</span>' +
      '</div>';
    }

    function shelfHead(label, withControls) {
      // Artist/album/playlist shelves render as .hscroll-sections whose head
      // carries the prev/next scroll controls; the plain Songs head does not.
      const controls = withControls
        ? '<span class="search-skeleton-controls" aria-hidden="true">' +
          '<span class="search-skeleton-arrow"></span>' +
          '<span class="search-skeleton-arrow"></span>' +
        '</span>'
        : '';
      return '<div class="search-skeleton-section-head' + (withControls ? ' with-controls' : '') + '" aria-hidden="true">' +
        '<span>' + escHtml(label) + '</span>' + controls + '</div>';
    }
    function shelf(roundArt) {
      let cards = '';
      for (let i = 0; i < 6; i++) {
        cards += '<div class="search-skeleton-card" aria-hidden="true">' +
          '<div class="search-skeleton-card-art' + (roundArt ? ' round' : '') + '"></div>' +
          '<div class="search-skeleton-line search-skeleton-card-title"></div>' +
          '<div class="search-skeleton-line search-skeleton-card-sub"></div>' +
        '</div>';
      }
      return '<div class="search-skeleton-shelf">' + cards + '</div>';
    }

    return '<div class="search-results-skeleton" role="status" aria-live="polite" aria-label="Loading search results">' +
      hero +
      shelfHead('Songs', false) +
      songRows +
      shelfHead('Artists', true) +
      shelf(true) +
      shelfHead('Albums', true) +
      shelf(false) +
      shelfHead('Playlists', true) +
      shelf(false) +
    '</div>';
  }
  options = options || {};
  query = String(query || '').trim();
  if (!query) {
    if (window.navigateTo) window.navigateTo('#home');
    return;
  }
  // User actions only select the route. The route handler owns the fetch, so
  // submissions, direct links, and Back/Forward all execute exactly once.
  if (!options.fromRoute) {
    // Capture the pre-navigation view before the router synchronously applies
    // the new Search URL. Enter/button submissions use this branch, so this
    // snapshot is what lets the shell keep Home visible during the request.
    const previousHome = document.getElementById('home-section');
    state._searchPreviousHomeVisible = !!(previousHome && !previousHome.hidden);
    const currentRoute = window.getRoute ? (window.getRoute() || '#home') : '#home';
    // A failed Search keeps the durable Search URL active while the source
    // page remains visible. Reuse that original source route on retry instead
    // of treating the current #search route as a new source page.
    state._searchPreviousRoute = currentRoute.indexOf('#search?') === 0 && state._searchPreviousRoute
      ? state._searchPreviousRoute
      : currentRoute;
    // Remember where the page was scrolled when the search started. Returning
    // to that route after the Results handoff restores this offset; without it
    // the router's destination-scoped scroll reset leaves the source page at
    // the top, which reads as the page having been pushed down.
    if (currentRoute.indexOf('#search?') !== 0) {
      state._searchSourceRoute = currentRoute;
      state._searchSourceScrollY = window.scrollY;
    }
    state._searchPreviousViewVisible = ['home-section', 'jam-home-section', 'recs-section',
      'artist-section', 'artist-songs-section', 'history-page',
      'collection-detail-page', 'explore-page', 'mood-page', 'library-page'].some(id => {
        const el = document.getElementById(id);
        return el && !el.hidden;
      });
    state._searchPreservePreviousView = state._searchPreviousViewVisible;
    if (window.syncUiState) window.syncUiState();
    // Do not change the durable route yet. Fetch on the page the user is
    // currently viewing, then perform one atomic route/results handoff after
    // the response arrives. This prevents the router from briefly rendering
    // Home or an empty Search shell while Artist/Playlist/History/etc. is still
    // the visible source page.
    if (window.navigateTo && window.__spaRouteCodec) {
      return runSearch(query, { fromRoute: true, deferRouteHandoff: true });
    }
    return;
  }
  if (window.closeSearchSuggestions) window.closeSearchSuggestions();
  const handoffData = state._searchHandoffSeq === state._searchSeq &&
    state._searchHandoffQuery === query
    ? state._searchHandoffData
    : null;
  if (handoffData !== null) {
    state._searchHandoffQuery = '';
    state._searchHandoffData = null;
    state._searchHandoffSeq = 0;
  }
  const mySeq = ++state._searchSeq;
  const resultsSection = document.getElementById('results-section');
  const alreadyOnResults = !!(state._resultsOpen && resultsSection && !resultsSection.hidden);
  // The route changes synchronously before this request starts. Mark the
  // search as pending immediately so the shell can restore the view that was
  // visible before navigation instead of painting an empty Results page.
  state._searchPreservePreviousView = state._searchPreviousViewVisible && !alreadyOnResults;
  if (window.syncUiState) window.syncUiState();
  // Clear stale results so the previous search's data is never shown once
  // the new results do land.
  state._searchCategorized = {};
  // If the user left an earlier Results route, its hidden list is stale and
  // must not flash when this search opens the Results shell. Keep old rows only
  // for an intentional re-search while Results is already the visible page.
  if (!alreadyOnResults) {
    const staleList = document.getElementById('results-list');
    if (staleList) staleList.innerHTML = '';
  }

  // Stay on whatever the user is currently looking at (Home, Artist, an
  // already-open Results page, ...) while the request is in flight, and only
  // switch to the Results page once data has actually arrived -- the top
  // progress bar is the only loading feedback until then, instead of flashing
  // an empty Results page first.
  //
  // The one exception is a bare cold-load direct link to #search?q=... with
  // nothing else rendered yet (no Home/Artist/etc. section visible): waiting
  // there would leave the user staring at a blank page instead of any content,
  // which is worse than a Results page with a spinner, so that case still
  // opens immediately as before.
  const anyOtherViewVisible = ['home-section', 'jam-home-section', 'recs-section',
    'artist-section', 'artist-songs-section', 'history-page',
    'collection-detail-page', 'explore-page', 'mood-page', 'library-page'].some(id => {
      const el = document.getElementById(id);
      return el && !el.hidden;
    });

  const coldDirectSearch = options.fromRoute && !options.deferRouteHandoff &&
    !alreadyOnResults && !anyOtherViewVisible;
  let coldSearchSkeletonRendered = false;
  if (!alreadyOnResults && coldDirectSearch) {
    openResults({ fromRoute: true });
  }
  // Cold direct URLs have no previous page to keep visible. Paint a stable
  // results skeleton immediately instead of leaving the results list empty
  // while the search request is in flight. In-app searches deliberately keep
  // their source page mounted, so they continue to use the top progress bar
  // without replacing the current content.
  if (!alreadyOnResults && coldDirectSearch) {
    const loadingList = document.getElementById('results-list');
    if (loadingList) {
      loadingList.innerHTML = renderSearchLoadingState();
      coldSearchSkeletonRendered = true;
    }
  }
  // Note: deliberately NOT clearing #results-list here. Whatever is
  // currently on screen (the previous search's results, or the page the user
  // was on) stays visible -- with only the top progress bar as feedback --
  // until the new data arrives and renderResults() swaps the content in one
  // shot. Clearing first would show a blank page for the duration of the
  // request, which is exactly the flicker this is meant to avoid.
  if (window.startTopProgress) window.startTopProgress();
  toast('Searching \u201c' + query + '\u201d\u2026');
  try {
    const data = handoffData || await api('/alexa/search/?q=' + encodeURIComponent(query));
    if (mySeq !== state._searchSeq) return;   // a newer search (or a route change) won
    if (options.deferRouteHandoff && window.navigateTo && window.__spaRouteCodec) {
      // The request completed while the original page was still mounted.
      // Carry its response through the route handler so Search opens without
      // issuing a second request or exposing an intermediate Home view.
      state._searchHandoffQuery = query;
      state._searchHandoffData = data || {};
      state._searchHandoffSeq = mySeq;
      try {
        window.navigateTo(window.__spaRouteCodec.searchRoute(query));
      } finally {
        // The synchronous route handler consumes this payload. If navigation
        // is interrupted or throws before consumption, do not let stale data
        // satisfy a later identical search.
        if (state._searchHandoffSeq === mySeq) {
          state._searchHandoffQuery = '';
          state._searchHandoffData = null;
          state._searchHandoffSeq = 0;
        }
      }
      return;
    }
    state._searchPreservePreviousView = false;
    state._searchPreviousViewVisible = false;
    state._searchPreviousHomeVisible = false;
    state._searchPreviousRoute = '';

    if (window.completeTopProgress) window.completeTopProgress();
    state._searchCategorized = data || {};
    const totalItems = (data.songs?.length || 0) + (data.artists?.length || 0) + (data.albums?.length || 0) + (data.playlists?.length || 0);
    if (!state._resultsOpen) openResults({ fromRoute: true });
    const list = document.getElementById('results-list');
    if (!totalItems) {
      toast('No results found.', 'error');
      if (list) list.innerHTML = '<div class="results-empty-state">No results found for your search.</div>';
      resetResultsScroll();
      return;
    }
    state._resultsPage = { songs: 0, artists: 0, albums: 0, playlists: 0 };
    state._activeCategory = 'all';
    document.querySelectorAll('.results-tab').forEach(t => t.classList.toggle('active', t.dataset.category === state._activeCategory));
    renderResults();
    // A second search can update an already-open Results view without calling
    // openResults(), so reset the destination scroll after every response—not
    // only during the first Home-to-Results handoff.
    resetResultsScroll();
    // On mobile, collapse the expanded search panel once results are ready.
    // Desktop has no mobile-search-open class, so its layout stays unchanged.
    document.body.classList.remove('mobile-search-open');
    toast(totalItems + ' results', 'ok');
  } catch (e) {
    if (mySeq === state._searchSeq) {
        // Keep the captured previous view on a failed search too; never invent
      // Home as the fallback for an Artist page or a cold-load deep link.
      state._searchPreservePreviousView = state._searchPreviousViewVisible;
      if (window.syncUiState) window.syncUiState();
      // Keep the source marker while the Search URL remains active so a retry
      // still knows which page must stay mounted. A real route change calls
      // deactivateSearchResults(), which clears these fields.
      if (window.abortTopProgress) window.abortTopProgress();
      toast(e.message, 'error');
      // Only show the inline error state if the results page is already the
      // active view (or was opened as the cold-load fallback above). If the
      // user was left on their previous page, forcing a navigation to an
      // error screen they never asked for would be worse than the toast alone.
      if (state._resultsOpen || coldSearchSkeletonRendered) {
        const list = document.getElementById('results-list');
        if (list) list.innerHTML = '<div class="results-empty-state results-error-state">Search failed. Please try again.</div>';
      }
    }
  }
}

function resetResultsScroll() {
  window.scrollTo(0, 0);
  document.documentElement.scrollTop = 0;
  document.body.scrollTop = 0;
  const main = document.querySelector('main');
  if (main) main.scrollTop = 0;
  const section = document.getElementById('results-section');
  if (section) section.scrollTop = 0;
  const list = document.getElementById('results-list');
  if (list) list.scrollTop = 0;
}

function openResults(options) {
  options = options || {};
  state._searchPreservePreviousView = false;
  if (window.closeSearchSuggestions) window.closeSearchSuggestions();
  // Legacy callers still get a durable Search URL. Route-owned calls have
  // already selected it and must not navigate again.
  if (!options.fromRoute && window.getRoute && window.navigateTo &&
      window.getRoute().indexOf('#search?') !== 0) {
    const query = document.getElementById('query').value.trim();
    if (query && window.__spaRouteCodec) {
      window.navigateTo(window.__spaRouteCodec.searchRoute(query));
    }
  }
  const section = document.getElementById('results-section');
  // The queue column collapses while results are showing; the compact player
  // takes over at the bottom.
  const mainEl = document.querySelector('main');
  const queueSection = document.getElementById('queue-section');
  clearTimeout(section._hideTimer);
  clearTimeout(section._showTimer);
  // Views swap, they don't stack. We hide the underlying page content so the search results
  // behave as a standalone page instead of a side column or popup overlay.
  const viewsToHide = ['home-section', 'jam-home-section', 'recs-section',
    'artist-section', 'artist-songs-section', 'history-page'];
  viewsToHide.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.hidden = true;
  });
  // Same for the playlist detail view: it sits above the content area (z-210),
  // so results rendered behind it would be invisible until manually closed.
  ['explore-page',
    'mood-page', 'library-page'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.hidden = true;
  });
  const collectionPage = document.getElementById('collection-detail-page');
  if (collectionPage) collectionPage.hidden = true;
  animatePlaySectionLayout(() => {
    state._resultsOpen = true;
    // The old route shell was preserved while this request loaded. Results
    // now own the shell styling, so switch route classes at the same handoff
    // as visibility/layout rather than leaving Artist/Explore/Library styles
    // attached to the Results screen.
    if (window.syncRouteClasses) {
      window.syncRouteClasses(window.getRoute ? window.getRoute() : '#search?');
    }
    mainEl.classList.remove('has-queue');
    queueSection.classList.remove('is-visible');
    queueSection.hidden = true;
    // The router skips its normal route scroll reset while a pending search
    // keeps Home mounted. Results are positioned after their content is
    // rendered, so the old page never visibly jumps during the request.
    section.hidden = false;
    syncUiState();
  });
  section._showTimer = setTimeout(() => {
    requestAnimationFrame(() => {
      if (state._resultsOpen && !section.hidden) section.classList.add('is-visible');
    });
  }, 120);
}

function deactivateSearchResults() {
  // Route changes can happen while a request or close animation is running.
  // Invalidate both so a late response cannot reopen Search over Home or a
  // media-detail screen selected through Back/Forward.
  state._searchSeq++;
  state._searchPreservePreviousView = false;
  state._searchPreviousHomeVisible = false;
  state._searchPreviousViewVisible = false;
  state._searchPreviousRoute = '';
  state._searchHandoffQuery = '';
  state._searchHandoffData = null;
  state._searchHandoffSeq = 0;
  state._resultsOpen = false;
  const section = document.getElementById('results-section');
  if (section) {
    clearTimeout(section._hideTimer);
    clearTimeout(section._showTimer);
    section.classList.remove('is-visible');
    section.hidden = true;
  }
  document.body.style.removeProperty('--search-theme-image');
  document.body.classList.remove('search-art-themed');
}

function playSearchPlaylist(playlistId) {
  playlistId = String(playlistId || '').trim();
  if (!playlistId || !window.api) return;
  // Search may expose the Music browse id (VL...) instead of the underlying
  // playlist id expected by the playback endpoint.
  if (playlistId.indexOf('VL') === 0) playlistId = playlistId.slice(2);

  const serial = window.selectedSerial ? window.selectedSerial() : '';
  if (!serial) {
    if (window.toast) window.toast('Select an Alexa device before playing', 'warning');
    return;
  }

  const request = window.playCollection
    ? window.playCollection([], { playlistId: playlistId, openPlaybackPage: true })
    : window.api('/alexa/play/', {
        serial: serial,
        query: 'https://music.youtube.com/playlist?list=' + playlistId
      });
  request.catch(function (err) {
    if (window.toast) {
      window.toast((err && err.message) || 'Could not start playlist playback', 'error');
    }
  });
}

function closeResults() {
  if (!state._resultsOpen) return;
  const section = document.getElementById('results-section');
  // Fade the results panel out smoothly, then collapse it and show the queue.
  section.classList.remove('is-visible');
  clearTimeout(section._showTimer);
  clearTimeout(section._hideTimer);
  document.body.style.removeProperty('--search-theme-image');
  document.body.classList.remove('search-art-themed');

  // If a queue will be restored, pre-add has-queue BEFORE removing results-open
  // so the grid columns stay at 1fr 1fr (no shrink-then-expand bounce).
  let queue = [];
  try { queue = JSON.parse(state._lastQueueJson || '[]'); } catch (_) {}
  const willShowQueue = queue.length > 1;
  if (willShowQueue) {
    document.querySelector('main').classList.add('has-queue');
  }

  // Wait for the CSS opacity/transform transition (~280ms) before hiding.
  section._hideTimer = setTimeout(() => {
    animatePlaySectionLayout(() => {
      state._resultsOpen = false;
      section.hidden = true;
      syncUiState();
      if (window.getRoute && window.navigateTo && window.getRoute().indexOf('#search?') === 0) {
        window.navigateTo('#home');
      }
      if (typeof window.renderRoute === 'function') window.renderRoute();
      // Replay the player's reveal animation so enlarging from the compact player
      // slides the full player in instead of popping it.
      if (state._hasTrack) {
        const player = document.querySelector('.player-section');
        player.classList.remove('is-collapsed');
        player.classList.remove('is-visible');
        void player.offsetHeight;
        player.classList.add('is-visible');
      }
      // Bring the queue panel back after results have faded out.
      try { showQueue(queue, state._lastQueueIndex); } catch (_) {}
    });
  }, 300);
}

function _categoryTitle(item, cat) {
  if (cat === 'artists') return item.name || '';
  if (cat === 'albums') return item.title || '';
  if (cat === 'playlists') return item.title || '';
  return '';
}

function _createSongElement(item, existingThumbsById) {
    const wrapper = document.createElement('div');
    wrapper.className = 'result-swipe-wrapper';
    wrapper.dataset.videoId = item.video_id;
    wrapper._songContextTrack = item;

    wrapper.innerHTML = `
      <div class="result-swipe-underlay underlay-play-next">
        <svg viewBox="0 0 24 24" fill="currentColor"><path d="M4 5v14l11-7L4 5zm13 0v14h3V5h-3z"/></svg>
        Play next
      </div>
      <div class="result-swipe-underlay underlay-add-queue">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>
        Add to queue
      </div>
    `;

    const isCurrent = item.video_id === state._currentVideoId;
    const inner = document.createElement('div');
    inner.className = 'result-item-inner' + (isCurrent ? ' active' : '');

    const reusableImg = item.thumbnail && existingThumbsById && existingThumbsById.get(item.video_id);
    const sameUrl = reusableImg && reusableImg.src === item.thumbnail;
    const thumbHtml = sameUrl
      ? `<div class="result-thumb-slot"></div>`
      : item.thumbnail
        ? `<img class="result-thumb" src="${escHtml(item.thumbnail)}" alt="" loading="lazy" onload="this.classList.add('loaded')">`
        : `<div class="result-thumb"></div>`;

    const queueAddSvg = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>`;
    const moreSvg = `<svg viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg>`;

    const isLiked = typeof _playlistsData !== 'undefined' && _playlistsData.liked_songs && _playlistsData.liked_songs.includes(item.video_id);
    const duration = window.formatTrackDuration ? window.formatTrackDuration(item) : '';
    const heartSvg = isLiked 
      ? `<svg viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11h11.28a2 2 0 0 0 2-1.7l1.38-9a2 2 0 0 0-2-2.3zM7 22H4a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2h3"/></svg>`
      : `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11h11.28a2 2 0 0 0 2-1.7l1.38-9a2 2 0 0 0-2-2.3zM7 22H4a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2h3"/></svg>`;

    inner.innerHTML = `
      ${thumbHtml}
      <div class="result-info">
        <div class="result-title">${escHtml(item.title)}</div>
        <div class="result-artist">${window.artistLinksHtml(item.artist, Array.isArray(item.artists) && item.artists.length
          ? item.artists.map(a => (a && (a.id || a.browseId || a.channelId || a.channel_id)) || '')
          : (item.channelId || item.channel_id || ''), item.video_id || item.videoId || '')}</div>
      </div>
      ${duration ? `<span class="track-duration">${escHtml(duration)}</span>` : ''}
      <button class="result-like-btn ${isLiked ? 'liked' : ''}" type="button" title="Like" data-vid="${escHtml(item.video_id)}">${heartSvg}</button>
      <button class="result-queue-btn" type="button" title="Add to queue" ${isCurrent ? 'hidden' : ''}>${queueAddSvg}</button>
      <button class="result-more-btn" type="button" title="More options">${moreSvg}</button>
      <div class="result-more-menu">
        <div class="result-menu-option" data-action="play-next" ${isCurrent ? 'hidden' : ''}>
          <svg viewBox="0 0 24 24" fill="currentColor"><path d="M4 5v14l11-7L4 5zm13 0v14h3V5h-3z"/></svg>
          Play next
        </div>
        <div class="result-menu-option" data-action="add-to-queue" ${isCurrent ? 'hidden' : ''}>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
          Add to queue
        </div>
        <div class="result-menu-option" data-action="play-radio">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4.93 19.07A10 10 0 1 1 19.07 4.93 10 10 0 0 1 4.93 19.07z"/><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="M2 12h2"/><path d="M20 12h2"/></svg>
          Play Radio
        </div>
        <div class="result-menu-option" data-action="save-playlist">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path><line x1="12" y1="11" x2="12" y2="17"></line><line x1="9" y1="14" x2="15" y2="14"></line></svg>
          Save to Playlist
        </div>
      </div>
    `;

    if (sameUrl) inner.querySelector('.result-thumb-slot').replaceWith(reusableImg);
    wrapper.appendChild(inner);

    // Artist clicks navigate independently instead of triggering the row's
    // play action. The shared helper also resolves artists that lack an id.
    if (window.wireArtistLinks) window.wireArtistLinks(inner);
    if (window.attachResultSwipeGesture) window.attachResultSwipeGesture(wrapper, inner, item);

    attachQueueItemTap(inner, () => {
      for (const other of wrapper.parentElement.querySelectorAll('.result-item-inner.active')) other.classList.remove('active');
      inner.classList.add('active');
      playResult(item, false, false, true);
    });

    const qBtn = inner.querySelector('.result-queue-btn');
    qBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      addToQueue(item, 'last');
    });

    // Like/unlike must not also start playback: stop the event from reaching
    // the row's tap-to-play handler. Mirrors album.js/playlists.js wiring.
    const likeBtn = inner.querySelector('.result-like-btn');
    if (likeBtn) {
      likeBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (window.toggleLike) window.toggleLike(item, likeBtn);
      });
    }

    const moreBtn = inner.querySelector('.result-more-btn');
    const moreMenu = inner.querySelector('.result-more-menu');
    moreMenu.addEventListener('click', (e) => e.stopPropagation());
    moreBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      // Right-click and the visible 3-dot control intentionally share the
      // same canonical song menu and option order.
      if (window.openSongContextMenu) {
        window.openSongContextMenu(e, item);
      }
      // Never fall back to Search's older, shorter popup.  The shared menu
      // is loaded before this script and is also used by right-click.
      return;
      const wasOpen = moreMenu.classList.contains('open');
      _closeAllMoreMenus();
      if (!wasOpen) {
        moreBtn.classList.add('open');
        const rect = moreBtn.getBoundingClientRect();
        const menuHeight = 132;
        const menuWidth = 180;
        
        let x = e && e.clientX ? e.clientX : rect.right - menuWidth;
        let y = e && e.clientY ? e.clientY : rect.bottom;
        
        const spaceBelow = window.innerHeight - y;
        const spaceRight = window.innerWidth - x;
        const openAbove = spaceBelow < menuHeight + 8;
        
        if (spaceRight < menuWidth + 8) {
           moreMenu.style.left = 'auto';
           moreMenu.style.right = (window.innerWidth - x) + 'px';
        } else {
           moreMenu.style.left = x + 'px';
           moreMenu.style.right = 'auto';
        }
        
        if (openAbove) {
           moreMenu.style.top = 'auto';
           moreMenu.style.bottom = (window.innerHeight - y + 4) + 'px';
        } else {
           moreMenu.style.top = (y + 4) + 'px';
           moreMenu.style.bottom = 'auto';
        }
        moreMenu._home = wrapper;
        document.body.appendChild(moreMenu);
        void moreMenu.offsetWidth;
        moreMenu.classList.add('open');
      }
    });

    return wrapper;
}

function renderResults() {
  const list = document.getElementById('results-list');
  const sectionHead = document.querySelector('#results-section .section-head');
  const data = state._searchCategorized || {};
  
  if (!sectionHead.querySelector('.results-tabs')) {
    sectionHead.innerHTML = `
      <div class="results-tabs">
        <button class="results-tab" data-category="all">All</button>
        <button class="results-tab" data-category="songs">Songs</button>
        <button class="results-tab" data-category="artists">Artists</button>
        <button class="results-tab" data-category="albums">Albums</button>
        <button class="results-tab" data-category="playlists">Playlists</button>
      </div>
    `;
    sectionHead.querySelectorAll('.results-tab').forEach(tab => {
      tab.addEventListener('click', () => {
        const category = tab.dataset.category;
        if (category === state._activeCategory) return;
        state._activeCategory = category;
        sectionHead.querySelectorAll('.results-tab').forEach(t => t.classList.remove('active'));
        tab.classList.add('active');
        renderResults();
        document.getElementById('results-section').scrollTop = 0;
      });
    });
  }
  
  sectionHead.querySelectorAll('.results-tab').forEach(t => t.classList.toggle('active', t.dataset.category === state._activeCategory));

  const existingThumbsById = new Map();
  for (const img of list.querySelectorAll('img.result-thumb.loaded')) {
    const w = img.closest('.result-swipe-wrapper');
    if (w && w.dataset.videoId && !existingThumbsById.has(w.dataset.videoId)) {
      existingThumbsById.set(w.dataset.videoId, img);
    }
  }

  list.innerHTML = '';
  _closeAllMoreMenus();

  function renderSearchRow(title, items, type) {
    if (!items || !items.length) return;
    const section = document.createElement('div');
    section.className = 'hscroll-section';
    section.style.marginTop = 'var(--space-5)';
    
    section.innerHTML = `
      <div class="section-head">
        <div class="label">${escHtml(title)}</div>
        <div class="hscroll-controls">
          <button type="button" class="hscroll-scroll hscroll-scroll-prev" disabled><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg></button>
          <button type="button" class="hscroll-scroll hscroll-scroll-next"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg></button>
        </div>
      </div>
      <div class="hscroll-track"></div>
    `;
    
    const track = section.querySelector('.hscroll-track');
    const albumPlayBtnHtml = '<button type="button" class="hscroll-play-btn home-play-btn search-album-play" title="Play"><svg class="home-play-glyph" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="7,4 20,12 7,20"/></svg></button>';
    // Keep playlist cards visually and behaviorally aligned with homepage
    // playlist tiles instead of the search-specific album play treatment.
    const playlistPlayBtnHtml = '<button type="button" class="home-play-btn search-playlist-play" title="Play"><svg class="home-play-glyph" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="7,4 20,12 7,20"/></svg></button>';
    const isAlbumOrPlaylist = type === 'album' || type === 'playlist';

    items.forEach(item => {
      const card = document.createElement('div');
      card.className = 'hscroll-card' + (type === 'album' ? ' album-card' : '');
      // The "all" tab maps items to camelCase browseId; the category-tab
      // endpoints return snake_case browse_id/playlist_id. Accept both.
      const browseId = type === 'playlist'
        ? (item.playlistId || item.playlist_id || item.browseId || item.browse_id || '')
        : (item.browseId || item.browse_id || item.playlistId || item.playlist_id || '');
      if (type === 'artist') {
        card.dataset.channelId = browseId;
      } else if (type === 'album') {
        card.dataset.albumId = browseId;
        card.dataset.videoId = item.video_id || '';
      } else if (type === 'playlist') {
        card.dataset.playlistId = browseId;
      }
      card.dataset.title = item.title || item.name || '';
      
      const thumb = item.thumbnails && item.thumbnails.length ? item.thumbnails[item.thumbnails.length - 1].url : item.thumbnail || '';
      const thumbHtml = thumb ? `<img src="${escHtml(thumb)}" alt="" loading="lazy" onload="this.classList.add('loaded')">` : '';
      
      const subtitle = (item.artist || item.owner || item.year || '');
      const subtitleHtml = subtitle ? `<div class="hscroll-card-artist">${type === 'album' && window.artistLinksHtml
        ? window.artistLinksHtml(subtitle, item.channelId || item.channel_id || item.artistChannelId || '', item.video_id || item.videoId || '')
        : escHtml(subtitle)}</div>` : '';
      
      const artClass = type === 'artist' ? 'hscroll-card-art round' : 'hscroll-card-art';

      card.innerHTML = `
        <div class="${artClass}">${thumbHtml}${type === 'album' ? albumPlayBtnHtml : type === 'playlist' ? playlistPlayBtnHtml : ''}</div>
        <div class="hscroll-card-title">${escHtml(item.title || item.name || '')}</div>
        ${subtitleHtml}
      `;
      if (type === 'album' && window.wireArtistLinks) window.wireArtistLinks(card);

      card.addEventListener('click', (e) => {
        if (e.target.closest('.artist-name')) {
           e.stopPropagation();
           return;
        }
        if (e.target.closest('.hscroll-play-btn, .search-playlist-play') && isAlbumOrPlaylist) {
           e.stopPropagation();
           if (!browseId) return;
           if (type === 'album') {
               window.api('/api/album/' + encodeURIComponent(browseId)).then(function(albumData) {
                 if (albumData && albumData.tracks && albumData.tracks.length && window.playFromQueue) {
                    if (window.playCollection) window.playCollection(albumData.tracks, { openPlaybackPage: true });
                    else window.playFromQueue(albumData.tracks[0], 0, true);
                 }
               });
           } else if (type === 'playlist') {
               playSearchPlaylist(browseId);
           }
        } else {
           if (type === 'artist') {
             if (browseId) {
               if (window.preloadNavigateArtist) window.preloadNavigateArtist(browseId);
               else window.navigateTo('#artist/' + encodeURIComponent(browseId));
             } else if (window.preloadNavigateArtistByName && (item.name || item.title)) {
               // Some search results come back without a channel id; resolve
               // the artist page by name instead of dropping the click.
               window.preloadNavigateArtistByName(item.name || item.title);
             }
           } else if (type === 'album' && browseId) {
             if (window.preloadNavigateAlbum) window.preloadNavigateAlbum(browseId);
             else window.navigateTo('#album/' + encodeURIComponent(browseId));
           } else if (type === 'playlist' && browseId) {
             // Defense-in-depth: a mis-classified `type === 'playlist'` row
             // may carry a browseId that's actually an album browse-id
             // (`MPREb_*`). Older client bundles (without the round-3 guard
             // in preload-nav.js:preloadNavigatePlaylist) would route this
             // straight to /api/library/playlists/<id>, where the server
             // logs a 500. Filter the prefix here so even a stale bundle
             // produces a redirect to the album endpoint, not a 500.
             if (String(browseId).toUpperCase().startsWith('MPREB_')) {
               if (window.preloadNavigateAlbum) window.preloadNavigateAlbum(browseId);
               else window.navigateTo('#album/' + encodeURIComponent(browseId));
             } else if (window.preloadNavigatePlaylist) {
               window.preloadNavigatePlaylist(browseId);
             } else {
               window.navigateTo('#playlist/' + encodeURIComponent(browseId));
             }
           }
        }
      });
      track.appendChild(card);
    });

    const btnPrev = section.querySelector('.hscroll-scroll-prev');
    const btnNext = section.querySelector('.hscroll-scroll-next');
    function updateHscrollBtns() {
      const maxScroll = track.scrollWidth - track.clientWidth;
      const boundedMaxScroll = Math.max(0, maxScroll);
      btnPrev.disabled = track.scrollLeft <= 5;
      btnNext.disabled = track.scrollLeft >= boundedMaxScroll - 5;
    }
    track.addEventListener('scroll', updateHscrollBtns, { passive: true });
    window.addEventListener('resize', updateHscrollBtns, { passive: true });
    btnPrev.addEventListener('click', () => track.scrollBy({ left: -track.clientWidth * 0.8, behavior: 'smooth' }));
    btnNext.addEventListener('click', () => track.scrollBy({ left: track.clientWidth * 0.8, behavior: 'smooth' }));
    setTimeout(updateHscrollBtns, 100);

    list.appendChild(section);
  }

  function renderTopResultCard(item, topSongs) {
    const card = document.createElement('div');
    card.className = 'top-result-card ' + (item.resultType === 'artist' ? 'is-artist' : (item.resultType === 'album' ? 'is-album' : 'is-song'));
    
    let thumb = item.thumbnail || '';
    if (item.thumbnails && item.thumbnails.length) thumb = item.thumbnails[item.thumbnails.length - 1].url;
    
    const thumbHtml = thumb ? `<img src="${escHtml(thumb)}" alt="" loading="lazy">` : '';

    const topArtists = Array.isArray(item.artists) ? item.artists.filter(a => a && a.name) : [];
    const artistStr = topArtists.length ? topArtists.map(a => a.name).join(' and ') : (item.artist || '');
    // Route structured credits through artistLinksHtml so combined credits
    // (ytmusicapi returns the whole multi-artist byline as a single entry
    // with no id) split into individual clickable names instead of one giant
    // span whose hover underlines the "and" too.
    const artistCredits = topArtists.length
      ? (window.artistLinksHtml
          ? window.artistLinksHtml(artistStr, topArtists.map(a => a.id || a.browseId || a.channelId || ''), item.video_id || item.videoId || '')
          : escHtml(artistStr))
      : (window.artistLinksHtml ? window.artistLinksHtml(artistStr, item.channelId || item.channel_id || '') : escHtml(artistStr));
    const topVideoId = item.videoId || item.video_id || '';
    const topPlaylistId = item.resultType === 'playlist'
      ? (item.playlistId || item.playlist_id || item.browseId || item.browse_id || '') : '';
    if (topPlaylistId) {
      card.dataset.playlistContext = topPlaylistId;
      card.dataset.playlistTitle = item.title || item.name || 'Playlist';
    }
    // Album Top Result heroes get the album id so right-click/hold opens the
    // album menu (album-context-menu.js) instead of doing nothing.
    if (item.resultType === 'album') {
      const topAlbumId = item.browseId || item.browse_id || item.playlistId || item.playlist_id || '';
      if (topAlbumId) {
        card.dataset.albumId = topAlbumId;
        card.dataset.title = item.title || item.name || 'Album';
      }
    }
    if (topVideoId) {
      card.dataset.videoId = topVideoId;
      card._songContextTrack = {
        video_id: topVideoId,
        title: item.title || '',
        artist: artistStr,
        thumbnail: thumb
      };
    }
    let subtitle = '';
    if (item.resultType === 'artist') {
      subtitle = 'Artist' + (item.subscribers ? ' • ' + item.subscribers : '');
    } else if (item.resultType === 'album') {
      subtitle = 'Album • ' + artistCredits;
    } else if (item.resultType === 'playlist') {
      subtitle = 'Playlist' + (artistStr ? ' • ' + artistCredits : '');
    } else if (item.resultType === 'video') {
      subtitle = 'Video • ' + artistCredits + (item.duration ? ' • ' + escHtml(item.duration) : '');
    } else {
      subtitle = 'Song • ' + artistCredits + (item.duration ? ' • ' + escHtml(item.duration) : '');
    }
    
    let rightSide = '';
    if (item.resultType === 'artist' && topSongs && topSongs.length) {
       rightSide = `<div class="top-result-songs"></div>`;
    }

    card.innerHTML = `
      <div class="top-result-main">
        <div class="top-result-art ${item.resultType === 'artist' ? 'round' : ''}">${thumbHtml}</div>
        <div class="top-result-info">
          <div class="top-result-title">${escHtml(item.title || item.name || (item.resultType === 'artist' ? artistStr : ''))}</div>
          <div class="top-result-subtitle">${subtitle}</div>
          <div class="top-result-actions">
            ${item.resultType === 'artist' 
               ? `<button class="btn btn-primary top-result-shuffle"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><polyline points="16 3 21 3 21 8"></polyline><line x1="4" y1="20" x2="21" y2="3"></line><polyline points="21 16 21 21 16 21"></polyline><line x1="15" y1="15" x2="21" y2="21"></line><line x1="4" y1="4" x2="9" y2="9"></line></svg> Shuffle</button>
                  <button class="btn btn-secondary top-result-radio"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4.93 19.07A10 10 0 1 1 19.07 4.93 10 10 0 0 1 4.93 19.07z"/><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="M2 12h2"/><path d="M20 12h2"/></svg> Radio</button>`
               : `<button class="btn btn-primary top-result-play"><svg viewBox="0 0 24 24" fill="currentColor"><polygon points="8,5 19,12 8,19"/></svg> Play</button>`
            }
          </div>
        </div>
      </div>
      ${rightSide}
    `;

    if (item.resultType === 'artist' && item.browseId) {
      card.querySelector('.top-result-main').addEventListener('click', (e) => {
        if (!e.target.closest('button')) {
          if (window.preloadNavigateArtist) window.preloadNavigateArtist(item.browseId);
          else window.navigateTo('#artist/' + encodeURIComponent(item.browseId));
        }
      });
      card.querySelector('.top-result-shuffle').addEventListener('click', () => {
         window.api('/api/artist/' + encodeURIComponent(item.browseId)).then(function(artistData) {
            if (artistData && artistData.songs && artistData.songs.length && window.playFromQueue) {
               window.playFromQueue(artistData.songs[Math.floor(Math.random() * artistData.songs.length)], 'shuffle', true);
            }
         });
      });
      card.querySelector('.top-result-radio').addEventListener('click', () => {
         window.playResult({ video_id: topSongs[0]?.video_id || '' }, false, true, true);
      });
    } else {
      // Non-artist top results: songs, videos, albums, playlists. YT Music
      // frequently marks the top result as resultType 'video' even for music,
      // so anything with a videoId is treated as playable.
      const playableId = item.videoId || item.video_id || '';
      const searchArtistEntries = Array.isArray(item.artists) ? item.artists : [];
      const playItem = {
        video_id: playableId,
        title: item.title,
        artist: artistStr,
        artists: searchArtistEntries,
        artist_id: item.artist_id || item.artistId || item.channelId || item.channel_id ||
          (searchArtistEntries[0] && (searchArtistEntries[0].id || searchArtistEntries[0].browseId || searchArtistEntries[0].channelId)) || '',
        channelId: item.channelId || item.channel_id || '',
        thumbnail: thumb
      };
      const browseId = item.resultType === 'playlist'
        ? (item.playlistId || item.playlist_id || item.browseId || item.browse_id || '')
        : (item.browseId || item.browse_id || item.playlistId || item.playlist_id || '');

      function playTopResult() {
        if (item.resultType === 'album' && item.browseId) {
          window.api('/api/album/' + encodeURIComponent(item.browseId)).then(function (albumData) {
            if (albumData && albumData.tracks && albumData.tracks.length && window.playFromQueue) {
              if (window.playCollection) window.playCollection(albumData.tracks, { openPlaybackPage: true });
              else window.playFromQueue(albumData.tracks[0], 0, true);
            }
          });
        } else if (item.resultType === 'playlist' && browseId) {
          playSearchPlaylist(browseId);
        } else if (playableId) {
          window.playResult(playItem, false, false, true);
        }
      }

      const playBtn = card.querySelector('.top-result-play');
      if (playBtn) playBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        playTopResult();
      });

      card.querySelector('.top-result-main').addEventListener('click', (e) => {
        if (e.target.closest('button, .artist-name')) return;
        if (item.resultType === 'album' && item.browseId) {
          if (window.preloadNavigateAlbum) window.preloadNavigateAlbum(item.browseId);
          else window.navigateTo('#album/' + encodeURIComponent(item.browseId));
        } else if (item.resultType === 'playlist' && browseId) {
          // Defense-in-depth: a mis-classified `resultType === 'playlist'`
          // row may carry a browseId that's actually an album browse-id
          // (`MPREb_*`). Older client bundles (without the round-3 guard
          // in preload-nav.js:preloadNavigatePlaylist) would route this
          // straight to /api/library/playlists/<id>, where the server
          // logs a 500. Filter the prefix here so even a stale bundle
          // produces a redirect to the album endpoint, not a 500.
          if (String(browseId).toUpperCase().startsWith('MPREB_')) {
            if (window.preloadNavigateAlbum) window.preloadNavigateAlbum(browseId);
            else window.navigateTo('#album/' + encodeURIComponent(browseId));
          } else if (window.preloadNavigatePlaylist) {
            window.preloadNavigatePlaylist(browseId);
          } else {
            window.navigateTo('#playlist/' + encodeURIComponent(browseId));
          }
        } else {
          playTopResult();
        }
      });
    }

    if (rightSide) {
       const songsContainer = card.querySelector('.top-result-songs');
       topSongs.forEach(song => {
          const songArtist = song.artist || (song.artists && song.artists.length ? song.artists.map(a => a.name).join(' and ') : '');
          const songItem = {
             video_id: song.videoId,
             title: song.title,
             artist: !songArtist || songArtist.trim().toLowerCase() === 'song' ? artistStr : songArtist,
             channelId: song.channelId || song.channel_id || (song.artists && song.artists[0] && (song.artists[0].id || song.artists[0].browseId)) || item.browseId || '',
             thumbnail: song.thumbnail || (song.thumbnails && song.thumbnails.length ? song.thumbnails[song.thumbnails.length-1].url : '')
          };
          const el = _createSongElement(songItem, existingThumbsById);
          songsContainer.appendChild(el);
       });
    }
    
    return card;
  }

  if (state._activeCategory === 'all' && data.all && data.all.length) {
     let topResult = null;
     let topSongs = [];
     let remaining = [];
     
     if (data.all[0].category === 'Top result' || data.all[0].resultType === 'artist' || data.all[0].resultType === 'song') {
        topResult = data.all[0];
        remaining = data.all.slice(1);
        if (topResult.resultType === 'artist') {
           const artistName = String(topResult.name || topResult.title || '').trim().toLowerCase();
           const artistId = topResult.browseId;
           topSongs = remaining.filter(song => {
              if (song.resultType !== 'song') return false;
              const credits = song.artists?.length ? song.artists : [{name: song.artist}];
              return credits.some(credit => {
                 const creditId = credit?.id || credit?.browseId;
                 if (creditId && artistId) return creditId === artistId;
                 return !!artistName && String(credit?.name || '').trim().toLowerCase() === artistName;
              });
           }).slice(0, 3);
           remaining = remaining.filter(song => !topSongs.includes(song));
        }
     } else {
        remaining = data.all;
     }

     // The hero card must play audio, not a music video. YT Music often
     // returns resultType 'video' as the Top result even when the same track
     // exists as resultType 'song'. Prefer the song version for the hero
     // whenever one is available.
     if (topResult && topResult.resultType === 'video') {
        const _normTitle = (s) => String(s || '').toLowerCase()
           .replace(/\(.*?\)|\[.*?\]/g, '')
           .replace(/[^\p{L}\p{N} ]/gu, ' ')
           .replace(/\s+/g, ' ')
           .trim();
        const _topNorm = _normTitle(topResult.title);
        const _topArtistNames = new Set(
           ((topResult.artists || []).map(a => String((a && a.name) || '').toLowerCase()))
              .concat([String(topResult.artist || '').toLowerCase()])
              .filter(Boolean)
        );
        const _songCandidates = remaining.concat(data.songs || []).filter(i => i &&
           (i.resultType === 'song' || String(i.videoType || '').includes('ATV')) && (i.videoId || i.video_id));
        if (_songCandidates.length) {
           let _best = null;
           let _bestScore = -1;
           for (const _c of _songCandidates) {
              let _score = 0;
              const _cNorm = _normTitle(_c.title);
              if (_cNorm && _cNorm === _topNorm) _score += 10;
              else if (_cNorm && _topNorm && (_cNorm.includes(_topNorm) || _topNorm.includes(_cNorm))) _score += 5;
              const _cArtists = ((Array.isArray(_c.artists) ? _c.artists : []).map(a => String((a && a.name) || '').toLowerCase()))
                 .concat([String(_c.artist || '').toLowerCase()])
                 .filter(Boolean);
              if (_cArtists.some(a => _topArtistNames.has(a))) _score += 3;
              if (_score > _bestScore) { _bestScore = _score; _best = _c; }
           }
           // A regional catalog gap must not replace the requested video with
           // an unrelated song merely because an audio upload exists.
           if (_best && _bestScore >= 8 && (!_topArtistNames.size ||
               ((Array.isArray(_best.artists) ? _best.artists : []).map(a => String(a.name || '').toLowerCase())
                 .concat([String(_best.artist || '').toLowerCase()])).some(a => _topArtistNames.has(a)))) {
              remaining = [topResult].concat(remaining.filter(i => i !== _best));
              topResult = _best;
              topSongs = [];
           }
        }
     }

     if (topResult) {
        list.appendChild(renderTopResultCard(topResult, topSongs));
     }
     
     const songs = remaining.filter(i => i.resultType === 'song' || i.resultType === 'video');
     if (songs.length) {
        const head = document.createElement('div');
        head.className = 'section-head';
        head.style.marginTop = 'var(--space-4)';
        head.innerHTML = '<div class="label">Songs</div>';
        list.appendChild(head);
        songs.slice(0, 4).forEach(song => {
           const songItem = {
              video_id: song.videoId || song.video_id,
              title: song.title,
              artist: song.artist || (song.artists && song.artists.length ? song.artists.map(a=>a.name).join(' and ') : ''),
              channelId: song.channelId || song.channel_id || (song.artists && song.artists[0] && (song.artists[0].id || song.artists[0].browseId)) || '',
              thumbnail: song.thumbnail || (song.thumbnails && song.thumbnails.length ? song.thumbnails[song.thumbnails.length-1].url : '')
           };
           list.appendChild(_createSongElement(songItem, existingThumbsById));
        });
     }
     
     const artists = remaining.filter(i => i.resultType === 'artist').map(a => ({
         name: a.title, browseId: a.browseId, thumbnail: a.thumbnail || (a.thumbnails && a.thumbnails.length ? a.thumbnails[a.thumbnails.length-1].url : '')
     }));
     const albums = remaining.filter(i => i.resultType === 'album').map(a => ({
         title: a.title, artist: a.artist || (a.artists && a.artists.length ? a.artists.map(ar=>ar.name).join(' and ') : ''), browseId: a.browseId, thumbnail: a.thumbnail || (a.thumbnails && a.thumbnails.length ? a.thumbnails[a.thumbnails.length-1].url : '')
     }));
     const playlists = remaining.filter(i => i.resultType === 'playlist').map(a => ({
         title: a.title, browseId: a.browseId, thumbnail: a.thumbnail || (a.thumbnails && a.thumbnails.length ? a.thumbnails[a.thumbnails.length-1].url : '')
     }));
     
     renderSearchRow('Artists', artists, 'artist');
     renderSearchRow('Albums', albums, 'album');
     renderSearchRow('Playlists', playlists, 'playlist');

  } else if (state._activeCategory === 'songs' && data.songs && data.songs.length) {
    data.songs.slice(0, 20).forEach(item => {
      list.appendChild(_createSongElement(item, existingThumbsById));
    });
  } else if (state._activeCategory === 'artists') {
    renderSearchRow('Artists', data.artists, 'artist');
  } else if (state._activeCategory === 'albums') {
    renderSearchRow('Albums', data.albums, 'album');
  } else if (state._activeCategory === 'playlists') {
    renderSearchRow('Playlists', data.playlists, 'playlist');
  }

  // Mobile: horizontal-shelf thumbnails inside a scroll container can be
  // missed by the shared IntersectionObserver (it roots at the shelf's own
  // scroll port), leaving artist/album/playlist cards stuck as gray skeleton
  // placeholders indefinitely. Load them eagerly now so results always show
  // artwork on phones — desktop keeps its lazy fade-in since the observer
  // routes correctly there.
  if (window.matchMedia && window.matchMedia('(max-width: 899px)').matches) {
    list.querySelectorAll('.hscroll-card-art img[data-lazy-src]').forEach((img) => {
      img.src = img.getAttribute('data-lazy-src');
      img.removeAttribute('data-lazy-src');
    });
  }
}


// Removing updateCountLabel completely, we don't need it.

// Close all open more-menus
function _closeAllMoreMenus() {
  for (const m of document.querySelectorAll('.result-more-menu.open')) {
    m.classList.remove('open');
    // See _closeAllQueueMenus: defer the position reset/reparent until the
    // fade-out finishes so it doesn't jump to (0,0) mid-transition.
    setTimeout(() => {
      if (m.classList.contains('open')) return;
      m.style.top = '';
      m.style.bottom = '';
      m.style.left = '';
      m.style.right = '';
      if (m._home && m.parentElement !== m._home) m._home.appendChild(m);
    }, 150);
  }
  for (const b of document.querySelectorAll('.result-more-btn.open')) b.classList.remove('open');
  for (const w of document.querySelectorAll('.result-swipe-wrapper.menu-open')) w.classList.remove('menu-open');
}
document.addEventListener('click', function (event) {
  // Tap-and-hold release guard (same signal song-context-menu.js honors): the
  // finger's release click after a hold-open must not close the just-opened
  // album/playlist sheet. The bottom-sheet swallow normally consumes it, but
  // this listener must also stand down while armed so ordering can never
  // close the sheet first. Never arms on desktop.
  if (typeof window._contextSheetSwallowArmed === 'function' &&
      window._contextSheetSwallowArmed()) return;
  _closeAllMoreMenus();
});
// A context menu is anchored to the item that opened it. Dismiss it as soon
// as the user starts interacting with a different item, even when that item
// stops its click event before it reaches the document bubble phase.
// Dismissing a menu must not also trigger whatever is underneath: the press
// that closes an open menu only closes it — it never also plays a row,
// navigates, or opens another section. By click time the menu is already
// gone, so remember the dismissal press here and swallow that one click in
// the capture phase below, before any section handler can see it.
let suppressMenuDismissClick = false;
const MENU_DISMISS_EXCLUDE = [
  '.result-more-btn', '.queue-more-btn', '.track-more-btn',
  '.playlist-more-btn', '.playlist-hero-more', '.np-more-btn', '.mobile-player-more'
].join(',');

document.addEventListener('pointerdown', (e) => {
  if (e.target.closest('.result-more-menu, .queue-more-menu, #np-more-menu')) return;
  const anyMenuOpen =
    document.querySelector('.result-more-menu.open, .queue-more-menu.open') ||
    document.querySelector('.np-more-wrap.open, #np-more-menu.mobile-open');
  if (anyMenuOpen &&
      !e.target.closest(MENU_DISMISS_EXCLUDE) &&
      !e.target.closest('input, textarea, select, [contenteditable]')) {
    suppressMenuDismissClick = true;
  }
  _closeAllMoreMenus();
  if (window._closeAllQueueMenus) window._closeAllQueueMenus();
}, true);
// Swallow the single click that dismissed a menu (see pointerdown above).
// Untrusted clicks are long-press synthetic triggers and must still work.
document.addEventListener('click', (e) => {
  if (!suppressMenuDismissClick) return;
  suppressMenuDismissClick = false;
  if (!e.isTrusted) return;
  e.preventDefault();
  e.stopPropagation();
  e.stopImmediatePropagation();
  if (window._closeNpMoreMenu) window._closeNpMoreMenu();
}, true);
document.addEventListener('contextmenu', (e) => {
  // Only close if right-clicking outside of any menu
  if (!e.target.closest('.result-more-menu') && !e.target.closest('.queue-more-menu')) {
    _closeAllMoreMenus();
  }
});
// Same staleness issue as the queue menu: the open menu is fixed-positioned
// at its row's coordinates at open time, then portaled to <body>. Scrolling
// the results list afterward moves the row but not the menu, so close it
// instead of trying to keep it live-repositioned.
(function () {
  const list = document.getElementById('results-list');
  if (list) list.addEventListener('scroll', () => _closeAllMoreMenus(), { passive: true });
})();
// Any scrolling surface can move its source row. A fixed menu must never be
// left floating over unrelated content.
document.addEventListener('scroll', () => {
  _closeAllMoreMenus();
  if (window._closeAllQueueMenus) window._closeAllQueueMenus();
}, true);

// Highlight the currently playing track in the visible results page.
function updateResultsActive() {
  for (const el of document.querySelectorAll('#results-list .result-item-inner')) {
    el.classList.toggle('active', !!state._currentVideoId && el.closest('.result-swipe-wrapper')?.dataset.videoId === state._currentVideoId);
  }
}

/* After paging, jump back to the top of the results. On desktop the list
   scrolls inside .results-list — scrolling the document there would shove the
   whole (barely-overflowing) page upward, so only the inner container moves.
   On mobile the document is the scroll container, so scrollIntoView is right. */
function scrollResultsToTop() {
  document.getElementById('results-list').scrollTop = 0;
  if (window.matchMedia('(max-width: 899px)').matches) {
    document.getElementById('results-section').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
}
const prevBtn = document.getElementById('results-prev');
if (prevBtn) {
  prevBtn.addEventListener('click', () => {
    state._resultsPage[state._activeCategory]--;
    renderResults();
    scrollResultsToTop();
  });
}
const nextBtn = document.getElementById('results-next');
if (nextBtn) {
  nextBtn.addEventListener('click', () => {
    state._resultsPage[state._activeCategory]++;
    renderResults();
    scrollResultsToTop();
  });
}
  document.querySelectorAll('.results-tab').forEach(tab => {
    tab.addEventListener('click', () => {
      const category = tab.dataset.category;
      if (category === state._activeCategory) return;
      state._activeCategory = category;
      document.querySelectorAll('.results-tab').forEach(t => t.classList.remove('active'));
      tab.classList.add('active');
      renderResults();
      scrollResultsToTop();
    });
  });
/* ---- search suggestions ---- */
(function () {
  const input = document.getElementById('query');
  const listEl = document.getElementById('suggest-list');
  const clearBtn = document.getElementById('query-clear');
  let items = [];        // current suggestion strings
  let activeIdx = -1;    // highlighted item (-1 = none)
  let debounceTimer = null;
  let suggestionRequest = null;
  let seq = 0;           // request sequencer, drops stale responses
  let showingHistory = false; // list currently shows recent searches, not live suggestions
  let lastQuery = '';    // the query string that generated the current `items`

  const searchSvg =
    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" ' +
    'stroke="currentColor" stroke-width="2" stroke-linecap="round">' +
    '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/></svg>';
  const clockSvg =
    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" ' +
    'stroke="currentColor" stroke-width="2" stroke-linecap="round">' +
    '<circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15.5 14"/></svg>';

  /* Recent searches, newest first. Shown (max 7) when the empty search bar is
     focused; every submitted text search is recorded. */
  const HISTORY_MAX_SHOWN = 7;
  const HISTORY_MAX_STORED = 25;

  function getHistory() {
    if (window.JAM_GUEST || !window.SEARCH_HISTORY_KEY) return [];
    try {
      const a = JSON.parse(localStorage.getItem(window.SEARCH_HISTORY_KEY) || '[]');
      return Array.isArray(a) ? a.filter(h => typeof h === 'string') : [];
    } catch (_) { return []; }
  }

  function recordSearch(q) {
    if (window.JAM_GUEST || !window.SEARCH_HISTORY_KEY) return;
    q = (q || '').trim();
    if (!q || isYoutubeLinkLike(q)) return;
    // De-dupe case-insensitively so re-searching moves the entry to the top.
    const hist = getHistory().filter(h => h.toLowerCase() !== q.toLowerCase());
    hist.unshift(q);
    try { localStorage.setItem(window.SEARCH_HISTORY_KEY, JSON.stringify(hist.slice(0, HISTORY_MAX_STORED))); } catch (_) {}
  }
  // The GO button handler lives outside this closure; let it record searches.
  window._recordSearchHistory = recordSearch;

  function closeList() {
    // Cancel any pending debounce AND invalidate any in-flight request, so a
    // late suggestion response can't reopen the list after we've closed it
    // (e.g. right after Enter submits the query).
    clearTimeout(debounceTimer);
    suggestionRequest?.abort();
    seq++;
    listEl.hidden = true;
    input.setAttribute('aria-expanded', 'false');
  }

  // Route restoration changes the input programmatically. Expose the same
  // close path so entering Search cancels synthetic suggestion requests.
  window.closeSearchSuggestions = closeList;

  const removeSvg =
    '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" ' +
    'stroke="currentColor" stroke-width="2.2" stroke-linecap="round">' +
    '<path d="M18 6 6 18M6 6l12 12"/></svg>';
  const useSuggestionSvg =
    '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" ' +
    'stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">' +
    '<path d="M7 17 17 7"/><path d="M9 7h8v8"/></svg>';

  function removeHistoryEntry(text) {
    if (window.JAM_GUEST || !window.SEARCH_HISTORY_KEY) return;
    const updated = getHistory().filter(h => h.toLowerCase() !== text.toLowerCase());
    try { localStorage.setItem(window.SEARCH_HISTORY_KEY, JSON.stringify(updated)); } catch (_) {}
    items = updated.slice(0, HISTORY_MAX_SHOWN);
    if (!items.length) { closeList(); input.focus(); return; }
    activeIdx = -1;
    render();
  }

  function submitSuggestion(text) {
    if (!text) return;
    input.value = text;
    syncClearBtn();
    closeList();
    const playBtn = document.getElementById('play-query');
    if (playBtn) {
      playBtn.click();
    } else if (window.runSearch) {
      if (typeof window._recordSearchHistory === 'function') window._recordSearchHistory(text);
      window.runSearch(text);
    }
  }

  function attachInteraction(el, action) {
    let handled = false;
    const handler = (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (handled) return;
      handled = true;
      action();
      setTimeout(() => { handled = false; }, 300);
    };
    el.addEventListener('pointerdown', handler);
    el.addEventListener('mousedown', handler);
    el.addEventListener('touchstart', handler);
    el.addEventListener('click', handler);
  }

  function render() {
    if (!items.length) { closeList(); return; }
    listEl.innerHTML = '';
    items.forEach((text, i) => {
      const li = document.createElement('li');
      li.className = 'suggest-item' + (i === activeIdx ? ' active' : '');
      li.setAttribute('role', 'option');
      li.innerHTML = (showingHistory ? clockSvg : searchSvg) + '<span></span>';
      li.querySelector('span').textContent = text;
      attachInteraction(li, () => {
        submitSuggestion(text);
      });

      if (showingHistory) {
        // History rows: only the remove (✕) button; no copy-to-box arrow.
        const removeBtn = document.createElement('button');
        removeBtn.className = 'suggest-item-remove';
        removeBtn.type = 'button';
        removeBtn.setAttribute('aria-label', 'Remove ' + text + ' from history');
        removeBtn.innerHTML = removeSvg;
        attachInteraction(removeBtn, () => {
          removeHistoryEntry(text);
        });
        li.appendChild(removeBtn);
      } else {
        // Live suggestion rows: only the copy-to-box (↗) arrow button.
        const useBtn = document.createElement('button');
        useBtn.className = 'suggest-item-use';
        useBtn.type = 'button';
        useBtn.setAttribute('aria-label', 'Use ' + text + ' in search');
        useBtn.title = 'Use this suggestion';
        useBtn.innerHTML = useSuggestionSvg;
        attachInteraction(useBtn, () => {
          applySuggestion(i);
        });
        li.appendChild(useBtn);
      }

      listEl.appendChild(li);
    });
    listEl.hidden = false;
    input.setAttribute('aria-expanded', 'true');
  }

  function showHistory() {
    const hist = getHistory().slice(0, HISTORY_MAX_SHOWN);
    if (!hist.length) { closeList(); return; }
    // Invalidate any in-flight suggestion fetch so it can't overwrite history.
    clearTimeout(debounceTimer);
    suggestionRequest?.abort();
    seq++;
    items = hist;
    activeIdx = -1;
    showingHistory = true;
    render();
  }

  window._suggestHistory = showHistory;

  function applySuggestion(i) {
    if (i < 0 || i >= items.length) return;
    input.value = items[i];
    syncClearBtn();
    activeIdx = i;
    render();
    input.focus();
  }

  function syncClearBtn() { clearBtn.hidden = !input.value; syncUiState(); }

  // mousedown (not click) so it fires before the input's blur; keep focus in
  // the box so the user can type a new query right away.
  clearBtn.addEventListener('mousedown', e => {
    e.preventDefault();
    input.value = '';
    syncClearBtn();
    input.focus();
    showHistory();    // cleared + focused: offer recent searches
  });
  // Mobile: touchend fires instead of mousedown; mirror the same behaviour.
  clearBtn.addEventListener('touchend', e => {
    e.preventDefault();
    input.value = '';
    syncClearBtn();
    input.focus();
    showHistory();
  });
  syncClearBtn();

  async function fetchSuggestions(q) {
    const mySeq = ++seq;
    suggestionRequest?.abort();
    suggestionRequest = new AbortController();
    try {
      const data = await window.api('/alexa/suggest/?q=' + encodeURIComponent(q), undefined,
        { signal: suggestionRequest.signal });
      if (mySeq !== seq || input.value.trim() !== q) return;
      items = (data.suggestions || []).slice(0, 8);
      activeIdx = -1;
      showingHistory = false;
      lastQuery = q;
      render();
    } catch (_) {
      // Suggestions are best-effort; stay silent on failure.
    }
  }

  window.fetchSuggestions = fetchSuggestions;

  input.addEventListener('input', () => {
    const q = input.value.trim();
    syncClearBtn();
    closeList(); // Invalidate the previous request before the debounce starts.
    // Empty box: fall back to recent searches; links get no suggestions.
    // Only when the box is actually focused — synthetic input events (e.g.
    // clearUiAfterPlaybackReset emptying the box after "Clear") must not
    // pop the history dropdown open on an unfocused input.
    if (!q) {
      if (document.activeElement === input) showHistory();
      else closeList();
      return;
    }
    if (isYoutubeLinkLike(q)) { closeList(); return; }
    debounceTimer = setTimeout(() => fetchSuggestions(q), 180);
  });

  // Clicking/tabbing into the search bar surfaces recent searches or suggestions.
  input.addEventListener('focus', () => {
    const q = input.value.trim();
    if (!q) {
      showHistory();
    } else if (!isYoutubeLinkLike(q)) {
      if (items.length > 0 && !showingHistory && lastQuery === q) {
        listEl.hidden = false;
        input.setAttribute('aria-expanded', 'true');
      } else {
        fetchSuggestions(q);
      }
    }
  });

  input.addEventListener('keydown', e => {
    const open = !listEl.hidden && items.length;
    if (e.key === 'ArrowDown' && open) {
      e.preventDefault();
      activeIdx = (activeIdx + 1) % items.length;
      applySuggestion(activeIdx);
    } else if (e.key === 'ArrowUp' && open) {
      e.preventDefault();
      activeIdx = (activeIdx - 1 + items.length) % items.length;
      applySuggestion(activeIdx);
    } else if (e.key === 'Enter') {
      closeList();
      const query = input.value.trim();
      if (!query) return;
      // A pasted YouTube / YT Music link must play directly, not be searched
      // for. device.js exposes the shared submit path on the owner remote;
      // jam guests (no device.js) just search as before.
      if (window.submitPlayQuery) {
        window.submitPlayQuery(query);
      } else {
        if (typeof window._recordSearchHistory === 'function') window._recordSearchHistory(query);
        if (window.runSearch) window.runSearch(query);
      }
    } else if (e.key === 'Escape') {
      closeList();
    }
  });

  input.addEventListener('blur', () => setTimeout(closeList, 120));

  // Programmatic input updates do not focus the field, so no blur event is
  // guaranteed. Result clicks and navigation must still dismiss the list.
  document.addEventListener('pointerdown', e => {
    if (!e.target.closest('.header-search-wrap')) closeList();
  });
})();

  window.runSearch = runSearch;
  window.openResults = openResults;
  window.closeResults = closeResults;
  window.deactivateSearchResults = deactivateSearchResults;
  window.renderResults = renderResults;
  window.updateResultsActive = updateResultsActive;
  window.scrollResultsToTop = scrollResultsToTop;
  window._closeAllMoreMenus = _closeAllMoreMenus;
})();
