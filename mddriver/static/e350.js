// E350 Modbus TCP workbench & manual commissioning module.
// Only the owner of an accepted action renews its lease; neither polling nor reconnect replays it.
const root = document.getElementById('e350');
const $ = (id) => document.getElementById('e350-' + id);
const set = (id, val) => { const el = $(id), t = String(val ?? '—'); if (el && el.textContent !== t) el.textContent = t; };
const nm = (v) => (v / 1000).toFixed(3);
const hex = (v) => (v == null ? null : '0x' + v.toString(16).toUpperCase().padStart(4, '0'));

let info, state, owner, loaded, confirmation, timer, lastMetrics = 0;
let busy = false, generation = 0, fresh = false, draftOpen = false, recovery = null, mode, slot = 0;
let catalog, group, snapshot, reading = false, readId = 0, edits = false;
const ioCache = { di: undefined, do: undefined };

const motion = ['tighten', 'loosen', 'free', 'pickup', 'switch', 'switch_io'];
const writes = [...motion, 'configure', 'reset', 'factory'];
const timing = ['connect_ms', 'response_ms', 'idle_ms', 'poll_ms'];
const isManualPage = document.body.classList.contains('e350-manual-page');
const task = () => (mode === 0 ? Number($('task').value) : slot);
const buttons = (a) => $(a === 'reset' ? 'resetFault' : a);

for (let i = 0; i < 16; i++) $('task').add(new Option(String(i), String(i)));

const targets = () => ({ torque: Math.round(Number($('target').value) * 1000), angle: Math.round(Number($('target-angle').value) * 10), speed: Number($('speed').value) });
const describe = (b) => `${nm(b.torque)} N·m · ${b.angle / 10}° · ${b.speed} rpm`;
const entrySettings = () => ({ speed: Number($('entry-speed').value), angle: Math.round(Number($('entry-angle').value) * 10), limit: Math.round(Number($('entry-limit').value) * 1000) });
const pickupSettings = () => ({ speed: Number($('pickup-speed').value), limit: Math.round(Number($('pickup-limit').value) * 1000), duration_ms: Number($('pickup-ms').value) });

function validEntry(body, entry) {
  if (entry.speed <= body.speed && entry.limit <= body.torque && entry.angle < body.angle) return true;
  report('入牙速度和扭矩上限不得超过旋入速度和目标扭矩，入牙角度应小于目标角度。');
  return false;
}
function validatePickup() {
  const input = $('pickup-speed');
  input.setCustomValidity(input.value !== '' && Number(input.value) === 0 ? '认帽转速不能为零' : '');
  return $('pickup-settings').reportValidity();
}
const pickupSummary = (p) => `取钉认帽 · ${p.speed < 0 ? '反转 ' : '正转 '}${Math.abs(p.speed)} rpm · 限制 ${nm(p.limit)} N·m · 最长 ${p.duration_ms} ms。将修改当前自由运行参数。`;
const speedSummary = (speed, entry) => [['第一步', state.first_speed], ['第二步', state.speed], ['第三步', state.third_speed]]
  .map(([label, old], i) => { const v = i === 0 && entry ? entry.speed : i === 1 ? speed : Math.min(speed, old); return `${label} ${v === old ? old : `${old} → ${v}`} rpm`; }).join('，');

function updateRecipeSummary() {
  const box = $('recipe-summary');
  if (!info?.live || mode !== 1) { box.hidden = true; return; }
  const auto = info.handshake;
  const draft = targets();
  const src = auto.enabled && auto.torque ? auto : (draft.torque > 0 && draft.angle > 0 && draft.speed > 0 ? draft : info.defaults);
  const pickupOn = auto.enabled && auto.torque ? Boolean(auto.pickup) : Boolean($('auto-pickup').checked);
  const timeoutVal = auto.enabled ? auto.timeout_ms : Number($('auto-timeout').value) || auto.timeout_ms;
  const items = [`目标 ${nm(src.torque)} N·m`, `角度 ${(src.angle / 10).toFixed(1)}°`, `转速 ${src.speed} rpm`, `认帽 ${pickupOn ? '启用' : '关闭'}`, `超时 ${timeoutVal} ms`];
  const key = items.join('|');
  if (box.dataset.key !== key) {
    box.dataset.key = key;
    box.replaceChildren(...items.map((t) => Object.assign(document.createElement('span'), { className: 'e350-recipe-pill', textContent: t })));
  }
  box.hidden = Boolean(auto.manual_debug);
}

function showMode(value, aux) {
  const previous = task(), old = mode;
  mode = value;
  if (aux != null) slot = (aux >> 4) & 15;
  root.dataset.ctrlMode = mode === 0 ? 'io' : mode === 1 ? 'comm' : 'unknown';
  const debug = Boolean(info?.handshake?.manual_debug);
  set('mode', mode === 0 ? (debug ? '手动调试 · I/O 控制' : 'I/O 控制 · 外部 DI 触发')
    : mode === 1 ? (debug ? '手动调试 · 通信控制 (RS485/232)' : '通信控制 · 自动握手') : '控制方式待核对');
  $('mode').dataset.state = debug ? 'debug' : mode === 0 ? 'io' : mode === 1 ? 'ready' : '';
  if (old !== mode || previous !== task()) invalidate('控制方式或参数已变化，请重新读取。');
  syncVisibility();
}

function compareTargets() {
  const values = targets(), valid = state?.ready && state.current && state.task === task() && mode === 1;
  const different = valid && ['torque', 'angle', 'speed'].some((k) => state[k] !== values[k]);
  $('compare').dataset.changed = String(Boolean(different));
  set('compare', different ? `驱动器 ${describe(state)} → 待下发 ${describe(values)}` : valid ? '基本目标与驱动器读回一致' : '点击「读取驱动器」核对当前工艺。');
  $('entry-fields').hidden = !$('entry-on').checked;
  set('entry-note', $('entry-on').checked ? '写入第一步并保留在当前槽位。此段角度扭力免检，须核对扭矩上限。' : '沿用驱动器第一步，角度为 0° 时跳过入牙。');
  set('pickup-note', '手动到时即停，机器人撤销请求即停。转动完成后请另行确认咬合和吸钉。');
  if (info?.live) updateRecipeSummary();
}

