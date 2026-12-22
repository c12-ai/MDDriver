const BASE = '/preview';
const KINDS = ['rgb', 'depth', 'ir'];
const KIND_LABELS = { rgb: 'RGB', depth: 'Depth', ir: 'IR' };
const byId = (id) => document.getElementById(id);
const esc = (text) => String(text).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const enc = encodeURIComponent;
const backdrop = byId('backdrop');
const camEnabled = {};
const statusMap = {};
let cameras = [];
let previewEnabled = false;
let maxState = null;

function globalDefaults() {
  return { rgb: byId('g-rgb').checked, depth: byId('g-depth').checked, ir: byId('g-ir').checked };
}
function clearImg(img) {
  if (!img) return;
  clearTimeout(img.reconnect);
  img.removeAttribute('src');
}
function streamSrc(cam, kind) { return `${BASE}/stream/${enc(cam.serial)}/${kind}?t=${Date.now()}`; }

function restoreMax() {
  if (!maxState) return;
  maxState.box.classList.remove('maximized');
  maxState.button.textContent = '⤢ 最大化';
  backdrop.classList.remove('show');
  document.body.classList.remove('noscroll');
  maxState = null;
}
function toggleMax(box, button) {
  if (maxState && maxState.box === box) { restoreMax(); return; }
  restoreMax();
  box.classList.add('maximized');
  button.textContent = '✕ 还原';
  backdrop.classList.add('show');
  document.body.classList.add('noscroll');
  maxState = { box, button };
}
backdrop.addEventListener('click', restoreMax);
document.addEventListener('keydown', (event) => { if (event.key === 'Escape') restoreMax(); });

function nearestFps(rates, wanted) {
  if (rates.includes(wanted)) return wanted;
  return rates.reduce((a, b) => (Math.abs(b - 15) < Math.abs(a - 15) ? b : a), rates[0]);
}

function buildStreamBox(cam, kind) {
  const stream = cam.streams[kind];
  const box = document.createElement('div');
  box.className = 'stream-box';
  box.dataset.kind = kind;
  box.innerHTML = `
    <div class="stream-meta">
      <div class="meta-left">
        <span class="kind-tag">${KIND_LABELS[kind]}</span>
        <select class="mini res-sel" title="分辨率"></select>
        <select class="mini fps-sel" title="帧率"></select>
      </div>
      <div class="meta-right">
        <span class="stream-fps" data-key="${esc(cam.serial)}/${kind}">连接中…</span>
        <button class="mini-btn max-btn" type="button">⤢ 最大化</button>
      </div>
    </div>`;
  const resSel = box.querySelector('.res-sel');
  const fpsSel = box.querySelector('.fps-sel');
  const fpsLabel = box.querySelector('.stream-fps');
  const maxBtn = box.querySelector('.max-btn');
  const modes = stream.supported_modes || [];
  for (const mode of modes) resSel.append(new Option(`${mode.width}×${mode.height}`, `${mode.width}x${mode.height}`));
  function fillFps(preferred) {
    const mode = modes.find((m) => `${m.width}x${m.height}` === resSel.value) || modes[0];
    fpsSel.replaceChildren();
    if (!mode) return;
    for (const rate of mode.fps) fpsSel.append(new Option(`${rate} fps`, String(rate)));
    fpsSel.value = String(nearestFps(mode.fps, preferred));
  }
  resSel.value = `${stream.width}x${stream.height}`;
  fillFps(stream.target_fps);

  const img = document.createElement('img');
  img.addEventListener('error', () => {
    clearTimeout(img.reconnect);
    if (!img.hasAttribute('src')) return;
    img.reconnect = setTimeout(() => {
      if (img.isConnected && previewEnabled && img.hasAttribute('src')) img.src = streamSrc(cam, kind);
    }, 2000);
  });
  img.alt = `${cam.name} ${kind}`;
  img.title = '双击最大化 / 还原';
  img.src = streamSrc(cam, kind);
  img.addEventListener('dblclick', () => toggleMax(box, maxBtn));
  box.append(img);

  const api = document.createElement('div');
  api.className = 'api-line';
  api.innerHTML = `模型 API：<a href="/api/v1/cameras/${enc(cam.name)}/photo?kind=${kind}" target="_blank">/api/v1/cameras/${esc(cam.name)}/photo</a> · ` +
    `<a href="/api/v1/cameras/${enc(cam.name)}/stream?kind=${kind}" target="_blank">/stream</a>`;
  box.append(api);

  async function applyMode() {
    const [width, height] = resSel.value.split('x').map(Number);
    const fps = Number(fpsSel.value);
    clearImg(img);
    fpsLabel.textContent = '切换中…';
    try {
      const response = await fetch(`${BASE}/api/cameras/${enc(cam.serial)}/streams/${kind}/mode`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind, width, height, fps }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || response.statusText);
      Object.assign(stream, data.stream);
    } catch (error) {
      alert(`切换分辨率失败：${error.message}`);
      resSel.value = `${stream.width}x${stream.height}`;
      fillFps(stream.target_fps);
    }
    fpsLabel.textContent = '连接中…';
    img.src = streamSrc(cam, kind);
  }
  resSel.addEventListener('change', () => { fillFps(Number(fpsSel.value)); applyMode(); });
  fpsSel.addEventListener('change', applyMode);
  maxBtn.addEventListener('click', () => toggleMax(box, maxBtn));
  return box;
}

