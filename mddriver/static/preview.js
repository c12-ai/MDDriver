'use strict';
const BASE = '/preview', KINDS = ['rgb', 'depth', 'ir'], KIND_LABELS = { rgb: 'RGB', depth: 'Depth', ir: 'IR' };
const byId = (id) => document.getElementById(id), enc = encodeURIComponent;
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(document.createElement(tag), props);
  for (const k of kids) if (k != null) node.append(k);
  return node;
};

const zoomDialog = byId('zoom-dialog'), camEnabled = {}, statusMap = {};
let cameras = [], previewEnabled = null, maxState = null, pollTimer = null;

const globalDefaults = () => ({ rgb: byId('g-rgb').checked, depth: byId('g-depth').checked, ir: byId('g-ir').checked });
const streamSrc = (cam, kind) => `${BASE}/stream/${enc(cam.serial)}/${kind}?t=${Date.now()}`;
const clearImg = (img) => { if (img) { clearTimeout(img.reconnect); img.removeAttribute('src'); } };

async function loadNavigation() {
  const res = await fetch('/api/config');
  if (!res.ok || !(await res.json()).program_api) return;
  document.querySelector('.identity').href = byId('workbench').href = '/tasks';
  byId('workbench').textContent = '协同工作台';
  for (const link of document.querySelectorAll('[data-managed]')) link.hidden = false;
}

function restoreMax() {
  if (!maxState) return;
  const { box, button, placeholder } = maxState;
  maxState = null;
  button.textContent = '⤢ 最大化';
  if (placeholder.isConnected) {
    if (placeholder.parentNode.moveBefore && box.parentNode === zoomDialog) placeholder.parentNode.moveBefore(box, placeholder);
    else placeholder.before(box);
    placeholder.remove();
  }
  if (zoomDialog.open) zoomDialog.close();
}

function toggleMax(box, button) {
  if (maxState?.box === box) return restoreMax();
  restoreMax();
  const placeholder = document.createComment('stream-slot');
  box.before(placeholder);
  if (zoomDialog.moveBefore) zoomDialog.moveBefore(box, null);
  else zoomDialog.append(box);
  button.textContent = '✕ 还原';
  maxState = { box, button, placeholder };
  zoomDialog.showModal();
}
zoomDialog.addEventListener('close', restoreMax);

const nearestFps = (rates, w) => (rates.includes(w) ? w : rates.reduce((a, b) => (Math.abs(b - 15) < Math.abs(a - 15) ? b : a), rates[0]));

