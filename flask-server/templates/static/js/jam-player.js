/* Room state is authoritative. This audio element only follows selected output state. */
(() => {
  'use strict';
  const $ = id => document.getElementById('jam-session-' + id);
  const audio = $('audio');
  if (!audio) return;
  const panel = document.getElementById('jam-session');
  let state = null, busy = false, stopped = true, current = '', lastSuccess = Date.now();
  let timer, generation = 0, requestRunning = false, pollAgain = false, requestedState = null;
  let inviteDevice;
  try { inviteDevice = sessionStorage.getItem('musicbox_jam_device_id') || sessionStorage.getItem('musicbox_browser_id'); } catch (_) {}
  const fallbackDevice = 'browser-' + crypto.randomUUID();
  let lastAudioRetry = 0, lastSeek = -1, pendingSeek = null;
  let playAttempt = null, autoplayBlocked = false;
  let durationReportedFor = '';
  const POLL_INTERVAL_MS = 1000;
  const LOCAL_DRIFT_TOLERANCE_MS = 250;
  let renderedOutputs, renderedMembers, renderedVolumes;
  let commandTail = Promise.resolve();
  let volumeAcknowledgements = [];
  const volumeTimers = new Map();

  function deviceId() {
    return (requestedState?.host ? window.browserPlayback?.id : inviteDevice) || fallbackDevice;
  }
  const error = message => { $('error').textContent=message; $('error').hidden=!message; };
  const notice = message => { $('notice').textContent=message; $('notice').hidden=!message; };
  const api = window.api;

  function publishPlayback(playback) {
    const output = state?.outputs.find(item => playback.selected.includes(item.device) && item.device === deviceId())
      || state?.outputs.find(item => playback.selected.includes(item.device));
    const localCursor = playback.mode === 'single' && listensInBrowser() &&
      current === playback.entry_id && lastSeek === playback.seek_revision &&
      !pendingSeek && !audio.seeking && audio.readyState >= 1;
    const snapshot = {
      ...playback,
      position_ms: localCursor ? Math.round(audio.currentTime * 1000) : playback.position_ms,
      playback_confirmed: playback.playback_confirmed &&
        (!playback.playing || playback.playback_running !== false),
      jam_playback: true,
      playback_revision: 0,
      state_updated_at: (playback.server_time_ms || Date.now()) / 1000,
      started_at: (playback.server_time_ms || Date.now()) / 1000,
      volume: output?.volume
    };
    window.handleNpUpdate?.(snapshot);
    return snapshot;
  }

  function send(command) {
    const session = generation;
    const run = commandTail.then(async () => {
      if (session !== generation || !requestedState?.active) throw new Error('This Jam has ended.');
      if (!state) {
        const fresh = await api('/api/jam/state/?device_id=' + encodeURIComponent(deviceId()));
        if (session !== generation || !fresh.active) throw new Error('This Jam has ended.');
        state = fresh;
      }
      const playback = state.playback;
      const {action, ...fields} = await command(playback);
      if (session !== generation) throw new Error('This Jam has ended.');
      const result = await api('/api/jam/control/', {
        ...fields, action, revision: playback.revision, command_id: crypto.randomUUID()
      });
      if (session !== generation) return result;
      if (result.playback && result.playback.revision >= state.playback.revision) {
        state = {...state, playback: result.playback};
        if (action === 'seek') syncAudio();
        result.now_playing = publishPlayback(state.playback);
        result.paused = !state.playback.playing;
      }
      return result;
    });
    commandTail = run.catch(() => {});
    return run;
  }

  async function tracksFor(body) {
    const listId = body.playlist_id || body.query?.match(/[?&]list=([A-Za-z0-9_-]+)/)?.[1];
    if (listId) {
      const result = await api('/api/library/playlists/' + encodeURIComponent(listId) + '?playback=1&limit=5000');
      return result.tracks || [];
    }
    if (body.queue_items) return body.queue_items;
    if (body.video_id) return [body];
    const video = body.query?.match(/(?:[?&]v=|youtu\.be\/)([A-Za-z0-9_-]{11})/)?.[1];
    if (video) return [{video_id: video, title: 'YouTube track'}];
    if (!body.query) return [];
    const result = await api('/alexa/search/?q=' + encodeURIComponent(body.query));
    return (result.songs || []).slice(0, 1);
  }

  const playbackCommands = new Set(['play', 'pause', 'stop', 'resume', 'next', 'previous', 'repeat', 'volume']);
  const playbackPaths = new Set([
    '/alexa/play/', '/alexa/play_queue/', '/alexa/queue_add/', '/alexa/queue_remove/',
    '/alexa/queue_reorder/', '/alexa/shuffle_queue/', '/alexa/seek/', '/alexa/clear/'
  ]);

  window.api = async function (path, body, options) {
    if (!requestedState?.active) return api(path, body, options);
    if (path.startsWith('/alexa/volume/') && !body) {
      const output = state?.outputs.find(item => state.playback.selected.includes(item.device) && item.device === deviceId())
        || state?.outputs.find(item => state.playback.selected.includes(item.device));
      return {available: !!output, volume: output?.volume ?? Math.round(audio.volume * 100)};
    }
    const playerCommand = path === '/alexa/command/' && playbackCommands.has(body?.action);
    if (!body || (!playerCommand && !playbackPaths.has(path))) return api(path, body, options);
    let addedCount;
    const result = await send(async playback => {
      switch (path) {
        case '/alexa/command/': {
          if (body.action !== 'volume') {
            return {action: {stop: 'pause', resume: 'play'}[body.action] || body.action};
          }
          const device = playback.selected.includes(deviceId()) ? deviceId() : playback.selected[0];
          if (!device) throw new Error('Choose a Jam audio output first.');
          if (device === deviceId() && !playback.targets?.[device]?.startsWith('alexa:')) {
            audio.volume = Math.max(0, Math.min(100, Number(body.value))) / 100;
          }
          return {action: 'volume', device_id: device, value: Number(body.value)};
        }
        case '/alexa/seek/':
          if (body.video_id && body.video_id !== playback.video_id) throw new Error('The Jam song has changed.');
          return {action: 'seek', position_ms: body.position_ms};
        case '/alexa/queue_remove/':
          return {action: 'remove', entry_id: playback.queue[body.index]?.entry_id};
        case '/alexa/queue_reorder/':
          return {action: 'reorder', from: body.from_index, to: body.to_index};
        case '/alexa/shuffle_queue/':
          return {action: 'shuffle'};
        case '/alexa/clear/':
          return {action: 'clear'};
        default: {
          if (!body.force_radio && Number.isInteger(body.queue_index) &&
              playback.queue[body.queue_index]?.video_id === body.video_id) {
            return {action: 'select', index: body.queue_index};
          }
          const tracks = await tracksFor(body);
          if (!tracks.length) throw new Error('No playable songs found for the Jam.');
          if (path === '/alexa/queue_add/') {
            addedCount = tracks.length;
            return {action: body.position === 'next' ? 'next_items' : 'append', tracks};
          }
          if (body.force_radio) return {action: 'radio', tracks};
          if (body.shuffle) {
            for (let i = tracks.length - 1; i > 0; i--) {
              const j = Math.floor(Math.random() * (i + 1));
              [tracks[i], tracks[j]] = [tracks[j], tracks[i]];
            }
          }
          const target = body.target_video_id && tracks.findIndex(track => track.video_id === body.target_video_id);
          const index = target >= 0 ? Number(target) : body.shuffle ? 0 : (body.start_index || 0);
          return {action: 'queue', tracks, index};
        }
      }
    });
    if (addedCount !== undefined) result.added_count = addedCount;
    result.video_id = result.now_playing?.video_id;
    return result;
  };
  function lockControls() {
    for(const node of panel.querySelectorAll('#jam-session-host input, #jam-session-members button')) {
      if(busy) {if(!node.hasAttribute('data-before-busy'))node.dataset.beforeBusy=node.disabled?'1':'0';node.disabled=true;}
      else if(node.hasAttribute('data-before-busy')) {node.disabled=node.dataset.beforeBusy==='1';delete node.dataset.beforeBusy;}
    }
  }
  async function control(action, fields={}) {
    if(busy || !state?.active) return;
    busy=true;lockControls();
    try { await send(() => ({...fields, action}));error('');await poll(); }
    catch(e) { error(e.message); } finally { busy=false;lockControls(); }
  }
  function button(label, run, style='') {const b=document.createElement('button');b.type='button';b.textContent=label;b.className=style;b.onclick=run;return b;}
  function text(tag, value) {const el=document.createElement(tag);el.textContent=value;return el;}
  function render() {
    const p=state.playback;
    $('people').textContent = state.member_count === 1 ? '1 person in the Jam' : `${state.member_count} people in the Jam`;
    $('host').hidden = !state.host && !p.selected.includes(deviceId());
    $('multiple').closest('label').hidden = !state.host;
    $('multiple').checked = p.mode === 'multiple';
    const echoSelected = p.selected.some(device => device.startsWith('echo:') ||
      p.targets?.[device]?.startsWith('alexa:'));
    $('multiple').disabled = echoSelected;
    $('multiple').closest('label').title = echoSelected ? 'Alexa plays in single-device mode.' : '';
    $('outputs').hidden = !state.host;
    if (state.host) renderOutputs(p);
    renderMembers();
    const volumes = state.outputs.filter(output =>
      p.selected.includes(output.device) && (state.host && p.mode === 'single' || output.device === deviceId()));
    const volumeKey = JSON.stringify(volumes.map(({ device, name, online, volume }) => [device, name, online, volume]));
    if (volumeKey !== renderedVolumes && !$('volumes').contains(document.activeElement)) {
      renderedVolumes = volumeKey;
      $('volumes').replaceChildren(...volumes.map(volumeControl));
    }
    lockControls();
  }

  function renderOutputs(playback) {
    const container = $('outputs');
    const displayedOutputs = state.outputs.map(({ device, username, name, online, error, devices }) =>
      [device, username, name, online, error, devices]);
    const key = JSON.stringify([displayedOutputs, playback.mode, playback.selected, playback.targets]);
    if (key === renderedOutputs || container.contains(document.activeElement)) return;
    renderedOutputs = key;
    const groups = new Map();
    for (const output of state.outputs.filter(output => output.online)) {
      const username = output.username || state.host_name || 'Host';
      if (!groups.has(username)) groups.set(username, []);
      groups.get(username).push(output);
    }

    const rows = [];
    for (const [username, outputs] of groups) {
      rows.push(text('h5', username));
      for (const output of outputs) {
        const devices = output.devices?.length ? output.devices : [{ id: 'current', name: output.name, active: true }];
        const target = playback.targets?.[output.device] || devices.find(device => device.active)?.id || devices[0]?.id;
        for (const option of devices.filter(device => device.online !== false)) {
          const echo = option.kind === 'alexa' || option.id.startsWith('alexa:');
          const selected = playback.selected.includes(output.device) && target === option.id;
          const row = document.createElement('label');
          row.className = 'jam-output';
          const name = text('span', option.name);
          const singleOnly = echo && playback.mode === 'multiple';
          name.append(text('small', singleOnly ? 'Single-output playback only' :
            output.error || (selected ? 'Selected' : 'Available')));
          const check = document.createElement('input');
          check.type = 'checkbox';
          check.checked = selected;
          check.disabled = singleOnly;
          check.onchange = () => {
            const devices = state.playback.selected.filter(id => id !== output.device);
            const selected = check.checked
              ? [...(state.playback.mode === 'multiple' ? devices : []), output.device]
              : devices;
            const targets = { ...state.playback.targets };
            if (option.id !== 'current') targets[output.device] = option.id;
            control('configure', { mode: state.playback.mode, selected, targets });
          };
          row.append(name, check);
          rows.push(row);
        }
      }
    }
    container.replaceChildren(...(rows.length ? rows : [text('p', 'No connected audio outputs.')]));
  }

  function renderMembers() {
    const participants = state.participants || state.members;
    const key = JSON.stringify([state.host_name, state.host, participants]);
    if (key === renderedMembers) return;
    renderedMembers = key;
    const host = document.createElement('div');
    host.className = 'jam-member';
    host.append(text('span', state.host_name || (state.host ? 'You' : 'Host')), text('small', 'Host'));
    $('members').replaceChildren(host, ...participants.map(member => {
        const row = document.createElement('div');
        row.className = 'jam-member';
        row.append(text('span', member.name));
        if (state.host) row.append(button('Remove', async () => {
          if (!confirm(`Remove ${member.name} from this Jam?`)) return;
          try {
            await api('/alexa/jam/remove/', { member_id: member.id });
            await poll();
          } catch (e) { error(e.message); }
        }));
        return row;
      }));
  }

  function volumeControl(output) {
    const row = document.createElement('label');
    row.className = 'jam-volume';
    const target = state.playback.targets?.[output.device];
    const local = output.device === deviceId() && !target?.startsWith('alexa:');
    const slider = document.createElement('input');
    slider.type = 'range';
    slider.className = 'jam-volume-input';
    slider.max = '100';
    slider.value = String(output.volume ?? (local ? Math.round(audio.volume * 100) : 50));
    slider.disabled = !output.online;
    slider.setAttribute('aria-label', 'Volume: ' + output.name);
    const value = document.createElement('output');
    value.value = slider.value;
    slider.style.setProperty('--val', slider.value);
    slider.oninput = () => {
      value.value = slider.value;
      slider.style.setProperty('--val', slider.value);
      const volume = Number(slider.value);
      if (local) {
        audio.volume = volume / 100;
        return;
      }
      clearTimeout(volumeTimers.get(output.device));
      volumeTimers.set(output.device, setTimeout(async () => {
        volumeTimers.delete(output.device);
        try { await api('/api/jam/control/', { action: 'volume', device_id: output.device, value: volume }); }
        catch (e) { error(e.message); }
      }, 150));
    };
    const label = state.playback.selected.length > 1 ? output.name : 'Volume';
    row.append(text('span', label), slider, value);
    return row;
  }

  function listensInBrowser(device = deviceId()) {
    return state?.listen && !state.playback.targets?.[device]?.startsWith('alexa:');
  }

  function applyPendingSeek() {
    if (!pendingSeek || audio.readyState < 1 || audio.seeking) return;
    const seek = pendingSeek;
    pendingSeek = null;
    lastSeek = seek.revision;
    if (Math.abs(audio.currentTime - seek.seconds) > 0.02) audio.currentTime = seek.seconds;
  }

  function playAudio() {
    if (playAttempt || autoplayBlocked || !audio.paused || audio.ended) return;
    const attempt = audio.play();
    playAttempt = attempt;
    attempt.then(() => {
      if (playAttempt !== attempt) return;
      notice('');
      enable.hidden = true;
    }).catch(failure => {
      if (playAttempt !== attempt || failure.name === 'AbortError') return;
      if (failure.name === 'NotAllowedError') {
        autoplayBlocked = true;
        notice('Tap Enable audio to listen on this browser.');
        enable.hidden = false;
      }
    }).finally(() => {
      if (playAttempt === attempt) playAttempt = null;
    });
  }

  function syncAudio() {
    const playback = state.playback;
    if (!listensInBrowser() || !playback.video_id) {
      audio.pause();
      audio.playbackRate = 1;
      pendingSeek = null;
      lastSeek = -1;
      return;
    }

    if (audio.error && Date.now() - lastAudioRetry > 5000) {
      lastAudioRetry = Date.now();
      current = '';
    }
    if (current !== playback.entry_id) {
      current = playback.entry_id;
      lastSeek = -1;
      pendingSeek = null;
      playAttempt = null;
      durationReportedFor = '';
      audio.src = '/api/jam/audio/' + encodeURIComponent(playback.video_id);
      audio.load();
    }
    if (lastSeek !== playback.seek_revision && pendingSeek?.revision !== playback.seek_revision) {
      pendingSeek = { revision: playback.seek_revision, seconds: playback.position_ms / 1000 };
    }
    applyPendingSeek();

    // Explicit seek revisions move the media cursor once. Room snapshots can
    // lag while an output buffers, so treat ordinary drift as a rate adjustment.
    const drift = playback.position_ms - audio.currentTime * 1000;
    const canCorrect = playback.mode === 'multiple' && playback.playback_confirmed &&
      playback.playing && !audio.paused && !audio.seeking && !pendingSeek && !audio.ended;
    const rate = canCorrect && Math.abs(drift) > LOCAL_DRIFT_TOLERANCE_MS
      ? 1 + Math.max(-0.04, Math.min(0.04, drift / 20000))
      : 1;
    if (Math.abs(audio.playbackRate - rate) >= 0.005) audio.playbackRate = rate;

    if (playback.playing) {
      if (window.browserPlayback && !window.browserPlayback.audio.paused) window.browserPlayback.audio.pause();
      playAudio();
    } else {
      audio.pause();
    }
  }

  function refreshSoon() {
    if (stopped) return;
    if (requestRunning) {
      pollAgain = true;
      return;
    }
    clearTimeout(timer);
    void poll();
  }

  async function poll() {
    if (stopped || requestRunning) return;
    const revision = generation;
    requestRunning = true;
    try {
      const device = deviceId();
      const version = state?.playback.queue_epoch
        ? '&queue_epoch=' + encodeURIComponent(state.playback.queue_epoch) + '&queue_version=' + state.playback.queue_version
        : '';
      const data = await api('/api/jam/state/?device_id=' + encodeURIComponent(device) + version);
      if (revision !== generation) return;
      if (!data.active) {
        window.renderJam(data);
        return;
      }
      if (state && state.playback.queue_epoch === data.playback.queue_epoch &&
          data.playback.revision < state.playback.revision) return;
      if (data.url && requestedState?.url !== data.url) {
        window.renderJam(data);
        if (revision !== generation) return;
      }
      if (!data.playback.queue) data.playback.queue = state.playback.queue;
      state = data;
      publishPlayback(state.playback);
      lastSuccess = Date.now();
      render();
      if (state.error) error(state.error);
      syncAudio();
      const playingInBrowser = listensInBrowser(device);
      const currentTrack = playingInBrowser && current === state.playback.entry_id;
      const settling = !!pendingSeek || audio.seeking || lastSeek !== state.playback.seek_revision;
      const confirmed = currentTrack && !settling && (audio.readyState >= 3 || audio.ended) && !audio.error;
      const presence = await api('/api/jam/presence/', {
        device_id: device,
        name: 'This browser',
        error: playingInBrowser && audio.error ? 'Audio unavailable' : '',
        kind: 'phone',
        devices: [{ id: 'phone', kind: 'phone', name: 'This browser', active: true, online: true }],
        ack: volumeAcknowledgements,
        status: {
          target_id: 'phone',
          seek_revision: Math.max(0, lastSeek),
          video_id: currentTrack ? state.playback.video_id : '',
          entry_id: currentTrack ? current : '',
          playing: currentTrack && !audio.paused && !audio.ended,
          ended: confirmed && audio.ended,
          confirmed,
          processing: playingInBrowser && (settling || state.playback.playing && !confirmed),
          position_ms: Math.max(0, Math.round(audio.currentTime * 1000)),
          volume: Math.round(audio.volume * 100)
        }
      });
      if (revision !== generation) return;
      volumeAcknowledgements = [];
      for (const command of presence.commands || []) {
        if (command.action === 'volume') {
          audio.volume = command.value / 100;
          volumeAcknowledgements.push(command.id);
        }
      }
    } catch (e) {
      if (revision !== generation) return;
      error(e.message);
      if (Date.now() - lastSuccess > 12000) {
        audio.pause();
        lastSeek = -1;
        pendingSeek = null;
      }
    } finally {
      requestRunning = false;
      clearTimeout(timer);
      if (!stopped) timer = setTimeout(poll, pollAgain ? 0 : POLL_INTERVAL_MS);
      pollAgain = false;
    }
  }

  function syncPlayback(value) {
    const epoch = value.queue_epoch || value.playback?.queue_epoch;
    const currentEpoch = state?.playback?.queue_epoch || requestedState?.queue_epoch || requestedState?.playback?.queue_epoch;
    if (requestedState?.active && value.active && !stopped &&
        (requestedState.url === value.url || (epoch && epoch === currentEpoch))) {
      // Rotating an invite changes the URL, never the current audio source.
      requestedState = value;
      return;
    }
    requestedState = value;
    generation++;
    clearTimeout(timer);
    stopped = !value.active;
    state = null;
    current = '';
    lastSeek = -1;
    pendingSeek = null;
    playAttempt = null;
    autoplayBlocked = false;
    durationReportedFor = '';
    lastSuccess = Date.now();
    audio.playbackRate = 1;
    renderedOutputs = renderedMembers = renderedVolumes = undefined;
    volumeAcknowledgements = [];
    for (const timeout of volumeTimers.values()) clearTimeout(timeout);
    volumeTimers.clear();
    error('');
    notice('');
    $('enable-audio').hidden = true;
    audio.pause();
    if (!stopped) {
      window.stopSSE?.();
      poll();
    } else if (!window.JAM_GUEST) {
      window.browserPlayback?.poll?.().catch(() => {});
      window.connectSSE?.();
    }
  }
  const enable = button('Enable audio', () => {
    autoplayBlocked = false;
    playAudio();
  }, 'btn-accent');
  enable.id = 'jam-session-enable-audio';
  enable.hidden = true;
  $('notice').after(enable);
  audio.addEventListener('loadedmetadata', () => {
    if (!listensInBrowser() || current !== state.playback.entry_id) return;
    applyPendingSeek();
    if (state.playback.duration_ms || durationReportedFor === current ||
        !Number.isFinite(audio.duration) || audio.duration <= 0) return;
    const entry = current;
    const duration = Math.round(audio.duration * 1000);
    durationReportedFor = entry;
    send(() => ({ action: 'duration', entry_id: entry, duration_ms: duration }))
      .catch(() => { if (durationReportedFor === entry) durationReportedFor = ''; });
  });
  audio.addEventListener('seeked', () => {
    if (!listensInBrowser()) return;
    applyPendingSeek();
    if (!audio.seeking) refreshSoon();
  });
  audio.addEventListener('ended', refreshSoon);
  $('multiple').onchange=()=>control('configure',{mode:$('multiple').checked?'multiple':'single',selected:$('multiple').checked?state.playback.selected.filter(id => !state.playback.targets?.[id]?.startsWith('alexa:')):state.playback.selected.slice(0,1),targets:state.playback.targets});
  window.syncJamPlayback = syncPlayback;
  if (window.jamPlaybackState) syncPlayback(window.jamPlaybackState);
  window.addEventListener('pagehide', () => {
    audio.pause();
    clearTimeout(timer);
    stopped = true;
    generation++;
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted && requestedState?.active) syncPlayback(requestedState);
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshSoon(); });
})();