function syncVisibility() {
  const configured = Boolean(info?.configured), enabled = Boolean(info?.enabled), live = Boolean(info?.live);
  const auto = info?.handshake, debug = Boolean(auto?.manual_debug), autoArmed = Boolean(auto?.enabled);
  const isIO = mode === 0, isComm = mode === 1;
  root.dataset.uiMode = !configured ? 'unconfigured' : !enabled ? 'offline' : !live ? 'readonly' : debug ? 'debug' : 'auto';
  $('telemetry').hidden = !configured;
  $('io').hidden = !enabled;
  $('task-picker').hidden = !enabled || !isIO;
  $('open').hidden = !enabled || (live && !debug && !isIO);
  $('live-workspace').hidden = !live;
  if (!live) { if (!enabled) $('panel').hidden = true; return; }

  $('switch').hidden = !isIO;
  $('switch_io').hidden = !isComm || !debug;
  $('inspect').hidden = !debug && !isIO;

  const hasAlert = Boolean(!$('error').hidden || state?.busy || state?.uncertain || ['running', 'fault', 'ack_timeout'].includes(auto?.phase));
  $('status-strip').hidden = !debug && !isIO && !hasAlert;

  $('auto').hidden = !(isComm || autoArmed || (debug && !isManualPage) || ['fault', 'ack_timeout'].includes(auto?.phase));
  $('auto-config').hidden = !isComm || (autoArmed && !draftOpen);
  $('auto-io-details').hidden = debug;
  if (!debug && ['running', 'sync', 'fault', 'ack_timeout'].includes(auto?.phase)) $('auto-io-details').open = true;
  $('toggle-draft').hidden = debug || !isComm;
  set('toggle-draft', draftOpen ? '收起参数设置' : '调整默认参数');
  updateRecipeSummary();

  const showCycle = isComm && (debug || draftOpen);
  $('cycle').hidden = $('direct').hidden = $('direct-note').hidden = !showCycle;
  $('pickup-actions').hidden = $('tighten-actions').hidden = !debug;
  $('pickup-stop').hidden = !debug || !state?.busy;

  const showJog = isComm && debug, showReset = debug || Boolean(state?.fault);
  $('loosen').hidden = $('free').hidden = $('reverse').hidden = !showJog;
  $('free-label').hidden = $('auto-save').hidden = !showCycle;
  $('resetFault').hidden = !showReset;
  $('maint-bar').hidden = !showJog && !showCycle && !showReset;
  if (!debug && isComm && autoArmed) $('panel').hidden = true;
}

