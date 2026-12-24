/* In-player lyrics: optional, timestamp-free, and synchronized to playback. */
(function () {
  'use strict';
  const $ = id => document.getElementById(id);
  const tab = $('np-tab-lyrics'), queueTab = $('np-tab-queue');
  if (!tab || !queueTab || window.JAM_GUEST) return;
  const panel = $('np-lyrics-panel'), queue = $('np-queue-list'), lines = $('np-lyrics-lines');
  const romanizeButton = $('np-romanize');
  const romanizeHome = romanizeButton.parentElement;
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const section = $('now-playing-section');
  const fullscreenButton = $('np-fullscreen-toggle');
  const fullscreenLyrics = $('np-fullscreen-lyrics');
  const currentLyric = fullscreenLyrics.querySelector('.np-fullscreen-current');
  const nearbyLyrics = fullscreenLyrics.querySelectorAll('.np-fullscreen-nearby');
  const desktop = matchMedia('(min-width: 900px)');
  const cache = new Map();
  let fullscreen = false;
  let ownsFullscreen = false;
  let fullscreenRequest = false;
  let video = '', revision = 0, data = null, active = -1, selected = false, followAfter = 0;
  let originals = [], romanized = null, romanizedWords = [], showingRomanized = false, romanizerLoading = null;
  let seekSelection = null;
  function renderFullscreenLyrics(animateLayout = true) {
    const timed = fullscreen && Boolean(data?.lines?.length) && !tab.disabled;
    const layoutChanged = fullscreen && timed !== section.classList.contains('np-cover-left');
    const before = animateLayout && layoutChanged ? cover.getBoundingClientRect() : null;
    romanizeButton.hidden = fullscreen ? !timed || !originals.some(supportsRomanization) : !selected;
    fullscreenLyrics.hidden = !timed;
    section.classList.toggle('np-cover-left', timed);
    if (before) animateCover(before);
    currentLyric.replaceChildren();
    if (!timed) {
      nearbyLyrics.forEach(group => group.replaceChildren());
      return;
    }
    const text = showingRomanized ? romanized : originals;
    if (text[active]) {
      const line = document.createElement('div');
      line.textContent = text[active];
      currentLyric.append(line);
    }
    const context = [
      text.slice(Math.max(0, active - 2), Math.max(0, active)),
      text.slice(active + 1, active + 3)
    ];
    context.forEach((group, index) => {
      nearbyLyrics[index].replaceChildren(...group.map(lyric => {
        const row = document.createElement('div');
        row.textContent = lyric;
        return row;
      }));
    });
  }

  const cover = $('np-page-art');
  const glow = section.querySelector('.np-cover-glow');
  const samples = ['#624e5f', '#42475a', '#524139'].map(color => {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 1;
    canvas.style.background = color;
    glow.append(canvas);
    return canvas;
  });
  let sampledUrl;
  function sampleCover() {
    if (!fullscreen) return;
    const url = window.__appState?._currentTrack?.thumbnail || '';
    if (url === sampledUrl) return;
    sampledUrl = url;
    samples.forEach(canvas => canvas.getContext('2d').clearRect(0, 0, 1, 1));
    if (!url) return;
    const image = new Image();
    image.onload = () => {
      if (sampledUrl !== url) return;
      // Each canvas displays one averaged pixel. No cross-origin pixel read is needed.
      const w = image.naturalWidth, h = image.naturalHeight;
      const patches = [[.16, .18], [.57, .22], [.39, .58]];
      samples.forEach((canvas, i) => {
        const ctx = canvas.getContext('2d');
        ctx.imageSmoothingQuality = 'high';
        ctx.drawImage(image, patches[i][0]*w, patches[i][1]*h, .24*w, .24*h, 0, 0, 1, 1);
      });
    };
    image.src = url;
  }
  function moveColor(canvas, from) {
    const offset = () => Math.round(Math.random() * 64 - 32);
    const to = `translate(${offset()}%, ${offset()}%)`;
    const motion = canvas.animate([{transform: from}, {transform: to}], {
      duration: 4200 + Math.random() * 3200, easing: 'ease-in-out'
    });
    motion.onfinish = () => {
      if (fullscreen && !reduced.matches) moveColor(canvas, to);
    };
  }
  function syncColors() {
    sampleCover();
    samples.forEach(canvas => {
      canvas.getAnimations().forEach(animation => animation.cancel());
      if (fullscreen && !reduced.matches) moveColor(canvas, 'translate(0%, 0%)');
    });
  }
  reduced.addEventListener('change', syncColors);
  window.addEventListener('musicbox:track', sampleCover);
  let coverMotion;
  let idleTimer;
  function showFullscreenPointer() {
    if (!fullscreen) return;
    section.classList.remove('np-pointer-idle');
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => section.classList.add('np-pointer-idle'), 2200);
  }
  function animateCover(before) {
    coverMotion?.cancel();
    section.classList.add('np-resizing');
    const after = cover.getBoundingClientRect();
    if (!reduced.matches && before.width && after.width && desktop.matches) {
      coverMotion = cover.animate([
        { transformOrigin: '0 0', transform: `translate(${before.left - after.left}px, ${before.top - after.top}px) scale(${before.width / after.width})` },
        { transformOrigin: '0 0', transform: 'none' }
      ], { duration: 420, easing: 'cubic-bezier(.22,1,.36,1)' });
      // A previous motion may have queued its finish event before a track change.
      coverMotion.onfinish = event => {
        if (event.target === coverMotion) section.classList.remove('np-resizing');
      };
    } else {
      section.classList.remove('np-resizing');
    }
  }
  function setFullscreen(enabled) {
    const before = cover.getBoundingClientRect();
    coverMotion?.cancel();
    section.classList.add('np-resizing');
    fullscreen = enabled;
    if (enabled) fullscreenButton.before(romanizeButton);
    else romanizeHome.append(romanizeButton);
    syncColors();
    for (const event of ['pointermove', 'pointerdown', 'keydown']) {
      if (enabled) document.addEventListener(event, showFullscreenPointer, { passive: true });
      else document.removeEventListener(event, showFullscreenPointer);
    }
    clearTimeout(idleTimer);
    section.classList.remove('np-pointer-idle');
    if (enabled) showFullscreenPointer();
    section.classList.toggle('np-fullscreen', enabled);
    const label = enabled ? 'Exit fullscreen' : 'Enter fullscreen';
    fullscreenButton.setAttribute('aria-label', label);
    fullscreenButton.title = label;
    if (!enabled && ownsFullscreen) {
      ownsFullscreen = false;
      if (document.fullscreenElement === document.documentElement) document.exitFullscreen().catch(() => {});
    }
    renderFullscreenLyrics(false);
    animateCover(before);
    if (enabled) tick();
    syncAnimation();
  }

  fullscreenButton.hidden = false;
  fullscreenButton.addEventListener('click', async () => {
    if (fullscreen) { setFullscreen(false); return; }
    if (fullscreenRequest || !desktop.matches) return;
    setFullscreen(true);
    if (document.fullscreenElement || !document.documentElement.requestFullscreen) return;
    fullscreenRequest = true;
    try {
      await document.documentElement.requestFullscreen();
      ownsFullscreen = document.fullscreenElement === document.documentElement;
      if (ownsFullscreen && !fullscreen) {
        ownsFullscreen = false;
        await document.exitFullscreen();
      }
    } catch (_) { /* The viewport layout works when native fullscreen is unavailable. */ }
    finally { fullscreenRequest = false; }
  });
  document.addEventListener('fullscreenchange', () => {
    if (ownsFullscreen && !document.fullscreenElement) {
      ownsFullscreen = false;
      setFullscreen(false);
      if (!section.hidden && desktop.matches) fullscreenButton.focus();
    }
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && fullscreen && !event.defaultPrevented && !document.fullscreenElement) {
      setFullscreen(false);
      fullscreenButton.focus();
    }
  });
  desktop.addEventListener('change', () => { if (!desktop.matches && fullscreen) setFullscreen(false); });
  new MutationObserver(() => {
    if (fullscreen && (section.hidden || !document.body.classList.contains('now-playing-route'))) setFullscreen(false);
  }).observe(section, { attributes: true, attributeFilter: ['hidden'] });

  // Only explicit tab actions change selection, even while a new track loads.
  function select(lyrics) {
    seekSelection = null;
    selected = lyrics && !tab.disabled;
    if (!selected && !data?.lines?.length && !data?.text?.trim()) tab.disabled = true;
    tab.setAttribute('aria-selected', String(selected)); queueTab.setAttribute('aria-selected', String(!selected));
    tab.tabIndex = selected ? 0 : -1; queueTab.tabIndex = selected ? -1 : 0;
    panel.hidden = !selected; queue.hidden = selected;
    romanizeButton.hidden = !selected;
    if (selected) followAfter = 0;
    if (selected) tick();
    syncAnimation();
  }
  tab.onclick = () => {
    select(true);
    if (selected && !data?.lines?.length) refreshTiming();
  }; queueTab.onclick = () => select(false);
  for (const button of [tab, queueTab]) button.addEventListener('keydown', event => {
    if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
    event.preventDefault();
    const target = event.key === 'Home' ? queueTab : event.key === 'End' ? tab : button === tab ? queueTab : tab;
    if (!target.disabled) { select(target === tab); target.focus(); }
  });
  panel.addEventListener('wheel', () => { followAfter = performance.now() + 8000; }, {passive:true});
  panel.addEventListener('touchstart', () => { followAfter = performance.now() + 8000; }, {passive:true});
  panel.addEventListener('pointerdown', () => { followAfter = performance.now() + 8000; }, {passive:true});
  panel.addEventListener('keydown', event => {
    if (['ArrowDown','ArrowUp','PageDown','PageUp','Home','End'].includes(event.key)) followAfter = performance.now() + 8000;
  });
  const scriptRanges = [
    [/\p{Script=Devanagari}+/gu, 'devanagari'], [/\p{Script=Bengali}+/gu, 'bengali'],
    [/\p{Script=Gurmukhi}+/gu, 'gurmukhi'], [/\p{Script=Gujarati}+/gu, 'gujarati'],
    [/\p{Script=Tamil}+/gu, 'tamil'], [/\p{Script=Telugu}+/gu, 'telugu'],
    [/\p{Script=Kannada}+/gu, 'kannada'], [/\p{Script=Malayalam}+/gu, 'malayalam'],
    [/\p{Script=Oriya}+/gu, 'oriya'], [/\p{Script=Sinhala}+/gu, 'sinhala']
  ];
  function supportsRomanization(text) { return scriptRanges.some(([pattern]) => { pattern.lastIndex=0; return pattern.test(text); }); }
  let hindiLoading;
  function loadHindiRomanizer() {
    if (window.gomanizeTranslit) return Promise.resolve(window.gomanizeTranslit);
    if (!hindiLoading) hindiLoading = (async () => {
      const base = new URL('gomanize-1.2.1/', new URL(romanizeButton.dataset.romanizerSrc, location.href));
      if (!window.Go) await new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = new URL('wasm_exec.js', base);
        script.onload = resolve;
        script.onerror = () => reject(new Error('Hindi romanization could not load.'));
        document.head.append(script);
      });
      const go = new window.Go();
      const response = await fetch(new URL('gomanize.wasm', base));
      if (!response.ok) throw new Error('Hindi romanization could not load.');
      const { instance } = await WebAssembly.instantiate(await response.arrayBuffer(), go.importObject);
      go.run(instance);
      return window.gomanizeTranslit;
    })().catch(error => { hindiLoading = null; throw error; });
    return hindiLoading;
  }
  function loadRomanizer() {
    if (window.Sanscript) return Promise.resolve(window.Sanscript);
    if (!romanizerLoading) romanizerLoading = new Promise((resolve,reject) => {
      const script = document.createElement('script'); script.src = romanizeButton.dataset.romanizerSrc;
      script.onload = () => { if (window.Sanscript) resolve(window.Sanscript); else reject(new Error('Romanization could not load.')); };
      script.onerror = () => { script.remove(); romanizerLoading=null; reject(new Error('Romanization could not load. Try again.')); };
      document.head.append(script);
    });
    return romanizerLoading;
  }
  function renderLineText(line, text, words) {
    if (!words?.length) { line.textContent = text; return; }
    line.replaceChildren(...words.map(word => {
      const span = document.createElement('span');
      span.className = 'np-lyric-word';
      span.textContent = word.text;
      return span;
    }));
  }
  function showRomanized(enabled) {
    showingRomanized = enabled;
    const text = showingRomanized ? romanized : originals;
    [...lines.children].forEach((line, index) => {
      renderLineText(line, text[index], enabled ? romanizedWords[index] : data.lines?.[index]?.words);
    });
    tick();
    if (fullscreen) renderFullscreenLyrics();
    romanizeButton.setAttribute('aria-pressed',String(showingRomanized));
    romanizeButton.title = showingRomanized ? 'Show original lyrics' : 'Show words in English letters';
    romanizeButton.setAttribute('aria-label', showingRomanized ? 'Show original lyrics' : 'Show lyrics in English letters');
  }
  romanizeButton.onclick = async () => {
    if (showingRomanized) {
      showRomanized(false);
      return;
    }
    const request = revision, busySince = performance.now();
    romanizeButton.disabled = true; romanizeButton.setAttribute('aria-busy','true');
    try {
      // Paint the spinner before cached or local conversion begins.
      await new Promise(resolve => requestAnimationFrame(() => setTimeout(resolve, 0)));
      if (request !== revision) return;
      if (!romanized) {
        const [engine, hindi] = await Promise.all([
          loadRomanizer(),
          originals.some(text => /\p{Script=Devanagari}/u.test(text)) ? loadHindiRomanizer() : null
        ]);
        if (request !== revision) return;
        const convert = text => {
          let result = hindi ? text.replace(/\p{Script=Devanagari}+/gu, word =>
            hindi(word, { lexicon: true, schwaModel: true, rerank: true })) : text;
          for (const [pattern, scheme] of scriptRanges) result = result.replace(pattern, run => engine.t(run.normalize('NFC').replace(/[कखगजडढफय]़/g, pair => String.fromCharCode(0x958 + 'कखगजडढफय'.indexOf(pair[0]))), scheme, 'itrans', {
            preferred_alternates:{itrans:{A:'aa',I:'ee',U:'oo'}}
          }));
          return result;
        };
        romanized = originals.map(convert);
        romanizedWords = (data.lines || []).map(line => line.words?.map(word => ({
          ...word, text: convert(word.text)
        })));
      }
      await new Promise(resolve => setTimeout(resolve, Math.max(0, 220 - (performance.now() - busySince))));
      if (request !== revision) return;
      showRomanized(true);
    } catch (error) { window.toast?.(error.message, 'error'); }
    finally {
      if (request === revision) { romanizeButton.disabled=false; romanizeButton.removeAttribute('aria-busy'); }
    }
  };
  function paint(result) {
    data = result; active = -1; lines.replaceChildren();
    const timed = Array.isArray(result.lines) ? result.lines : [];
    const text = typeof result.text === 'string' ? result.text : '';
    const content = timed.length ? timed.map(line => line.text) : text.split('\n').filter(Boolean);
    originals = content; romanized = null; showingRomanized = false;
    romanizeButton.setAttribute('aria-pressed','false');
    romanizeButton.removeAttribute('aria-busy');
    romanizeButton.setAttribute('aria-label','Show lyrics in English letters');
    romanizeButton.disabled = !content.some(supportsRomanization);
    romanizeButton.title = romanizeButton.disabled ? 'English-letter conversion is not needed or unavailable for this script' : 'Show words in English letters';
    const unavailable = !content.some(line => typeof line === 'string' && line.trim());
    tab.disabled = unavailable && !selected;
    tab.title = unavailable ? 'Lyrics unavailable for this song' : 'Show lyrics';
    $('np-lyrics-timing-note').hidden = timed.length > 0;
    $('np-lyrics-credit').textContent = result.source || '';
    if (fullscreen) renderFullscreenLyrics();
    if (unavailable) {
      $('np-lyrics-timing-note').hidden = true;
      lines.textContent = 'Lyrics unavailable for this song.';
      romanizeButton.hidden = true;
      return;
    }
    if (!fullscreen) romanizeButton.hidden = !selected;
    const fragment = document.createDocumentFragment();
    content.forEach((text, index) => {
      const line = document.createElement(timed.length ? 'button' : 'p');
      line.className = 'np-lyric-line';
      renderLineText(line, text, timed[index]?.words);
      if (timed.length) {
        line.type = 'button'; line.title = 'Play from this line';
        const lineVideo = video;
        line.onclick = async () => {
          if (lineVideo !== video || preview || !window.progress?.seekTo) return;
          followAfter = 0;
          const position = timed[index].start_ms;
          const selection = { index, position, pending: true, expires: performance.now() + 8000 };
          seekSelection = selection;
          panel.scrollTo({ top: panel.scrollTop, behavior: 'instant' });
          panel.classList.add('lyric-seek');
          tick(position);
          try {
            await window.progress.seekTo(position);
          } finally {
            selection.pending = false;
            requestAnimationFrame(() => {
              if (seekSelection === selection || !seekSelection) panel.classList.remove('lyric-seek');
            });
          }
        };
      }
      fragment.append(line);
    });
    lines.append(fragment); panel.classList.toggle('untimed', !timed.length);
    panel.scrollTo({top:0, behavior:'instant'});
    tick();
  }
  let timingRetryAt = 0;
  async function refreshTiming() {
    if (performance.now() < timingRetryAt) return;
    timingRetryAt = performance.now() + 60000;
    const request = revision;
    try {
      const result = await window.api('/api/track/' + encodeURIComponent(video) + '/lyrics');
      if (request !== revision || !result.lines?.length) return;
      cache.set(video, result);
      paint(result);
    } catch (_) { /* Keep the plain lyrics available. */ }
  }
  const pending = new Map();
  function loadLyrics(id) {
    if (cache.has(id)) return Promise.resolve(cache.get(id));
    if (!pending.has(id)) {
      const request = window.api('/api/track/' + encodeURIComponent(id) + '/lyrics')
        .then(result => {
          if (result.lines?.length || result.text?.trim()) cache.set(id, result);
          if (cache.size > 20) cache.delete(cache.keys().next().value);
          return result;
        }).finally(() => pending.delete(id));
      pending.set(id, request);
    }
    return pending.get(id);
  }

  let warmTimer, warmId = '';
  window.warmNextTrack = (items, index) => {
    const item = index >= 0 ? items[index + 1] : null;
    const id = item?.video_id || '';
    if (id === warmId) return;
    clearTimeout(warmTimer);
    warmId = id;
    if (!id || id === video || navigator.connection?.saveData) return;
    warmTimer = setTimeout(() => {
      if (id === video) return;
      window.preloadNowPlayingArtwork?.(item);
      loadLyrics(id).catch(() => {}); // Foreground playback retries failed preloads.
    }, 400);
  };

  // Alexa starts buffered audio before its PlaybackStarted callback arrives.
  // Bridge only that brief gap with cached lyrics. Playback, queue and artwork
  // remain authoritative, and an unconfirmed transition expires once.
  let preview = null, previewTimer;
  function trackChanged() {
    clearTimeout(previewTimer);
    preview = null;
    changeLyrics(window.__appState?._currentTrack?.video_id || '');
  }
  window.syncLyricsBoundary = np => {
    const next = np.buffered_next_video;
    const elapsed = np.boundary_elapsed_ms;
    if (!next || next === np.video_id || np.video_id !== window.__appState?._currentTrack?.video_id ||
        np.playback_output !== 'alexa' || np.playing || np.playback_processing || np.handoff_pending ||
        !Number.isFinite(elapsed) || elapsed < 0 || elapsed >= 3000 || !cache.has(next) ||
        window.browserPlayback?.owns()) {
      if (preview) trackChanged();
      return;
    }
    if (preview?.next === next || (!selected && !fullscreen)) return;
    clearTimeout(previewTimer);
    preview = { next, end: performance.now() - elapsed };
    previewTimer = setTimeout(trackChanged, 3000 - elapsed);
    changeLyrics(next);
  };
  async function changeLyrics(next) {
    if (next === video) return;
    video = next; const request = ++revision;
    timingRetryAt = performance.now() + 60000;
    data = null; active = -1; seekSelection = null; followAfter = 0;
    panel.classList.remove('lyric-seek');
    lines.replaceChildren();
    panel.scrollTo({top:0, behavior:'instant'});
    $('np-lyrics-credit').textContent = '';
    $('np-lyrics-timing-note').hidden = true;
    romanizeButton.disabled = true;
    tab.disabled = !selected;
    if (selected) lines.textContent = 'Loading lyrics…';
    if (fullscreen) renderFullscreenLyrics();
    if (!video) { lines.replaceChildren(); return; }
    try {
      const result = await loadLyrics(video);
      if (request === revision) paint(result);
    } catch (_) {
      if (request === revision) paint({});
    }
  }
  let frame = 0;
  let lastScrollCheck = -Infinity;
  function tick(seekPosition) {
    if ((!selected && !fullscreen) || document.hidden || !data?.lines?.length) return;
    const local = window.browserPlayback;
    let position = preview ? Math.max(0, performance.now() - preview.end) :
      seekPosition ?? (local?.owns() ? local.audio.currentTime * 1000 : window.progress?.livePosition?.());
    if (!Number.isFinite(position)) return;
    if (seekSelection && (performance.now() >= seekSelection.expires ||
        (!seekSelection.pending && Math.abs(position - seekSelection.position) < 500))) {
      seekSelection.confirmed = true;
    }
    if (seekSelection && !seekSelection.confirmed) position = seekSelection.position;
    let next = -1;
    for (let i = 0; i < data.lines.length; i++) { if (position >= data.lines[i].start_ms) next = i; else break; }
    if (seekSelection && !seekSelection.confirmed) next = seekSelection.index;
    if (seekSelection?.confirmed && next !== seekSelection.index) seekSelection = null;
    if (next !== active) {
      if (lines.children[active]) { lines.children[active].classList.remove('current'); lines.children[active].removeAttribute('aria-current'); }
      active = next;
      if (lines.children[active]) { lines.children[active].classList.add('current'); lines.children[active].setAttribute('aria-current','true'); }
      if (fullscreen) renderFullscreenLyrics();
    }
    if (fullscreen) return;
    const line = lines.children[active];
    const words = showingRomanized ? romanizedWords[active] : data.lines[active]?.words;
    if (line && words?.length) {
      let currentWord = -1;
      for (let i = 0; i < words.length && position >= words[i].start_ms; i++) currentWord = i;
      const previous = line.querySelector('.current-word');
      const current = line.children[currentWord];
      if (previous !== current) {
        previous?.classList.remove('current-word');
        current?.classList.add('current-word');
        for (let i = 0; i < words.length; i++) {
          line.children[i].classList.toggle('sung-word', i < currentWord);
        }
      }
      if (current && !reduced.matches) {
        const start = words[currentWord].start_ms;
        const end = words[currentWord + 1]?.start_ms ?? data.lines[active].end_ms
          ?? Math.min(start + 700, data.lines[active + 1]?.start_ms ?? Infinity);
        const progress = Math.max(0, Math.min(1, (position - start) / Math.max(1, end - start)));
        current.style.setProperty('--word-fill', (progress * 100).toFixed(1) + '%');
      }
    }
    const now = performance.now();
    if (line && !seekSelection && now >= followAfter && (seekPosition !== undefined || now - lastScrollCheck >= 250)) {
      lastScrollCheck = now;
      const target = Math.max(0, line.offsetTop - panel.clientHeight * .38);
      if (Math.abs(panel.scrollTop - target) > 8) panel.scrollTo({top:target, behavior:reduced.matches || panel.classList.contains('lyric-seek') ? 'instant' : 'smooth'});
    }
  }
  function animate() {
    frame = 0;
    tick();
    if ((selected || fullscreen) && !document.hidden) frame = requestAnimationFrame(animate);
  }
  function syncAnimation() {
    if (frame) cancelAnimationFrame(frame);
    frame = (selected || fullscreen) && !document.hidden ? requestAnimationFrame(animate) : 0;
  }
  document.addEventListener('visibilitychange', syncAnimation);
  window.addEventListener('musicbox:track', trackChanged);
  window.addEventListener('pagehide', () => { if (frame) cancelAnimationFrame(frame); frame = 0; });
  window.addEventListener('pageshow', syncAnimation);
  trackChanged();
})();