function syncStreams(card, cam) {
  const container = card.querySelector('.streams-grid');
  const enabled = camEnabled[cam.serial];
  const active = KINDS.filter((kind) => cam.streams[kind] && enabled[kind]);
  for (const box of [...container.querySelectorAll('.stream-box')]) {
    if (active.includes(box.dataset.kind)) continue;
    if (maxState && maxState.box === box) restoreMax();
    clearImg(box.querySelector('img'));
    box.remove();
  }
  container.querySelector('.empty')?.remove();
  if (!active.length) {
    const note = document.createElement('div');
    note.className = 'empty';
    note.textContent = '已暂停该相机的全部画面，点击上方 RGB / Depth / IR 开启。';
    container.append(note);
    return;
  }
  for (const kind of active) {
    if (!container.querySelector(`.stream-box[data-kind="${kind}"]`)) container.append(buildStreamBox(cam, kind));
  }
}

function clearAllStreams() {
  restoreMax();
  byId('grid').querySelectorAll('img').forEach(clearImg);
}

function renderGrid() {
  clearAllStreams();
  const grid = byId('grid');
  grid.replaceChildren();
  byId('banner').hidden = previewEnabled;
  if (!previewEnabled) return;
  if (!cameras.length) {
    grid.innerHTML = '<div class="empty">没有已配置的相机，请检查 USB 连接后点击「重新扫描」。</div>';
    return;
  }
  const defaults = globalDefaults();
  for (const cam of cameras) {
    camEnabled[cam.serial] ||= { ...defaults };
    const enabled = camEnabled[cam.serial];
    const card = document.createElement('section');
    card.className = `card${cam.online ? '' : ' offline'}`;
    let badge;
    if (!cam.online) badge = `<span class="badge badge-off">离线（最近 USB：${esc(cam.usb_path || '-')}）</span>`;
    else if (cam.speed_mbps >= 5000) badge = `<span class="badge badge-usb3">USB 3.x · ${cam.speed_mbps}M（${esc(cam.usb_path)}）</span>`;
    else badge = `<span class="badge badge-usb2">USB 2.0 · ${cam.speed_mbps}M（${esc(cam.usb_path)}）· 建议换线/口</span>`;
    const head = document.createElement('div');
    head.className = 'card-head';
    head.innerHTML = `
      <div>
        <div class="cam-name"><span>${esc(cam.name)}</span><button class="mini-btn rename-btn" type="button" title="重命名">✎</button></div>
        <div class="cam-sub">SN: ${esc(cam.serial)} · ${esc(cam.product || '')}</div>
      </div>${badge}`;
    head.querySelector('.rename-btn').addEventListener('click', async () => {
      const name = prompt('输入新的相机名称（字母、数字、_.-，最长 32 位）', cam.name);
      if (!name || name === cam.name) return;
      const response = await fetch(`${BASE}/api/cameras/${enc(cam.serial)}/alias`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }),
      });
      const data = await response.json();
      if (!response.ok) { alert(`重命名失败：${data.error}`); return; }
      loadCameras(false);
    });
    card.append(head);
    if (!cam.online) {
      const note = document.createElement('div');
      note.className = 'empty';
      note.textContent = '该相机当前未连接（按 SN 记录，重新接入后会自动恢复对应名称）。';
      card.append(note);
      grid.append(card);
      continue;
    }
    const bar = document.createElement('div');
    bar.className = 'stream-bar';
    for (const kind of KINDS) {
      const available = Boolean(cam.streams[kind]);
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = `chip${available && enabled[kind] ? ' active' : ''}`;
      chip.disabled = !available;
      chip.textContent = available ? KIND_LABELS[kind] : `${KIND_LABELS[kind]}（无）`;
      chip.addEventListener('click', () => {
        enabled[kind] = !enabled[kind];
        chip.classList.toggle('active', enabled[kind]);
        syncStreams(card, cam);
      });
      bar.append(chip);
    }
    card.append(bar);
    const streams = document.createElement('div');
    streams.className = 'streams-grid';
    card.append(streams);
    grid.append(card);
    syncStreams(card, cam);
  }
}