async function api(path, body, timeout = 2000, trace) {
  const signal = AbortSignal.timeout(timeout);
  let res, result;
  try {
    res = await fetch('/e350/api/' + path, {
      method: body ? 'POST' : 'GET', cache: 'no-store', signal,
      headers: { 'X-E350-Action': '1', 'Content-Type': 'application/json', ...(trace ? { 'X-E350-Trace': trace } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    result = await res.json();
  } catch {
    throw Object.assign(Error(signal.aborted ? '网页等待服务响应超时' : '网页无法获取服务响应'), { transport: true, timeout: signal.aborted });
  }
  if (!res.ok) throw Error(result.error || result.message || '请核对电批设置和当前状态');
  return result;
}

const diagnostic = (action, stage, trace) => { if (trace) api('diagnostic', { action, stage }, 2000, trace).catch(() => {}); };
const report = (msg = '') => { $('error').hidden = !msg; set('error', msg); if (info?.live) syncVisibility(); };
const badge = (label, kind = '') => { set('session', label); $('session').dataset.state = kind; };

function showBounds() {
  const visible = info?.can_authorize && $('manual').checked;
  $('bounds').hidden = !visible;
  for (const input of $('bounds').querySelectorAll('input')) input.disabled = !visible;
}
function resetSettings() {
  const { config, limits, defaults: { bounds } } = info;
  for (const key of ['host', 'port', 'unit', ...timing]) $(key).value = config[key];
  $('manual').checked = Boolean(limits);
  $('min').value = limits ? nm(limits.minimum) : bounds.torque_min_nm;
  $('max').value = limits ? nm(limits.maximum) : bounds.torque_max_nm;
  $('max-rpm').value = limits?.rpm ?? bounds.max_rpm;
  $('grant').hidden = !info.can_authorize;
  showBounds();
  set('save-result', '');
}
$('reset').onclick = resetSettings;
$('manual').onchange = showBounds;
$('toggle-draft').onclick = () => { draftOpen = !draftOpen; syncVisibility(); };

function controls() {
  const live = info?.live && fresh, auto = info?.handshake;
  const occupied = Boolean(busy || state?.busy || state?.uncertain || reading);
  const blocked = occupied || Boolean(auto?.enabled), draftLocked = occupied || !live || mode !== 1;
  for (const id of ['auto-timeout', 'target', 'speed', 'target-angle', 'auto-pickup', 'pickup-speed', 'pickup-limit', 'pickup-ms', 'entry-on', 'duration']) $(id).disabled = draftLocked;
  $('auto-save').disabled = draftLocked || Boolean(auto?.enabled);

  const debug = Boolean(auto?.manual_debug);
  const transferring = ['running', 'done', 'ack_timeout'].includes(auto?.phase) || (auto?.phase === 'sync' && (auto.busy || auto.pickup_busy));
  $('auto-enable').hidden = Boolean(auto?.enabled || debug || (auto?.phase === 'waiting' && auto.torque && !auto.stopped));
  $('auto-enable').disabled = debug || blocked || !live || mode !== 1 || !info?.robot_connected;
  $('auto-disable').hidden = debug || !info?.live;
  $('auto-disable').disabled = !info?.can_configure || occupied || transferring;
  $('auto-return').hidden = !debug || isManualPage;
  $('auto-return').disabled = !live || occupied;
  if ($('debug-mode')) {
    set('return-workbench', debug ? '退出调试并返回工作台' : '返回工作台');
    $('debug-mode').hidden = !info?.live;
    $('debug-mode').disabled = debug ? $('auto-return').disabled : $('auto-disable').disabled;
    set('debug-mode', debug ? '退出调试并恢复自动握手' : '进入手动调试');
  }

  const idle = live && state && !blocked && info.idle;
  for (const id of ['entry-speed', 'entry-angle', 'entry-limit']) $(id).disabled = draftLocked || !$('entry-on').checked;
  $('use-current').disabled = !idle || mode !== 1;
  $('fields').disabled = !info?.can_configure || blocked;
  $('setup-control').hidden = !info?.can_authorize;
  set('setup-control', info?.live ? '限值设置' : '设置真机控制');
  $('setup-control').disabled = blocked;

  const needPause = !info?.idle;
  $('prepare').hidden = !info?.live || (!needPause && !auto?.enabled) || debug;
  $('prepare').disabled = needPause ? !live || occupied || transferring : $('auto-disable').disabled;
  set('prepare', needPause ? '暂停调度' : '进入手动调试');
  if ($('pause')) { $('pause').hidden = !info?.live || info.idle; $('pause').disabled = !live || occupied || transferring; }

  $('inspect').disabled = !live || !state || blocked;
  $('halt').disabled = $('pickup-stop').disabled = !info?.live;
  $('task').disabled = blocked;
  $('switch').disabled = !idle || mode !== 0;
  $('switch_io').disabled = !idle || mode !== 1;
  for (const id of ['tighten', 'loosen', 'free', 'pickup']) $(id).disabled = !idle || mode !== 1;
  $('read').disabled = !info?.enabled || blocked || !group;
  $('configure').hidden = !info?.live;
  $('configure').disabled = !idle || !edits || !snapshot;
  $('resetFault').disabled = !idle;
  $('factory').hidden = group?.id !== 'system' || !info?.live || !info?.can_authorize;
  $('factory').disabled = !idle || !info?.can_authorize;
  for (const f of $('values').querySelectorAll('[data-key]')) f.disabled = !live || blocked || !snapshot || f.dataset.locked === 'true';
  syncVisibility();
}

const IO_BANKS = [
  ['di', ['拧紧', '拧松', '保留', '自由转', '任务 1', '任务 2', '任务 4', '任务 8']],
  ['do', ['运转', '扭矩到达', '系统故障', '保留', '浮锁', '滑牙', '保留', '保留']],
];
function io(sample) {
  for (const [id, names] of IO_BANKS) {
    const bits = id === 'di' ? sample?.inputs : sample?.outputs;
    if (ioCache[id] === bits && $(id).children.length === names.length) continue;
    ioCache[id] = bits;
    const box = $(id);
    if (box.children.length !== names.length) box.replaceChildren(...names.map(() => document.createElement('span')));
    names.forEach((name, i) => {
      const el = box.children[i], v = bits == null ? '—' : String((bits >> i) & 1);
      el.dataset.bit = v;
      el.textContent = `${i + 1} ${name} · ${v}`;
    });
  }
  set('io-status', `累计完成 ${sample?.count ?? '—'} · 辅助输入 ${hex(sample?.aux) ?? '—'} · 控制方式 ${['I/O', 'RS485/232'][sample?.mode] ?? '—'}`);
}

function readings(sample) {
  io(sample);
  if (sample) showMode(sample.mode, sample.aux);
  const empty = sample?.count === 0 && sample.task?.elapsed === 0 && sample.task?.torque === 0 && sample.task?.angle === 0 && sample.task?.code === 0;
  const result = empty ? null : sample?.task;
  set('torque', result?.torque.toFixed(3));
  set('angle', result?.angle.toFixed(1));
  set('elapsed', result?.elapsed);
  set('result', result?.result);
  set('rpm', sample?.rpm);
  set('fault', hex(sample?.fault));
  if (sample?.errors?.length || (!result && !empty)) {
    badge('反馈未确认', 'error');
    return set('feedback', sample?.errors?.join(' · ') || '等待驱动器反馈');
  }
  badge('在线', 'online');
  const running = sample.outputs == null ? '状态未知' : sample.outputs & 1 ? '运转中' : '已停止';
  set('feedback', `${empty ? '尚无拧紧结果' : `最近一次拧紧${mode === 0 ? ` · 任务 ${result.number}` : ''}`}　${running}　${info.recording || '等待采集'}　采样于 ${new Date(sample.sampled * 1000).toLocaleTimeString()}`);
}

function renderSettings(next, keepDraft = false) {
  const changed = next.revision !== info?.revision;
  info = next;
  const auto = info.handshake;
  const phases = { off: '自动待命', waiting: '自动待命', sync: auto.req || auto.pickup_req ? '等待归零' : '正在核对', ready: '已就绪', running: '执行中', done: '等待应答', ack_timeout: '应答超时', fault: '需核对' };
  set('auto-state', auto.manual_debug ? '手动调试中' : auto.stopped ? '已停止' : phases[auto.phase]);
  $('auto-state').dataset.state = ['fault', 'ack_timeout'].includes(auto.phase) ? 'error' : auto.manual_debug ? 'debug' : auto.enabled ? 'online' : '';
  const bit = (n) => (auto[n] == null ? '—' : Number(auto[n]));
  set('auto-lines', `拧紧握手 · BitOut32 REQ ${bit('req')}　BitIn32 BUSY ${bit('busy')}　BitIn33 DONE ${bit('done')}　BitIn34 OK ${bit('ok')}`);
  set('pickup-lines', `取钉认帽 · BitOut33 REQ ${bit('pickup_req')}　BitIn35 BUSY ${bit('pickup_busy')}　BitIn36 DONE ${bit('pickup_done')}　BitIn37 OK ${bit('pickup_ok')}`);
  if ((auto.phase === 'fault' || auto.stopped || auto.enabled) && $('auto-report').dataset.state !== 'error') set('auto-report', '');

  set('auto-note', auto.manual_debug ? '机器人自动握手已暂停。退出调试后按已保存参数自动核对，任务调度仍需手动恢复。'
    : auto.stopped ? '已执行停止请求，请核对停机状态后重新启用握手。'
    : auto.phase !== 'off' ? auto.note
    : `${!info.configured ? '请先保存电批连接。' : !info.live ? '请先授权真机控制。' : !info.robot_connected ? '请先连接机械臂。' : '点击「核对并启用握手」建立机器人通信联动；如需修改配方可点击「调整默认参数」。'}`);

  if (changed && !keepDraft) {
    draftOpen = false;
    const { pickup, entry, entry_enabled, torque, speed, angle, free_duration_ms } = info.defaults, lim = info.limits;
    $('target').value = nm(lim && lim.minimum === lim.maximum ? lim.minimum : torque);
    $('speed').value = speed;
    $('target-angle').value = angle / 10;
    $('auto-timeout').value = auto.timeout_ms;
    $('auto-pickup').checked = Boolean(auto.pickup);
    $('pickup-speed').value = pickup.speed;
    $('pickup-limit').value = nm(pickup.limit);
    $('pickup-ms').value = pickup.duration_ms;
    $('entry-on').checked = entry_enabled;
    $('entry-speed').value = entry.speed;
    $('entry-angle').value = entry.angle / 10;
    $('entry-limit').value = nm(entry.limit);
    $('duration').value = free_duration_ms;
  }
  if (changed) {
    set('process', '读取驱动器后显示第一步、贴合点和终拧参数。');
    set('auto-report', '');
    set('actual', '');
    state = owner = loaded = catalog = group = null;
    ioCache.di = ioCache.do = undefined;
    showMode(undefined);
    io(null);
    invalidate();
    if (!$('panel').hidden) loadCatalog();
    lastMetrics = 0;
    compareTargets();
    resetSettings();
    $('editor').open = !info.configured;
    $('disconnect').hidden = !info.enabled;
    $('reconnect').hidden = !info.configured;
    set('endpoint', info.configured ? `${info.config.host}:${info.config.port} · ${info.config.unit} 号站` : '尚未配置 Modbus TCP 地址');
    for (const id of ['torque', 'angle', 'elapsed', 'result', 'rpm', 'fault']) set(id);
    for (const id of ['feedback', 'state', 'reverse']) set(id, '');
    badge(info.enabled ? '等待采样' : info.configured ? '已断开' : '未配置');
  } else showMode(mode);

  set('settings-access', !info.can_configure ? '此电脑没有连接设置权限。请在 Orin 本机或授权电脑上修改 TCP 地址。'
    : !info.can_authorize && !info.live ? '此电脑可编辑和保存 TCP 连接；真机控制需另行授权。' : '输入电批或网关 IPv4 地址，只读核对通过后保存。');
  if ($('queue-note')) {
    set('queue-note', !info.enabled ? '请先在下方验证并保存 TCP 连接。'
      : !info.live ? '当前为只读监控连接。请在授权电脑上启用真机控制。'
      : info.idle ? (auto.manual_debug ? '手动调试已就绪：调度与机器人握手均已暂停，可按当前控制方式执行调试。' : '调度已暂停。点击右侧「进入手动调试」即可暂停机器人握手并展开手动操控台。')
      : '进入手动调试前请先点击「暂停调度」，等待当前运行任务结束。');
  }
  if (auto.enabled && !auto.manual_debug) set('access', '');
  else if (!info.can_configure) set('access', '当前电脑仅可查看实时反馈。');
  else if (info.configured && !info.enabled) set('access', '连接已断开，采集暂停。可点击「重新连接」或展开下方连接设置修改地址。');
  else if (!info.live) set('access', info.can_authorize ? '当前为只读监控模式。如需操作电批，请点击「设置真机控制」配置扭矩与转速安全限值。' : '只读监控模式（真机控制权限由服务端配置）。');
  else {
    const l = info.limits, r = l.minimum === l.maximum ? `固定扭矩 ${nm(l.minimum)} N·m` : `扭矩范围 ${nm(l.minimum)}–${nm(l.maximum)} N·m`;
    set('access', `安全限值：${r} · 最高转速 ${l.rpm} rpm${isManualPage || auto.manual_debug ? ' · 每次下发前自动只读复核驱动器状态' : ''}`);
  }
}

function renderControl(s) {
  if (s.revision !== state?.revision || (state?.busy && !s.busy)) { badge('等待采样'); set('feedback', '正在刷新设备状态…'); lastMetrics = 0; }
  state = s;
  fresh = true;
  if (!s.busy || s.revision !== owner) owner = null;
  const l = s.limits;
  $('target').min = nm(l.minimum);
  $('target').max = $('pickup-limit').max = $('entry-limit').max = nm(l.maximum);
  $('speed').max = $('pickup-speed').max = $('entry-speed').max = l.rpm;
  $('pickup-speed').min = -l.rpm;

  if (s.ready && s.task === task() && loaded !== s.revision) {
    if (s.mode === 1) {
      const entry = s.first_angle ? `入牙 ${s.first_speed} rpm / ${s.first_angle / 10}°` : '入牙 0°（跳过）';
      set('process', `${s.tightening_type === 1 ? '三步扭矩模式' : '非三步扭矩模式'} · ${entry} · 贴合 ${nm(s.seat)} N·m · 终拧 ${s.third_speed} rpm / ${nm(s.finish)} N·m · 保持 ${s.hold} ms · 上限 ${s.duration} ms`);
    }
    loaded = s.revision;
  }
  if (s.mode != null && (s.ready || s.status === '已切换') && lastMetrics === 0) showMode(s.mode, s.aux);
  set('actual', s.ready && s.task === task() ? `驱动器读回 · ${nm(s.torque)} N·m · ${s.angle / 10}° · ${s.speed} rpm` : '');
  compareTargets();
  set('progress', `${s.trace ? `追踪 ${s.trace}` : ''}${s.start_ack_ms != null ? `　启动应答 ${s.start_ack_ms} ms` : ''}`);

  const ml = s.mode === 1 ? '通信控制 · ' : s.mode === 0 ? 'I/O 控制 · ' : '';
  set('state', s.status === '已切换' ? `${ml}已切换。下一次操作会自动读取驱动器。`
    : s.ready && s.mode === 0 && info.idle ? 'I/O 控制下由外部 DI5–DI8 选号运行；上方可切换槽位读写配方，或切换为通信控制。'
    : mode === 0 && s.ready && s.task !== task() ? '任务槽位已变更，请点击「读取驱动器」。'
    : !s.ready && !s.busy && s.status === '已读取' ? '读取缓存已逾 60 秒，下次操作前自动重读。' : `${ml}${s.status} · ${s.note}`);

  const rev = (s.reverse_steps || []).map(([rpm, a, lim, w], i) => `第 ${i + 1} 步 ${rpm} rpm / ${a / 10}° / ${nm(lim)} N·m / 等待 ${w} ms`);
  set('reverse', s.task !== task() || !rev.length ? '' : `拧松配方 · ${rev.join('，')}　自由运行 · ${s.free_speed} rpm / ${nm(s.free_limit)} N·m`);

  if (s.busy) { badge('操作中', 'debug'); set('rpm', s.rpm); set('feedback', '动作期间暂停后台轮询采样，保留最近一次拧紧结果。'); lastMetrics = 0; }
  if (s.uncertain) { badge('停止未确认', 'error'); report(s.note); }
  else if (recovery && !s.busy && recovery.trace === s.trace && recovery.action === s.op) { report(); recovery = null; }
  controls();
}

const schedule = (delay) => { clearTimeout(timer); timer = setTimeout(poll, delay); };

async function heartbeat(id) {
  const revision = owner, { op, trace } = state;
  for (let attempt = 0; attempt < 2; attempt++) {
    if (id !== generation || revision !== owner || document.hidden) return;
    try {
      const next = await api('manual', { action: 'pulse', revision }, 650, trace);
      if (id !== generation || revision !== owner || document.hidden) return;
      if (attempt && motion.includes(op)) diagnostic(op, 'pulse_recovered', trace);
      return renderControl(next);
    } catch (err) { if (!err.transport || attempt) throw err; }
  }
}

async function poll() {
  if (busy || document.hidden) return;
  const id = ++generation;
  try {
    if (owner) return await heartbeat(id);
    const next = await api('status');
    if (id !== generation) return;
    renderSettings(next);
    fresh = true;
    if (info.live) renderControl(info.control);
    if (!reading && info.enabled && !state?.busy && !state?.uncertain && Date.now() - lastMetrics >= 1900) {
      lastMetrics = Date.now();
      const sample = await api('metrics', undefined, 6500);
      if (id === generation && sample.revision === info.revision) readings(sample);
    }
  } catch (e) {
    if (id !== generation) return;
    fresh = false;
    const lost = owner || (state?.busy && state.op !== 'inspect');
    owner = null;
    readings(null);
    set('feedback', e.message);
    if (lost) {
      if (!recovery && motion.includes(state.op)) diagnostic(state.op, 'pulse_lost', state.trace);
      recovery = { trace: state.trace, action: state.op };
      report('动作状态暂未确认，已停止发送心跳。请立即现场核对，未停转请拍下独立急停。');
      try { const latest = await api('manual/state', undefined, 1200); if (id === generation) renderControl(latest); } catch { /* retain warning */ }
    }
  } finally {
    if (id === generation) { controls(); schedule(owner ? 220 : state?.busy ? 300 : info?.live ? 850 : 2200); }
  }
}

async function send(path, body, trace) {
  const id = ++generation;
  clearTimeout(timer);
  busy = true;
  recovery = null;
  if (body.action === 'stop') owner = null;
  controls();
  report();
  try {
    const result = await api(path, body, path === 'manual' ? 3500 : 14000, trace);
    if (id !== generation) return;
    if (path !== 'manual') {
      const keepDraft = info.live && result.live && ['host', 'port', 'unit'].every((k) => info.config[k] === result.config[k])
        && (path === 'connection' || (path === 'handshake' && body.action === 'disable'));
      renderSettings(result, keepDraft);
      if (result.live) renderControl(result.control);
      if (path === 'handshake') {
        set('auto-report', body.action === 'save' ? '默认值已保存到配置文件，重启后继续生效。' : '');
        $('auto-report').dataset.state = 'online';
      } else {
        set('save-result', path === 'disconnect' ? '已断开连接，保留配置与历史。' : '连接验证通过并已保存。');
        $('save-result').dataset.state = 'online';
        if (path === 'connection') $('editor').open = false;
      }
    } else {
      if (writes.includes(body.action)) {
        if (result.busy && !document.hidden && (!trace || result.trace === trace) && body.action === result.op) owner = result.revision;
        invalidate('已提交指令，请核对执行状态并重新读取参数。');
      }
      renderControl(result);
    }
  } catch (e) {
    diagnostic(body.action, e.timeout ? 'request_timeout' : 'request_failed', trace);
    if (id !== generation) return;
    fresh = false;
    owner = null;
    if (path !== 'manual') {
      const target = path === 'handshake' ? 'auto-report' : 'save-result';
      set(target, e.message);
      $(target).dataset.state = 'error';
    } else if (e.transport && body.action === 'stop') {
      report('停止请求未收到应答。请立即现场核对，未停转请使用独立急停。');
    } else if (e.transport && writes.includes(body.action)) {
      recovery = { trace, action: body.action };
      report(`${e.message}，正在只读核对本次请求。请先确认停机，勿重复启动。`);
      try {
        const latest = await api('manual/state', undefined, 1500);
        if (id !== generation) return;
        renderControl(latest);
        if (!latest.uncertain && (latest.trace !== trace || latest.op !== body.action)) report('未查到本次指令受理记录。请核对现场和驱动器状态，系统未重发指令。');
      } catch { /* no retry */ }
    } else report(e.message);
  } finally {
    if (id === generation) { busy = false; controls(); schedule(0); }
  }
}

function confirmAction(path, body, summary, trace) {
  confirmation = { path, body, trace };
  const setup = path === 'connection';
  set('question', setup ? '确认电批设置' : '确认真机操作');
  set('summary', trace ? `${summary}\n追踪编号 ${trace}` : summary);
  set('warning', setup ? '保存仅执行寄存器只读核对，不会启动电批。请核对站号与安全限值。' : '请确认危险区域无人、外部控制端已隔离、配方无误且独立急停可用。');
  set('execute', setup ? '确认保存' : '确认执行');
  $('danger').hidden = body.action !== 'factory';
  $('proof').value = '';
  $('execute').disabled = body.action === 'factory';
  $('confirmBox').showModal();
  diagnostic(body.action, 'dialog', trace);
}

async function changeDebugMode(manual) {
  if (busy || !info?.live || !fresh || (manual ? $('auto-disable') : $('auto-return')).disabled) return false;
  if (!confirm(manual ? '进入手动调试将暂停机器人拧紧和取钉握手。请确认机器人已停稳且无待处理电批请求。'
    : '退出调试将按已保存的通信参数恢复自动握手（未保存草稿不生效）。请确认现场停稳且请求已归零。')) return false;
  await send('handshake', { action: manual ? 'disable' : 'auto', revision: info.revision, timeout_ms: info.handshake.timeout_ms, robot_revision: info.robot_revision, confirmed: true });
  return info.handshake.manual_debug === manual;
}

$('auto-disable').onclick = () => changeDebugMode(true);
$('auto-return').onclick = () => changeDebugMode(false);
if ($('debug-mode')) $('debug-mode').onclick = () => changeDebugMode(!info.handshake.manual_debug);
if ($('return-workbench')) $('return-workbench').onclick = async (e) => {
  if (!info?.handshake.manual_debug || e.metaKey || e.ctrlKey) return;
  e.preventDefault();
  if (await changeDebugMode(false)) location.assign('/tasks#e350');
};
$('debug-link').onclick = async (e) => {
  if (!info?.live || info.handshake.manual_debug || !info.idle || e.metaKey || e.ctrlKey) return;
  e.preventDefault();
  if (await changeDebugMode(true)) location.assign('/e350/manual');
};

for (const action of ['save', 'enable']) {
  $('auto-' + action).onclick = () => {
    const checkForms = () => $('parameters').reportValidity() && $('auto-timeout').reportValidity() && $('entry-form').reportValidity() && $('duration').reportValidity() && validatePickup();
    if (!checkForms()) { draftOpen = true; syncVisibility(); checkForms(); return; }
    const body = {
      action, ...targets(), cap_steps: true, timeout_ms: Number($('auto-timeout').value),
      pickup: pickupSettings(), pickup_enabled: $('auto-pickup').checked,
      manual_entry: $('entry-on').checked ? entrySettings() : null, free_duration_ms: Number($('duration').value),
      robot_revision: info.robot_revision, revision: info.revision,
    };
    if (body.manual_entry && !validEntry(body, body.manual_entry)) return;
    const entry = body.manual_entry;
    const summary = `保存默认值到配置文件\n${describe(body)}\n手动入牙 · ${entry ? `${entry.speed} rpm · ${entry.angle / 10}° · ${nm(entry.limit)} N·m` : '沿用驱动器'}\n认帽 · ${body.pickup.speed} rpm · ${nm(body.pickup.limit)} N·m · ${body.pickup.duration_ms} ms\n自由运行 · ${body.free_duration_ms} ms\n机器人认帽 · ${body.pickup_enabled ? '启用' : '关闭'} · 超时 ${body.timeout_ms} ms`;
    if (action === 'enable') {
      body.confirmed = true;
      confirmAction('handshake', body, `${$('endpoint').textContent}\n${summary}。请确认 BitOut32/33 与 BitIn32–37 映射，新请求将启动电批。`);
    } else if (confirm(`${summary}\n拧紧目标与机器人共用。${info.handshake.manual_debug ? '退出调试后使用新参数。' : '保存后将自动核对握手。'}`)) send('handshake', body);
  };
}

$('settings').onsubmit = (e) => {
  e.preventDefault();
  const body = { revision: info.revision, host: $('host').value.trim(), port: Number($('port').value), unit: Number($('unit').value) };
  for (const k of timing) body[k] = Number($(k).value);
  const changed = ['host', 'port', 'unit'].some((k) => body[k] !== info.config[k]), ep = `${body.host}:${body.port} · ${body.unit} 号站`;
  if (info.can_authorize && $('manual').checked) {
    if (info.limits && changed) { set('save-result', '请先取消真机控制并保存新地址，再为新设备设置限值。'); $('save-result').dataset.state = 'error'; return; }
    body.control = { manual: true, torque_min_nm: $('min').value, torque_max_nm: $('max').value, max_rpm: Number($('max-rpm').value), confirmed: true };
    confirmAction('connection', body, `${ep} · 启用控制 · ${body.control.torque_min_nm}–${body.control.torque_max_nm} N·m · 最高 ${body.control.max_rpm} rpm`);
  } else {
    if (info.can_authorize) body.control = { manual: false };
    if ((info.can_authorize && info.limits) || (changed && info.configured)) confirmAction('connection', body, `${ep} · 保存为只读连接，更换设备将重置采集站号。`);
    else send('connection', body);
  }
};

$('disconnect').onclick = () => { if (confirm('确认断开电批？后台采集将暂停，断开期间的结果可能缺失。')) send('disconnect', { revision: info.revision }); };
$('reconnect').onclick = () => send('connection', { ...info.config, revision: info.revision });
$('setup-control').onclick = () => {
  $('editor').open = true;
  const f = !info.configured ? $('host') : $('manual').checked ? $('min') : $('manual');
  f.scrollIntoView({ block: 'center' });
  f.focus();
};

async function pauseQueue() {
  if (!info?.live || !confirm('确认暂停 MDDriver 任务调度？当前任务会继续完成，等待任务将保留。')) return;
  if ($('pause')) $('pause').disabled = true;
  $('prepare').disabled = true;
  try {
    const res = await fetch('/api/tasks/pause', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}', signal: AbortSignal.timeout(4000) });
    const q = res.ok ? await res.json() : null;
    if (!q?.paused) throw Error();
    report(q.active ? '调度已暂停，等待当前任务结束。' : '');
    schedule(0);
  } catch { report('未确认调度暂停，请检查任务队列。'); }
}
if ($('pause')) $('pause').onclick = pauseQueue;
$('prepare').onclick = () => (info.idle ? changeDebugMode(true) : pauseQueue());
$('parameters').onsubmit = $('entry-form').onsubmit = $('pickup-settings').onsubmit = (e) => e.preventDefault();
$('entry-on').onchange = () => { compareTargets(); controls(); };
$('parameters').oninput = compareTargets;
$('auto-pickup').onchange = $('auto-timeout').oninput = updateRecipeSummary;
$('use-current').onclick = async () => {
  if (!await checkAction('tighten') || !inspected('tighten') || document.hidden) return;
  $('target').value = nm(state.torque);
  $('target-angle').value = state.angle / 10;
  $('speed').value = state.speed;
  $('entry-on').checked = false;
  compareTargets();
  controls();
};
$('inspect').onclick = () => send('manual', { action: 'inspect', ...(mode === 0 ? { task: task() } : { current: true }), revision: state.revision });
$('halt').onclick = $('pickup-stop').onclick = () => send('manual', { action: 'stop' });

const inspected = (action) => state?.ready && state.mode === mode && mode === (action === 'switch' ? 0 : 1)
  && (action === 'switch' || action === 'switch_io' || (state.current && state.task === task()));

async function checkAction(action, trace) {
  if (inspected(action)) return true;
  const id = ++generation, connection = info.revision;
  clearTimeout(timer);
  busy = true;
  controls();
  report();
  set('state', '正在核对控制方式、参数和停机状态，尚未下发…');
  try {
    const read = await api('manual', { action: 'inspect', current: true, revision: state.revision }, 3000, trace);
    const deadline = Date.now() + 15000;
    while (id === generation && !document.hidden) {
      const next = await api('status');
      if (id !== generation || document.hidden) return false;
      const s = next.control;
      if (next.revision !== connection || !next.live || s?.revision !== read.revision || s.op !== 'inspect' || !next.idle || next.handshake.enabled) {
        throw Error('设备或调度状态已变化，未下发。请核对后再操作。');
      }
      if (!s.busy) {
        renderSettings(next);
        renderControl(s);
        if (!s.ready || s.uncertain) throw Error('未下发。' + s.note);
        if (!inspected(action)) throw Error('控制方式或驱动器参数已变化，未下发。请重新核对。');
        return true;
      }
      if (Date.now() >= deadline) throw Error('读取驱动器超时，未下发。请检查站号和通信。');
      await new Promise((r) => setTimeout(r, 150));
    }
  } catch (err) { if (id === generation) report(err.message); }
  finally { if (id === generation) { busy = false; controls(); schedule(0); } }
  return false;
}

for (const action of motion) {
  $(action).onclick = async () => {
    if ((action === 'tighten' && (!$('parameters').reportValidity() || !$('entry-form').reportValidity()))
      || (action === 'pickup' && !validatePickup()) || (action === 'free' && !$('duration').reportValidity())) return;
    const trace = Array.from(crypto.getRandomValues(new Uint8Array(8)), (n) => n.toString(16).padStart(2, '0')).join('');
    if (!await checkAction(action, trace) || $(action).disabled || document.hidden) return;
    const body = { action, revision: state.revision };
    let detail = '从 I/O 切换为通信控制（RS485/232）。请确认外部启动信号已释放。';
    if (['loosen', 'free'].includes(action)) body.task = task();
    if (action === 'switch_io') { body.confirm = 'IO'; detail = '切换为 I/O 控制，请先断开外部启动信号'; }
    else if (action === 'free') { body.duration_ms = Number($('duration').value); detail = `自由运行 ${body.duration_ms} ms · ${state.free_speed} rpm · 限制 ${nm(state.free_limit)} N·m`; }
    else if (action === 'pickup') { Object.assign(body, pickupSettings(), { current: true }); detail = `${pickupSummary(body)}\n手动到时停止，不执行拧紧。`; }
    else if (action === 'tighten') {
      if (state.tightening_type !== 1) return report('当前驱动器未处于三步扭矩模式，未启动。');
      Object.assign(body, targets(), { current: true, cap_steps: true });
      let entryNote = `沿用当前第一步，入牙角度 ${state.first_angle / 10}°。`;
      if ($('entry-on').checked) {
        body.entry = entrySettings();
        if (!validEntry(body, body.entry)) return;
        entryNote = `写入第一步并保留 · ${body.entry.speed} rpm / ${body.entry.angle / 10}° / 上限 ${nm(body.entry.limit)} N·m。`;
      }
      detail = `驱动器当前 · ${describe(state)}\n通信下发并拧紧 · ${describe(body)}\n${entryNote}\n${speedSummary(body.speed, body.entry)}\n写入变化值并核对后立即启动（不含认帽）。`;
    } else if (action === 'loosen') detail = $('reverse').textContent;
    confirmAction('manual', body, `${state.limits.device} · ${state.limits.unit} 号站 · ${detail}`, trace);
  };
}

$('confirmBox').oncancel = () => diagnostic(confirmation.body.action, 'cancelled', confirmation.trace);
$('cancel').onclick = () => { diagnostic(confirmation.body.action, 'cancelled', confirmation.trace); $('confirmBox').close(); };
$('execute').onclick = () => {
  const { path, body, trace } = confirmation;
  if (body.action === 'factory' && $('proof').value !== 'RESTORE FACTORY') return;
  $('confirmBox').close();
  if (body.revision !== (path === 'manual' ? state?.revision : info.revision) || (motion.includes(body.action) && !inspected(body.action))
    || (path === 'manual' && buttons(body.action).disabled) || (path === 'handshake' && (body.robot_revision !== info.robot_revision || $('auto-enable').disabled))) {
    diagnostic(body.action, 'expired', trace);
    return report('状态已变化，请重新读取后再操作。');
  }
  send(path, body, trace);
  diagnostic(body.action, 'confirmed', trace);
};

function leave() {
  if (!owner) return;
  owner = null;
  fetch('/e350/api/manual', { method: 'POST', headers: { 'X-E350-Action': '1', 'Content-Type': 'application/json' }, body: JSON.stringify({ action: 'stop' }), keepalive: true }).catch(() => {});
}
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('confirmBox').open && state?.busy) $('halt').click(); });
document.addEventListener('visibilitychange', () => { if (document.hidden) leave(); else schedule(0); });
window.addEventListener('pagehide', leave);

$('proof').oninput = () => { $('execute').disabled = $('proof').value !== 'RESTORE FACTORY'; };
$('resetFault').onclick = () => confirmAction('manual', { action: 'reset', confirm: 'RESET', revision: state.revision }, `${$('endpoint').textContent} · 复位故障。请先排除故障原因。`);
$('factory').onclick = () => confirmAction('manual', { action: 'factory', confirm: 'RESTORE FACTORY', revision: state.revision }, `${$('endpoint').textContent} · 恢复出厂设置将清除驱动器全部配方，请先做好备份。`);

const hints = {
  basic: '浮锁和滑牙判定为 0 时关闭该项。基本参数变化可能重算三步参数，写入后请复读。',
  steps: '第二步速度与基本参数共用。贴合点扭矩须为目标扭矩的 10%–100%。',
  reverse: '第二步角度为 0 时仅执行第一步。有效步骤须使用负转速。',
  free: '速度正负表示转向，执行时受工作台时长和心跳限制。',
  calibration: '作用于整个驱动器。偏置限制为所选任务目标扭矩的 ±20%。',
  home: '启用前请确认回归路径及方向。开关、速度、偏移和延时为全局参数。',
  system: '修改站号或波特率后需断电重启驱动器，并同步调整外部网关和 TCP 连接。',
};
const paramNote = (msg, err = false) => { set('param-note', msg); $('param-note').dataset.state = err ? 'error' : ''; };
const scaled = (v, f) => (v / 10 ** f.digits).toFixed(f.digits);

function invalidate(msg = '') {
  readId++;
  reading = edits = false;
  snapshot = null;
  $('values').replaceChildren();
  paramNote(msg);
  if (group) showGroup();
}

function showGroup() {
  set('panel-title', `${group.global ? '全局' : mode === 0 ? `任务 ${task()}` : '当前通信参数'} · ${group.title}`);
  set('help', hints[group.id]);
  for (const b of $('groups').children) b.setAttribute('aria-pressed', String(b.dataset.id === group.id));
  const frag = document.createDocumentFragment();
  for (const f of group.fields) {
    const val = snapshot?.values[f.key], label = document.createElement('label');
    label.append(f.label + (f.unit ? ` · ${f.unit}` : ''));
    const choices = f.unit === 'bps' ? catalog.baud : f.key === 'enabled' ? ['关闭', '开启'] : ['mode', 'mode_config'].includes(f.key) ? ['I/O', 'RS485/232'] : null;
    const ctrl = document.createElement(choices ? 'select' : 'input');
    if (choices) {
      ctrl.add(new Option('—', ''));
      choices.forEach((v, i) => ctrl.add(new Option(v, String(i))));
      if (val != null && choices[val] == null) ctrl.add(new Option(`原始值 ${hex(val)}`, String(val)));
    } else Object.assign(ctrl, { type: 'number', step: String(10 ** -f.digits), min: scaled(f.low, f), max: scaled(f.high, f), placeholder: '—' });
    ctrl.dataset.key = f.key;
    ctrl.dataset.locked = String(f.readonly || val == null || (choices && choices[val] == null));
    ctrl.value = val == null ? '' : scaled(val, f);
    ctrl.oninput = () => {
      ctrl.dataset.edited = String(ctrl.value === '' || Number(ctrl.value) !== val / 10 ** f.digits);
      edits = Boolean($('values').querySelector('[data-edited="true"]'));
      controls();
    };
    const note = document.createElement('small');
    note.textContent = hex(f.register + (group.global ? 0 : task() * 100)) + (f.words === 2 ? ' · 32位' : '')
      + (['torque', 'speed', 'first_speed', 'angle', 'duration'].includes(f.key) ? ' · 非零' : '')
      + (f.readonly ? ' · 只读' : '') + (snapshot?.errors[f.key] ? ` · ${snapshot.errors[f.key]}` : '');
    label.append(ctrl, note);
    frag.append(label);
  }
  $('values').replaceChildren(frag);
  controls();
}

async function loadCatalog() {
  const rev = info?.revision;
  try {
    const result = await api('parameters');
    if (rev !== info?.revision) return;
    catalog = result;
    $('groups').replaceChildren(...catalog.groups.map((item) => {
      const btn = Object.assign(document.createElement('button'), { type: 'button', textContent: item.title, className: 'button refresh-button' });
      btn.dataset.id = item.id;
      btn.onclick = () => {
        if (item === group || (edits && !confirm('切换分组将放弃未写入的修改，是否继续？'))) return;
        group = item;
        invalidate('请先读取本组。');
      };
      return btn;
    }));
    group = result.groups[0];
    invalidate(info.enabled ? '请先读取本组。' : '请先建立 TCP 连接。');
  } catch (err) { paramNote(err.message, true); }
}

$('open').onclick = () => { $('panel').hidden = false; if (!group) loadCatalog(); $('panel').scrollIntoView({ block: 'nearest' }); };
$('close').onclick = () => { $('panel').hidden = true; };
$('task').onchange = () => { loaded = null; invalidate('任务号已切换，请重新读取。'); if (state) renderControl(state); };
$('read').onclick = async () => {
  if (edits && !confirm('读取将放弃未写入的修改，是否继续？')) return;
  const id = ++readId;
  reading = true;
  controls();
  paramNote('正在读取驱动器…');
  try {
    const result = await api(`parameters?group=${group.id}&task=${task()}`, undefined, 25000);
    if (id !== readId) return;
    if (result.revision !== info.revision) throw Error('连接设置已变化。');
    snapshot = result;
    edits = false;
    const failed = Object.keys(result.errors).length;
    paramNote(failed ? `${failed} 项未能读取，已禁用。` : '读取完成，仅写入已修改项。', Boolean(failed));
    showGroup();
  } catch (err) { if (id === readId) { invalidate(); paramNote(err.message, true); } }
  finally { if (id === readId) { reading = false; controls(); } }
};

$('recipe').noValidate = true;
$('recipe').onsubmit = (e) => {
  e.preventDefault();
  if ($('configure').disabled) return;
  const before = {}, values = {}, changes = [];
  for (const ctrl of $('values').querySelectorAll('[data-edited="true"]')) {
    const f = group.fields.find((x) => x.key === ctrl.dataset.key);
    if (ctrl.disabled || ctrl.value === '' || !ctrl.reportValidity() || (['first_speed', 'speed'].includes(f.key) && Number(ctrl.value) === 0)) {
      return paramNote(`请核对 ${f.label} 的范围和小数位。`, true);
    }
    before[f.key] = snapshot.values[f.key];
    values[f.key] = Math.round(Number(ctrl.value) * 10 ** f.digits);
    const fmt = (v) => (f.unit === 'bps' ? catalog.baud[v] : scaled(v, f));
    changes.push(`${f.label}　${fmt(before[f.key])} → ${fmt(values[f.key])} ${f.unit}`);
  }
  confirmAction('manual', { action: 'configure', group: group.id, task: task(), before, values, confirmed: true, revision: state.revision },
    [$('endpoint').textContent, $('panel-title').textContent, ...changes, hints[group.id]].join('\n'));
};

document.getElementById('refresh-feedback')?.addEventListener('click', () => schedule(0));
poll();
