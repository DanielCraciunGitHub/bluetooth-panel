/* ── State ── */
const state = {
  connected: false,
  connectedAddr: null,
  connectedName: null,
  scanning: false,
  playing: false,
  currentTitle: null,   // YouTube video title, or null for radio streams
  devices: {},   // mac → {address, name}
};


/* ── WebSocket ── */
let ws = null;

function initWS() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  ws = new WebSocket(`${proto}://${location.host}/api/ws/events`);

  ws.onopen = () => console.log('[WS] connected');

  ws.onmessage = ({ data }) => {
    let ev;
    try { ev = JSON.parse(data); } catch { return; }

    switch (ev.type) {
      case 'init':
        if (ev.connected_address) {
          state.connected    = true;
          state.connectedAddr = ev.connected_address;
          state.connectedName = ev.connected_name || ev.connected_address;
        }
        (ev.devices || []).forEach(d => addDevice(d.address, d.name));
        renderStatus();
        break;

      case 'device_found':
        addDevice(ev.address, ev.name);
        break;

      case 'connected':
        state.connected    = true;
        state.connectedAddr = ev.address;
        state.connectedName = ev.name || ev.address;
        renderStatus();
        toast(`Connected to ${state.connectedName}`, 'success');
        break;

      case 'disconnected':
        state.connected    = false;
        state.connectedAddr = null;
        state.connectedName = null;
        renderStatus();
        toast('Device disconnected', 'info');
        break;

      case 'scan_done':
        state.scanning = false;
        renderScan();
        break;

      case 'ping':
        break;  // keep-alive, ignore
    }
  };

  ws.onclose = () => {
    console.log('[WS] closed — retrying in 4s');
    setTimeout(initWS, 4000);
  };

  ws.onerror = (e) => console.error('[WS] error', e);
}

/* ── Boot ── */
async function boot() {
  initWS();
  await fetchStatus();
  await fetchDevices();
}

async function fetchStatus() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    const dot = document.getElementById('adapter-dot');
    const txt = document.getElementById('adapter-text');
    if (d.adapter_powered) {
      dot.className = 'dot on';
      txt.textContent = 'Adapter On';
    } else {
      dot.className = 'dot off';
      txt.textContent = 'Adapter Off';
    }
    if (d.connected_address && !state.connected) {
      state.connected    = true;
      state.connectedAddr = d.connected_address;
      state.connectedName = d.connected_name || d.connected_address;
      renderStatus();
    }
  } catch (e) {
    console.error('fetchStatus failed', e);
  }
}

async function fetchDevices() {
  try {
    const r = await fetch('/api/devices');
    const devices = await r.json();
    devices.forEach(d => addDevice(d.address, d.name));
  } catch (e) {
    console.error('fetchDevices failed', e);
  }
}

/* ── URL input detection ── */
const YOUTUBE_RE = /(?:youtube\.com\/(?:watch\?.*v=|shorts\/|embed\/)|youtu\.be\/)([A-Za-z0-9_-]{11})/;

function handleUrlInput(val) {
  const badge = document.getElementById('yt-badge');
  badge.hidden = !YOUTUBE_RE.test(val);
}

/* ── Connect / Disconnect ── */
async function handleConnect() {
  const input = document.getElementById('device-input').value.trim();
  if (!input) { toast('Enter a MAC address or device name', 'error'); return; }

  if (state.connected) {
    try {
      await fetch('/api/disconnect', { method: 'POST' });
      // State update comes via WS event
    } catch (e) {
      toast('Disconnect failed', 'error');
    }
    return;
  }

  const btn   = document.getElementById('connect-btn');
  const label = document.getElementById('connect-btn-label');
  btn.disabled     = true;
  label.textContent = 'Connecting…';

  const isMac = /^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$/.test(input);
  const body  = isMac ? { address: input } : { name: input };

  try {
    const r = await fetch('/api/connect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      const err = await r.json();
      toast(err.detail || 'Connection failed', 'error');
    }
    // On success, state is updated by the WS 'connected' event
  } catch (e) {
    toast('Network error', 'error');
  } finally {
    btn.disabled = false;
    label.textContent = state.connected ? 'Disconnect' : 'Connect';
  }
}

/* ── Scanner ── */
async function toggleScan() {
  if (state.scanning) {
    await fetch('/api/scan/stop', { method: 'POST' });
    state.scanning = false;
  } else {
    state.scanning = true;
    // Remove empty hint on first scan
    const hint = document.getElementById('empty-hint');
    if (hint) hint.remove();
    await fetch('/api/scan/start', { method: 'POST' });
  }
  renderScan();
}