function buildStreamBox(cam, kind) {
  const stream = cam.streams[kind], modes = stream.supported_modes || [];
  const resSel = el('select', { className: 'mini res-sel', title: '分辨率' }, ...modes.map((m) => new Option(`${m.width}×${m.height}`, `${m.width}x${m.height}`)));
  const fpsSel = el('select', { className: 'mini fps-sel', title: '帧率' });
  const fpsLabel = el('span', { className: 'stream-fps', textContent: '连接中…' });
  fpsLabel.dataset.key = `${cam.serial}/${kind}`;
  const maxBtn = el('button', { className: 'mini-btn max-btn', type: 'button', textContent: '⤢ 最大化' });

  const fillFps = (pref) => {
    const mode = modes.find((m) => `${m.width}x${m.height}` === resSel.value) || modes[0];
    fpsSel.replaceChildren(...(mode ? mode.fps.map((r) => new Option(`${r} fps`, String(r))) : []));
    if (mode) fpsSel.value = String(nearestFps(mode.fps, pref));
  };
  resSel.value = `${stream.width}x${stream.height}`;
  fillFps(stream.target_fps);

  const img = el('img', { alt: `${cam.name} ${kind}`, title: '双击最大化 / 还原', src: streamSrc(cam, kind) });
  function reconnect() {
    if (!img.isConnected || !previewEnabled || !img.hasAttribute('src')) return;
    if (document.hidden) document.addEventListener('visibilitychange', reconnect, { once: true });
    else img.src = streamSrc(cam, kind);
  }
  img.addEventListener('error', () => {
    clearTimeout(img.reconnect);
    if (!img.hasAttribute('src')) return;
    img.reconnect = setTimeout(reconnect, 2000);
  });

  const box = el('div', { className: 'stream-box' },
    el('div', { className: 'stream-meta' },
      el('div', { className: 'meta-left' }, el('span', { className: 'kind-tag', textContent: KIND_LABELS[kind] }), resSel, fpsSel),
      el('div', { className: 'meta-right' }, fpsLabel, maxBtn)),
    img,
    el('div', { className: 'api-line' }, '模型 API：',
      el('a', { href: `/api/v1/cameras/${enc(cam.name)}/photo?kind=${kind}`, target: '_blank', rel: 'noopener', textContent: `/api/v1/cameras/${cam.name}/photo` }), ' · ',
      el('a', { href: `/api/v1/cameras/${enc(cam.name)}/stream?kind=${kind}`, target: '_blank', rel: 'noopener', textContent: '/stream' })));
  box.dataset.kind = kind;
  img.addEventListener('dblclick', () => toggleMax(box, maxBtn));
  maxBtn.addEventListener('click', () => toggleMax(box, maxBtn));

  const applyMode = async () => {
    const [width, height] = resSel.value.split('x').map(Number), fps = Number(fpsSel.value);
    clearImg(img);
    fpsLabel.textContent = '切换中…';
    try {
      const res = await fetch(`${BASE}/api/cameras/${enc(cam.serial)}/streams/${kind}/mode`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind, width, height, fps }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || res.statusText);
      Object.assign(stream, data.stream);
    } catch (err) {
      alert(`切换分辨率失败：${err.message}`);
      resSel.value = `${stream.width}x${stream.height}`;
      fillFps(stream.target_fps);
    }
    fpsLabel.textContent = '连接中…';
    img.src = streamSrc(cam, kind);
  };
  resSel.addEventListener('change', () => { fillFps(Number(fpsSel.value)); applyMode(); });
  fpsSel.addEventListener('change', applyMode);
  return box;
}

function syncStreams(card, cam) {
  const container = card.querySelector('.streams-grid'), enabled = camEnabled[cam.serial];
  const active = KINDS.filter((k) => cam.streams[k] && enabled[k]);
  for (const box of [...container.querySelectorAll('.stream-box')]) {
    if (active.includes(box.dataset.kind)) continue;
    if (maxState?.box === box) restoreMax();
    clearImg(box.querySelector('img'));
    box.remove();
  }
  container.querySelector('.empty')?.remove();
  if (!active.length) return container.append(el('div', { className: 'empty', textContent: '已暂停该相机的全部画面，点击上方 RGB / Depth / IR 开启。' }));
  for (const kind of active) if (!container.querySelector(`.stream-box[data-kind="${kind}"]`)) container.append(buildStreamBox(cam, kind));
}

function renderGrid() {
  restoreMax();
  const grid = byId('grid'), on = Boolean(previewEnabled);
  grid.querySelectorAll('img').forEach(clearImg);
  grid.replaceChildren();
  byId('banner').hidden = on;
  byId('stream-filters').hidden = !on;
  byId('rescan-btn').hidden = !on;
  if (!on) return;
  if (!cameras.length) return grid.append(el('div', { className: 'empty', textContent: '没有已配置的相机，请检查 USB 连接后点击右上角「重新扫描」。' }));

  const defaults = globalDefaults();
  for (const cam of cameras) {
    camEnabled[cam.serial] ||= { ...defaults };
    const enabled = camEnabled[cam.serial];
    const badge = el('span', {
      className: 'badge',
      textContent: !cam.online ? `离线（最近 USB：${cam.usb_path || '-'}）` : `${cam.speed_mbps >= 5000 ? 'USB 3.x' : 'USB 2.0 建议换口'} · ${cam.speed_mbps}M（${cam.usb_path}）`,
    });
    badge.dataset.state = !cam.online ? 'error' : cam.speed_mbps >= 5000 ? 'online' : 'warning';
    const renameBtn = el('button', { className: 'mini-btn rename-btn', type: 'button', title: '重命名相机', textContent: '✎' });
    renameBtn.addEventListener('click', async () => {
      const name = prompt('输入新的相机名称（字母、数字、_.-，最长 32 位）', cam.name);
      if (!name || name === cam.name) return;
      const res = await fetch(`${BASE}/api/cameras/${enc(cam.serial)}/alias`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }),
      });
      const data = await res.json();
      if (!res.ok) return alert(`重命名失败：${data.error}`);
      loadCameras(false);
    });
    const card = el('section', { className: `card camera-card${cam.online ? '' : ' offline'}` },
      el('div', { className: 'card-head' },
        el('div', {}, el('div', { className: 'cam-name' }, el('span', { textContent: cam.name }), renameBtn), el('div', { className: 'cam-sub', textContent: `SN: ${cam.serial} · ${cam.product || ''}` })),
        badge));
    if (!cam.online) {
      card.append(el('div', { className: 'empty', textContent: '该相机当前未连接（按 SN 记录，重新接入后自动恢复对应名称）。' }));
      grid.append(card);
      continue;
    }
    const bar = el('div', { className: 'stream-bar' });
    for (const kind of KINDS) {
      const ok = Boolean(cam.streams[kind]);
      const chip = el('button', { type: 'button', className: `chip${ok && enabled[kind] ? ' active' : ''}`, disabled: !ok, textContent: ok ? KIND_LABELS[kind] : `${KIND_LABELS[kind]}（无）` });
      chip.addEventListener('click', () => { enabled[kind] = !enabled[kind]; chip.classList.toggle('active', enabled[kind]); syncStreams(card, cam); });
      bar.append(chip);
    }
    card.append(bar, el('div', { className: 'streams-grid' }));
    grid.append(card);
    syncStreams(card, cam);
  }
}