function updateStatusText() {
  let running = 0;
  let online = 0;
  for (const cam of cameras) {
    if (cam.online) online += 1;
    for (const kind of KINDS) {
      const stream = statusMap[`${cam.serial}/${kind}`];
      if (!stream) continue;
      if (stream.running) running += 1;
      const label = document.querySelector(`.stream-fps[data-key="${cam.serial}/${kind}"]`);
      if (label && label.textContent !== '切换中…') {
        label.textContent = stream.error ? `错误：${stream.error}`
          : stream.running ? `${stream.width}×${stream.height} · ${stream.fps.toFixed(1)} fps` : '空闲';
      }
    }
  }
  byId('summary').textContent = previewEnabled
    ? `已配置 ${cameras.length} 台 · 在线 ${online} 台 · 活跃流 ${running} 路`
    : '预览已关闭';
}

function ingest(list) {
  for (const cam of list) for (const kind of KINDS) if (cam.streams[kind]) statusMap[`${cam.serial}/${kind}`] = cam.streams[kind];
}

async function loadCameras(rescan) {
  const response = await fetch(`${BASE}/api/cameras${rescan ? '?rescan=1' : ''}`);
  const data = await response.json();
  cameras = data.cameras || [];
  ingest(cameras);
  renderGrid();
  updateStatusText();
}

async function poll() {
  try {
    const state = await (await fetch('/api/preview/state')).json();
    if (state.enabled !== previewEnabled) {
      previewEnabled = state.enabled;
      if (previewEnabled) await loadCameras(false); else renderGrid();
    } else if (previewEnabled) {
      const data = await (await fetch(`${BASE}/api/cameras`)).json();
      ingest(data.cameras || []);
    }
    updateStatusText();
  } catch {
    // The next poll retries.
  }
}

for (const kind of KINDS) {
  byId(`g-${kind}`).addEventListener('change', (event) => {
    for (const cam of cameras) {
      camEnabled[cam.serial] ||= globalDefaults();
      camEnabled[cam.serial][kind] = event.target.checked;
    }
    renderGrid();
    updateStatusText();
  });
}
byId('rescan-btn').addEventListener('click', () => { if (previewEnabled) loadCameras(true); });
window.addEventListener('beforeunload', () => document.querySelectorAll('img').forEach(clearImg));

poll();
setInterval(poll, 2000);