/* ── Audio ── */
async function handlePlay() {
  const url = document.getElementById('stream-url').value.trim();
  if (!url) { toast('Enter a stream URL or YouTube link', 'error'); return; }

  const isYT = YOUTUBE_RE.test(url);
  const playBtn  = document.getElementById('play-btn');
  const playLabel = document.getElementById('play-btn-label');
  const hint     = document.getElementById('resolve-hint');

  playBtn.disabled = true;
  if (isYT) {
    playLabel.textContent = 'Resolving…';
    hint.hidden = false;
  } else {
    playLabel.textContent = 'Starting…';
  }

  try {
    const r = await fetch('/api/audio/play', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
    });
    hint.hidden = true;
    if (!r.ok) {
      const e = await r.json();
      toast(e.detail || 'Playback failed', 'error');
      playBtn.disabled = false;
      playLabel.textContent = 'Play';
      return;
    }
    const data = await r.json();
    state.playing = true;
    state.currentTitle = data.title || null;
    renderAudio();
    toast(data.title ? `▶ ${data.title}` : 'Streaming started', 'success');
  } catch (e) {
    hint.hidden = true;
    toast('Playback error', 'error');
    playBtn.disabled = false;
    playLabel.textContent = 'Play';
  }
}

async function handleStop() {
  try {
    await fetch('/api/audio/stop', { method: 'POST' });
    state.playing = false;
    state.currentTitle = null;
    document.getElementById('resolve-hint').hidden = true;
    renderAudio();
    toast('Playback stopped', 'info');
  } catch (e) {
    toast('Stop failed', 'error');
  }
}

async function handleVolume(val) {
  document.getElementById('volume-label').textContent = `${val}%`;
  try {
    await fetch('/api/audio/volume', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ level: parseInt(val, 10) }),
    });
  } catch (e) {
    console.error('volume error', e);
  }
}

/* ── Render ── */
function renderStatus() {
  const connDiv = document.getElementById('connected-device');
  const btn     = document.getElementById('connect-btn');
  const label   = document.getElementById('connect-btn-label');

  if (state.connected) {
    document.getElementById('conn-name').textContent = state.connectedName || '—';
    document.getElementById('conn-addr').textContent = state.connectedAddr || '—';
    connDiv.hidden = false;
    btn.classList.add('active');
    label.textContent = 'Disconnect';
  } else {
    connDiv.hidden = true;
    btn.classList.remove('active');
    label.textContent = 'Connect';
  }
}

function renderScan() {
  const btn  = document.getElementById('scan-btn');
  const lbl  = document.getElementById('scan-label');
  const logo = document.getElementById('bt-logo');

  if (state.scanning) {
    btn.classList.add('active');
    lbl.textContent = 'Stop';
    logo.classList.add('scanning');
  } else {
    btn.classList.remove('active');
    lbl.textContent = 'Scan';
    logo.classList.remove('scanning');
  }
}

function renderAudio() {
  const chip     = document.getElementById('playback-chip');
  const playBtn  = document.getElementById('play-btn');
  const playLabel = document.getElementById('play-btn-label');
  const stopBtn  = document.getElementById('stop-btn');
  const nowPlay  = document.getElementById('now-playing');
  const npTitle  = document.getElementById('now-playing-title');

  if (state.playing) {
    chip.textContent = 'Playing';
    chip.classList.add('playing');
    playBtn.disabled = true;
    playLabel.textContent = 'Play';
    stopBtn.disabled = false;
    if (state.currentTitle) {
      npTitle.textContent = state.currentTitle;
      nowPlay.hidden = false;
    } else {
      nowPlay.hidden = true;
    }
  } else {
    chip.textContent = 'Idle';
    chip.classList.remove('playing');
    playBtn.disabled = false;
    playLabel.textContent = 'Play';
    stopBtn.disabled = true;
    nowPlay.hidden = true;
    npTitle.textContent = '—';
  }
}

function addDevice(address, name) {
  if (state.devices[address]) return;   // already listed
  state.devices[address] = { address, name };

  const list = document.getElementById('device-list');
  const hint = document.getElementById('empty-hint');
  if (hint) hint.remove();

  const li = document.createElement('li');
  li.className = 'device-item';
  li.setAttribute('role', 'option');
  li.setAttribute('aria-label', `${name} ${address}`);
  li.innerHTML = `
    <div>
      <p class="device-item-name">${escHtml(name || 'Unknown')}</p>
      <p class="device-item-addr">${escHtml(address)}</p>
    </div>
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor"
         stroke-width="2" stroke-linecap="round" stroke-linejoin="round"
         style="color:var(--muted)"><path d="M9 18l6-6-6-6"/></svg>
  `;
  li.onclick = () => {
    document.getElementById('device-input').value = address;
    toast(`Selected ${name || address}`, 'info');
  };
  list.appendChild(li);
}

/* ── Utilities ── */
function escHtml(str) {
  return String(str).replace(/[&<>"']/g, c =>
    ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c])
  );
}

function toast(msg, type = 'info') {
  const icons = { success: '✓', error: '✕', info: 'ℹ' };
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.innerHTML = `<span>${icons[type] || '·'}</span> ${escHtml(msg)}`;
  document.getElementById('toasts').appendChild(el);
  setTimeout(() => {
    el.style.animation = 'toast-out 0.3s ease forwards';
    setTimeout(() => el.remove(), 300);
  }, 3500);
}

/* ── Init ── */
document.addEventListener('DOMContentLoaded', boot);