function updateStatusText() {
  let running = 0, online = 0;
  for (const cam of cameras) {
    if (cam.online) online += 1;
    for (const kind of KINDS) {
      const s = statusMap[`${cam.serial}/${kind}`];
      if (!s) continue;
      if (s.running) running += 1;
      const label = document.querySelector(`.stream-fps[data-key="${CSS.escape(`${cam.serial}/${kind}`)}"]`);
      if (label && label.textContent !== '切换中…') label.textContent = s.error ? `错误：${s.error}` : s.running ? `${s.width}×${s.height} · ${s.fps.toFixed(1)} fps` : '空闲';
    }
  }
  byId('summary').textContent = previewEnabled ? `已配置 ${cameras.length} 台 · 在线 ${online} 台 · 活跃视频流 ${running} 路` : '人工视频预览当前关闭';
}

const ingest = (list) => { for (const c of list) for (const k of KINDS) if (c.streams[k]) statusMap[`${c.serial}/${k}`] = c.streams[k]; };

async function loadCameras(rescan) {
  const data = await (await fetch(`${BASE}/api/cameras${rescan ? '?rescan=1' : ''}`)).json();
  cameras = data.cameras || [];
  ingest(cameras);
  renderGrid();
  updateStatusText();
}

async function poll() {
  clearTimeout(pollTimer);
  if (document.hidden) return;
  try {
    const state = await (await fetch('/api/preview/state')).json();
    if (state.enabled !== previewEnabled) {
      previewEnabled = Boolean(state.enabled);
      if (previewEnabled) await loadCameras(false);
      else renderGrid();
    } else if (previewEnabled) {
      ingest((await (await fetch(`${BASE}/api/cameras`)).json()).cameras || []);
    }
    updateStatusText();
  } catch { /* retry next tick */ }
  if (!document.hidden) pollTimer = setTimeout(poll, 2000);
}

for (const kind of KINDS) {
  byId(`g-${kind}`).addEventListener('change', (e) => {
    for (const cam of cameras) { camEnabled[cam.serial] ||= globalDefaults(); camEnabled[cam.serial][kind] = e.target.checked; }
    renderGrid();
    updateStatusText();
  });
}
byId('rescan-btn').addEventListener('click', () => { if (previewEnabled) loadCameras(true); });
byId('enable-preview-btn').addEventListener('click', async () => {
  const btn = byId('enable-preview-btn');
  btn.disabled = true;
  try {
    await fetch('/api/preview/state', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: true }) });
    await poll();
  } finally { btn.disabled = false; }
});
document.addEventListener('visibilitychange', () => { if (document.hidden) clearTimeout(pollTimer); else poll(); });
window.addEventListener('beforeunload', () => document.querySelectorAll('img').forEach(clearImg));
loadNavigation().catch(() => { /* Keep the default home link if the service is unavailable. */ });
poll();
