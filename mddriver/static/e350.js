// MDDriver task page. The E350 is a Modbus TCP peer. Only the owner of an
// accepted action renews its lease. Neither polling nor reconnect replays it.
/** @import {ToolControl} from "../../types/controls" */
/** @import {Catalog, Command, Confirmation, ConnectionBody, Control, Entry, Field, Group, MotionBody,
 * Pickup, Sample, Settings, Snapshot, Targets, ToolApi, ToolPath, ToolResponse} from "../../types/e350" */
/** @template {string} Id @param {Id} id */
function $(id) {
  const node = document.getElementById('e350-' + id);
  if (!node) throw new Error(`页面缺少控件 ${id}`);
  return /** @type {ToolControl<Id>} */ (node);
}
// These controls exist only on the manual page.
/** @type {HTMLButtonElement|null} */
const debugMode = document.querySelector('button#e350-debug-mode');
/** @type {HTMLButtonElement|null} */
const pauseButton = document.querySelector('button#e350-pause');
const queueNote = document.querySelector('p#e350-queue-note');
/** @type {HTMLAnchorElement|null} */
const returnLink = document.querySelector('a#e350-return-workbench');
/** @param {string} id @param {string|number|null} [value] */
const set = (id, value) => { $(id).textContent = String(value ?? '—'); };
/** @param {number} value */
const nm = (value) => (value / 1000).toFixed(3);
/** @param {number|null|undefined} v */
const hex = (v) => v == null ? null : '0x' + v.toString(16).toUpperCase().padStart(4, '0');
/** @type {Settings|undefined} */
let info;
/** @type {Control|null} */
let state = null;
/** @type {number|null} */
let owner = null;
/** @type {number|null} */
let loaded = null;
/** @type {Confirmation|undefined} */
let confirmation;
/** @type {number|undefined} */
let timer;
let lastMetrics = 0;
let busy = false, generation = 0, fresh = false;
/** @type {{action?:string, trace?:string|null}|null} */
let recovery = null;
const motion = ['tighten', 'loosen', 'free', 'pickup', 'switch', 'switch_io'];
const writes = [...motion, 'configure', 'reset', 'factory'];
const timing = /** @type {const} */ (['connect_ms', 'response_ms', 'idle_ms', 'poll_ms']);
const endpointKeys = /** @type {const} */ (['host', 'port', 'unit']);
/** @type {number|undefined} */
let mode;
let slot = 0;
const task = () => mode === 0 ? Number($('task').value) : slot;
for (let i = 0; i < 16; i++) $('task').add(new Option(String(i), String(i)));
/** @param {number|undefined} value @param {number} [aux] */
function showMode(value, aux) {
  const previous = task(), old = mode;
  mode = value;
  if (aux != null) slot = (aux >> 4) & 15;
  $('task-picker').hidden = mode !== 0;
  $('direct').hidden = $('direct-note').hidden = mode !== 1;
  $('cycle').hidden = $('free-label').hidden = $('auto-save').hidden = mode !== 1;
  $('auto').hidden = mode !== 1 && !info?.handshake.enabled && !info?.handshake.manual_debug && info?.handshake.phase !== 'fault';
  set('mode', ['I/O 控制','通信控制 · RS485/232'][mode ?? -1] ?? '控制方式待核对');
  if (old !== mode || previous !== task()) invalidate('控制方式或参数已变化，请重新读取。');
}
function targets() {
  return {torque:Math.round(Number($('target').value)*1000),
    angle:Math.round(Number($('target-angle').value)*10), speed:Number($('speed').value)};
}
/** @param {Targets} body */
const describe = body => nm(body.torque) + ' N·m · ' + body.angle/10 + '° · ' + body.speed + ' rpm';
function entrySettings() {
  return {speed:Number($('entry-speed').value), angle:Math.round(Number($('entry-angle').value)*10),
    limit:Math.round(Number($('entry-limit').value)*1000)};
}
/** @param {Targets} body @param {Entry} entry */
function validEntry(body, entry) {
  if (entry.speed <= body.speed && entry.limit <= body.torque && entry.angle < body.angle) return true;
  report('入牙速度和扭矩上限不得超过旋入速度和目标扭矩，入牙角度应小于目标角度。');
  return false;
}
function compareTargets() {
  const values = targets();
  const current = state?.ready && state.current && state.task === task() && mode === 1 ? state : null;
  const different = current && (current.torque !== values.torque || current.angle !== values.angle || current.speed !== values.speed);
  $('compare').dataset.changed = String(Boolean(different));
  set('compare', different ? '驱动器 ' + describe(current) + ' → 待下发 ' + describe(values) :
    current ? '基本目标与驱动器读回一致' : '点击“读取驱动器”核对当前工艺。');
  $('entry-fields').hidden = !$('entry-on').checked;
  set('entry-note', $('entry-on').checked ? '写入第一步并保留在当前槽位。此段角度扭力免检，须核对扭矩上限。' :
    '沿用驱动器第一步，角度为 0° 时跳过入牙。');
  set('pickup-note', '最长转动时间从发送启动字开始计算，包含应答延迟。时长过短可能来不及采样转速。');
}
function pickupSettings() {
  return {speed:Number($('pickup-speed').value), limit:Math.round(Number($('pickup-limit').value)*1000),
    duration_ms:Number($('pickup-ms').value)};
}
function validatePickup() {
  const input = $('pickup-speed');
  input.setCustomValidity(input.value !== '' && Number(input.value) === 0 ? '认帽转速不能为零' : '');
  return $('pickup-settings').reportValidity();
}
/** @param {Pickup} p */
const pickupSummary = p => '取钉认帽 · ' + (p.speed < 0 ? '反转 ' : '正转 ') + Math.abs(p.speed) +
  ' rpm · 限制 ' + nm(p.limit) + ' N·m · 最长 ' + p.duration_ms + ' ms。将修改当前自由运行参数。';
/** @param {number} speed @param {Entry} [entry] */
function speedSummary(speed, entry) {
  if (!state?.ready) return '';
  /** @type {[string,number][]} */
  const speeds = [['第一步',state.first_speed],['第二步',state.speed],['第三步',state.third_speed]];
  return speeds.map(([label,old],index) => {
      const value = index === 0 && entry ? entry.speed : index === 1 ? speed : Math.min(speed,old);
      return label + ' ' + (value === old ? old : old + ' → ' + value) + ' rpm';
    }).join('，');
}
/** @type {Catalog|null} */
let catalog = null;
/** @type {Group|null} */
let group = null;
/** @type {Snapshot|null} */
let snapshot = null;
let reading = false, readId = 0, edits = false;
/** @param {string} action */
function buttons(action) {
  const button = $(action === 'reset' ? 'resetFault' : action);
  if (!(button instanceof HTMLButtonElement)) throw Error('未知的电批操作');
  return button;
}

/**
 * @template {ToolApi} P
 * @param {P} path
 * @param {object} [body]
 * @param {number} [timeout]
 * @param {string|null} [trace]
 * @returns {Promise<ToolResponse<P>>}
 */
async function api(path, body, timeout = 2000, trace) {
  const signal = AbortSignal.timeout(timeout);
  let response, result;
  try {
    response = await fetch('/e350/api/' + path, {
      method: body ? 'POST' : 'GET', cache:'no-store',
      headers: { 'X-E350-Action': '1', 'Content-Type': 'application/json', ...(trace ? {'X-E350-Trace':trace} : {}) },
      body: body ? JSON.stringify(body) : undefined, signal,
    });
    result = await response.json();
  } catch {
    throw Object.assign(Error(signal.aborted ? '网页等待服务响应超时' : '网页无法获取服务响应'),
      {transport: true, timeout: signal.aborted});
  }
  if (!response.ok) throw Error(result.error || result.message || '请核对电批设置和当前状态');
  return result;
}

/** @param {string|undefined} action @param {string} stage @param {string|null} [trace] */
function diagnostic(action, stage, trace) {
  if (!trace) return;
  // A browser marker is never a device command. It must not delay the action or its heartbeat.
  api('diagnostic', {action,stage}, 2000, trace).catch(() => {});
}

function report(message = '') {
  $('error').hidden = !message;
  set('error', message);
}
/** @param {string} label */
function badge(label, kind = '') {
  set('session', label);
  $('session').dataset.state = kind;
}
function showBounds() {
  const visible = info?.can_authorize && $('manual').checked;
  $('bounds').hidden = !visible;
  for (const input of $('bounds').querySelectorAll('input')) input.disabled = !visible;
}
function resetSettings() {
  if (!info) return;
  const { config, limits, defaults: {bounds} } = info;
  for (const key of /** @type {const} */ ([...endpointKeys, ...timing])) $(key).value = String(config[key]);
  $('manual').checked = Boolean(limits);
  $('min').value = limits ? nm(limits.minimum) : bounds.torque_min_nm;
  $('max').value = limits ? nm(limits.maximum) : bounds.torque_max_nm;
  $('max-rpm').value = String(limits?.rpm ?? bounds.max_rpm);
  $('grant').hidden = !info.can_authorize;
  showBounds();
  set('save-result', '');
}
$('reset').onclick = resetSettings;
$('manual').onchange = showBounds;

function controls() {
  const live = info?.live && fresh;
  const auto = info?.handshake;
  const occupied = Boolean(busy || state?.busy || state?.uncertain || reading);
  const blocked = occupied || Boolean(auto?.enabled);
  // Editing the draft never writes to the driver or changes a live handshake.
  const draftLocked = occupied || !live || mode !== 1;
  for (const id of /** @type {const} */ (['auto-timeout','target','speed','target-angle','auto-pickup','pickup-speed','pickup-limit','pickup-ms','entry-on','duration'])) {
    $(id).disabled = draftLocked;
  }
  $('auto-save').disabled = draftLocked || Boolean(auto?.enabled);
  const debug = Boolean(auto?.manual_debug);
  const transferring = ['running','done','ack_timeout'].includes(auto?.phase ?? '')
    || (auto?.phase === 'sync' && Boolean(auto.busy || auto.pickup_busy));
  $('auto-enable').hidden = Boolean(auto?.enabled || debug || (auto?.phase === 'waiting' && auto.torque && !auto.stopped));
  $('auto-enable').disabled = blocked || !live || mode !== 1 || !info?.robot_connected;
  $('auto-disable').hidden = debug || !info?.live;
  $('auto-disable').disabled = !info?.can_configure || occupied || transferring;
  $('auto-return').hidden = !debug;
  $('auto-return').disabled = !live || occupied;
  if (debugMode) {
    if (returnLink) returnLink.textContent = debug ? '退出调试并返回工作台' : '返回工作台';
    debugMode.hidden = !info?.live;
    debugMode.disabled = debug ? $('auto-return').disabled : $('auto-disable').disabled;
    debugMode.textContent = debug ? '退出调试并恢复自动握手' : '进入手动调试';
  }
  const idle = live && state && !blocked && info?.idle;
  for (const id of /** @type {const} */ (['entry-speed','entry-angle','entry-limit'])) {
    $(id).disabled = draftLocked || !$('entry-on').checked;
  }
  $('use-current').disabled = !idle || mode !== 1;
  $('fields').disabled = !info?.can_configure || blocked;
  $('setup-control').hidden = !info?.can_authorize;
  set('setup-control', info?.live ? '修改扭矩和转速限值' : '设置真机控制');
  $('setup-control').disabled = blocked;
  const needPause = !info?.idle;
  $('prepare').hidden = !info?.live || (!needPause && !auto?.enabled);
  $('prepare').disabled = needPause ? !live || occupied || transferring : $('auto-disable').disabled;
  set('prepare', needPause ? '暂停调度' : '进入手动调试');
  if (pauseButton) {
    pauseButton.hidden = !info?.live || info.idle;
    pauseButton.disabled = !live || occupied || transferring;
  }
  $('inspect').disabled = !live || !state || blocked;
  $('halt').disabled = !info?.live;
  $('pickup-stop').disabled = !info?.live;
  $('task').disabled = blocked;
  $('switch').hidden = mode === 1;
  $('switch_io').hidden = !info?.live || mode !== 1;
  // The read-only preflight runs before the operator sees the confirmation.
  $('switch').disabled = !idle || mode !== 0;
  $('switch_io').disabled = !idle || mode !== 1;
  for (const id of /** @type {const} */ (['tighten', 'loosen', 'free', 'pickup'])) {
    $(id).disabled = !idle || mode !== 1;
    $(id).hidden = mode !== 1;
  }
  $('read').disabled = !info?.enabled || blocked || !group;
  $('configure').disabled = !idle || !edits || !snapshot;
  $('resetFault').disabled = !idle;
  $('factory').hidden = group?.id !== 'system' || !info?.can_authorize;
  $('factory').disabled = !idle || !info?.can_authorize;
  for (const field of $('values').querySelectorAll('[data-key]')) {
    if (!(field instanceof HTMLInputElement || field instanceof HTMLSelectElement)) continue;
    field.disabled = !live || blocked || !snapshot || field.dataset.locked === 'true';
  }
}
/** @param {Sample|null} sample */
function io(sample) {
  /** @type {[string, number|undefined, string[]][]} */
  const banks = [
    ['di',sample?.inputs,['拧紧','拧松','保留','自由转','任务 1','任务 2','任务 4','任务 8']],
    ['do',sample?.outputs,['运转','扭矩到达','系统故障','保留','浮锁','滑牙','保留','保留']],
  ];
  for (const [id,bits,names] of banks) {
    $(id).replaceChildren(...names.map((name,i) => {
      const el = document.createElement('span');
      const value = bits == null ? '—' : String((bits >> i) & 1);
      el.dataset.bit = value;
      el.textContent = (i+1) + ' ' + name + ' · ' + value;
      return el;
    }));
  }
  set('io-status', '累计完成 ' + (sample?.count ?? '—') + ' · 辅助输入 ' + (hex(sample?.aux) ?? '—') +
    ' · 控制方式 ' + (['I/O','RS485/232'][sample?.mode ?? -1] ?? '—'));
}
/** @param {Sample|null} sample */
function readings(sample) {
  io(sample);
  if (sample) showMode(sample.mode, sample.aux);
  const empty = sample?.count === 0 && sample.task?.elapsed === 0 && sample.task?.torque === 0 &&
    sample.task?.angle === 0 && sample.task?.code === 0;
  const result = empty ? null : sample?.task;
  set('torque', result?.torque.toFixed(3));
  set('angle', result?.angle.toFixed(1));
  set('elapsed', result?.elapsed);
  set('result', result?.result);
  set('rpm', sample?.rpm);
  set('fault', hex(sample?.fault));
  if (!sample || sample.errors?.length || (!result && !empty)) {
    badge('反馈未确认', 'error');
    set('feedback', sample?.errors?.join(' · ') || '等待驱动器反馈');
    return;
  }
  badge('在线', 'online');
  const running = sample.outputs == null ? '状态未知' : sample.outputs & 1 ? '运转中' : '已停止';
  set('feedback', (empty ? '尚无拧紧结果' : '最近一次拧紧' + (mode === 0 ? ' · 任务 ' + result?.number : '')) + '　' + running + '　' +
    (info?.recording || '等待采集') + '　采样于 ' + new Date(sample.sampled * 1000).toLocaleTimeString());
}
/** @param {Settings} next */
function renderSettings(next, keepDraft = false) {
  const changed = next.revision !== info?.revision;
  info = next;
  const auto = info.handshake;
  const phases = {off:'自动待命', waiting:'自动待命', sync:auto.req || auto.pickup_req ? '等待归零' : '正在核对', ready:'已就绪', running:'执行中',
    done:'等待应答', ack_timeout:'应答超时', fault:'需核对'};
  set('auto-state', auto.manual_debug ? '手动调试' : auto.stopped ? '已停止' : phases[auto.phase]);
  $('auto-state').dataset.state = ['fault','ack_timeout'].includes(auto.phase) ? 'error' : auto.enabled ? 'online' : '';
  /** @param {keyof typeof auto} name */
  const bit = name => auto[name] == null ? '—' : Number(auto[name]);
  set('auto-lines', 'BitOut32 REQ ' + bit('req') + '　BitIn32 BUSY ' + bit('busy') +
    '　BitIn33 DONE ' + bit('done') + '　BitIn34 OK ' + bit('ok'));
  set('pickup-lines', '取钉认帽　BitOut33 REQ ' + bit('pickup_req') + '　BitIn35 BUSY ' + bit('pickup_busy') +
    '　BitIn36 DONE ' + bit('pickup_done') + '　BitIn37 OK ' + bit('pickup_ok'));
  if ((auto.phase === 'fault' || auto.stopped || auto.enabled) && $('auto-report').dataset.state !== 'error') set('auto-report','');
  set('auto-note', auto.manual_debug ? '机器人握手已暂停。退出调试后按已保存参数自动核对，不会恢复任务调度。' :
    auto.stopped ? '已执行停止请求，请核对停机状态后重新启用握手。' :
    auto.phase !== 'off' ? auto.note :
    (!info.configured ? '请先保存电批连接。' : !info.live ? '请先授权真机控制。' :
      !info.robot_connected ? '请先连接机械臂。' : '请核对扭矩、角度、速度和机器人 I/O 映射。') +
    '默认自动握手，连接恢复后等待请求归零。');
  if (changed && !keepDraft) {
    const {pickup, entry, entry_enabled, torque, speed, angle, free_duration_ms} = info.defaults;
    const limits = info.limits;
    $('target').value = nm(limits && limits.minimum === limits.maximum ? limits.minimum : torque);
    $('speed').value = String(speed);
    $('target-angle').value = String(angle / 10);
    $('auto-timeout').value = String(auto.timeout_ms);
    $('auto-pickup').checked = Boolean(auto.pickup);
    $('pickup-speed').value = String(pickup.speed);
    $('pickup-limit').value = nm(pickup.limit);
    $('pickup-ms').value = String(pickup.duration_ms);
    $('entry-on').checked = entry_enabled;
    $('entry-speed').value = String(entry.speed);
    $('entry-angle').value = String(entry.angle / 10);
    $('entry-limit').value = nm(entry.limit);
    $('duration').value = String(free_duration_ms);
  }
  if (changed) {
    set('process','读取驱动器后显示第一步、贴合点和终拧参数。');
    set('auto-report','');
    set('actual','');
    showMode(undefined);
    state = owner = loaded = null;
    catalog = group = null;
    io(null);
    invalidate();
    if (!$('panel').hidden) loadCatalog();
    lastMetrics = 0;
    compareTargets();
    resetSettings();
    if (!info.configured) $('editor').open = true;
    $('disconnect').hidden = !info.enabled;
    $('reconnect').hidden = !info.configured;
    set('endpoint', info.configured
      ? info.config.host + ':' + info.config.port + ' · ' + info.config.unit + ' 号站'
      : '尚未配置 Modbus TCP 地址');
    for (const id of ['torque', 'angle', 'elapsed', 'result', 'rpm', 'fault']) set(id);
    set('feedback', '');
    set('state', '');
    set('reverse', '');
    badge(info.enabled ? '等待采样' : info.configured ? '已断开' : '未配置');
  }
  set('settings-access', !info.can_configure
    ? '此电脑没有连接设置权限。请在 Orin 本机或指定的配置电脑上修改 TCP 地址。'
    : !info.can_authorize && !info.live
      ? '此电脑可编辑和保存 TCP 连接。真机控制需另行授权。'
      : '输入电批或外部网关的 IPv4 地址，验证通过后保存。');
  if (queueNote) {
    queueNote.textContent = !info.enabled ? '请先验证并保存 TCP 连接。'
      : !info.live ? '当前连接仅供监控。请在已授权的操作电脑上开启真机控制。'
      : info.idle ? (auto.manual_debug ? '调度已暂停，当前无运行任务。退出调试后请在工作台核对队列。'
        : '调度已暂停。点击「进入手动调试」后，机器人握手将暂停。')
      : '动作前请暂停调度，等待当前任务结束。暂停调度不会停止正在运行的设备。';
  }
  if (auto.enabled) {
    set('access', '机器人握手使用已保存的参数。可先编辑草稿，' +
      (info.idle ? '进入手动调试后再保存或下发。' : '请先暂停调度，待任务结束后进入手动调试。'));
  } else if (!info.can_configure) {
    set('access', '当前电脑仅能查看反馈。请在已授权的操作电脑上设置和控制电批。');
  } else if (info.configured && !info.enabled) {
    set('access','连接已断开，采集暂停。点击重新连接，或验证并保存新配置。');
  } else if (!info.live) {
    set('access', info.can_authorize ? '真机控制尚未启用。点击「设置真机控制」，勾选允许控制，填写扭矩和转速限值后验证并保存。'
      : '只读监控。真机权限由服务端配置。');
  } else {
    const l = info.limits;
    const range = l.minimum === l.maximum
      ? '目标扭矩固定为 ' + nm(l.minimum) + ' N·m。' + (info.can_authorize ? '如需更改，请先修改限值并验证保存。' : '')
      : '目标扭矩 ' + nm(l.minimum) + '–' + nm(l.maximum) + ' N·m。';
    set('access', range + '转速上限 ' + l.rpm + ' rpm。' +
      (info.idle ? '切换方式或手动运行时自动核对驱动器，确认后才下发。'
        : '可以编辑并保存默认值。下发前请暂停调度，等待任务结束。'));
  }
}
/** @param {Control} s */
function renderControl(s) {
  if (s.revision !== state?.revision || (state?.busy && !s.busy)) {
    badge('等待采样');
    set('feedback', '正在刷新设备状态…');
    lastMetrics = 0;
  }
  state = s;
  fresh = true;
  if (!s.busy || s.revision !== owner) owner = null;
  const l = s.limits;
  $('target').min = nm(l.minimum);
  $('target').max = nm(l.maximum);
  $('speed').max = String(l.rpm);
  $('pickup-speed').min = String(-l.rpm);
  $('pickup-speed').max = String(l.rpm);
  $('pickup-limit').max = nm(l.maximum);
  $('entry-speed').max = String(l.rpm);
  $('entry-limit').max = nm(l.maximum);
  if (s.ready && s.task === task() && loaded !== s.revision) {
    if (s.mode === 1) {
      const entry = s.first_angle ? '入牙 ' + s.first_speed + ' rpm / ' + s.first_angle/10 + '°' : '入牙角度 0°，当前跳过';
      set('process', (s.tightening_type === 1 ? '扭矩模式' : '非三步扭矩模式') + ' · ' + entry +
        ' · 贴合 ' + nm(s.seat) + ' N·m · 终拧 ' + s.third_speed + ' rpm / ' + nm(s.finish) + ' N·m' +
        ' · 保持 ' + s.hold + ' ms · 最长 ' + s.duration + ' ms · 浮锁 ' + s.float_angle/10 + '° · 滑牙 ' + s.slip_angle/10 + '°');
    }
    loaded = s.revision;
  }
  if (s.mode != null && (s.ready || s.status === '已切换') && lastMetrics === 0) showMode(s.mode, s.aux);
  set('actual', s.ready && s.task === task() ? '驱动器读回 · ' + nm(s.torque) + ' N·m · ' + s.angle/10 + '° · ' + s.speed + ' rpm' : '');
  compareTargets();
  set('progress', (s.trace ? '追踪编号 ' + s.trace : '') + (s.start_ack_ms != null ? '　启动应答 ' + s.start_ack_ms + ' ms' : ''));
  const modeLabel = s.mode === 1 ? '通信控制 · ' : s.mode === 0 ? 'I/O 控制 · ' : '';
  set('state', modeLabel + s.status + ' · ' + s.note);
  if (s.status === '已切换') set('state', modeLabel + '已切换。下一次操作会自动读取驱动器。');
  if (s.ready && s.mode === 0 && info?.idle) {
    set('state', 'I/O 任务号用于查看和编辑配方，现场 DI5–DI8 选择运行任务。直接下发前请释放启动信号，切换为通信控制。');
  }
  if (mode === 0 && s.ready && s.task !== task()) set('state', '任务号已切换，请重新读取驱动器。');
  const reverse = (s.reverse_steps || []).map(([rpm,angle,limit,wait],i) =>
    '第 ' + (i + 1) + ' 步 ' + rpm + ' rpm / ' + angle/10 + '° / ' + nm(limit) + ' N·m / 等待 ' + wait + ' ms');
  set('reverse', s.task !== task() || !reverse.length || s.free_limit == null ? '' : '拧松 · ' + reverse.join('，') +
    '　自由运行 · ' + s.free_speed + ' rpm / ' + nm(s.free_limit) + ' N·m');
  if (s.busy) {
    badge('操作中');
    set('rpm', s.rpm);
    set('feedback', '调试期间暂停后台采样，上方保留最近一次拧紧结果。');
    lastMetrics = 0;
  }
  if (!s.ready && !s.busy && s.status === '已读取') {
    set('state', '读取已超过 60 秒，下一次操作会自动重读。');
  }
  if (s.uncertain) {
    badge('停止未确认', 'error');
    report(s.note);
  } else if (recovery && !s.busy && recovery.trace === s.trace && recovery.action === s.op) {
    report();
    recovery = null;
  }
  controls();
}

/** @param {number} delay */
function schedule(delay) {
  clearTimeout(timer);
  timer = setTimeout(poll, delay);
}
/** @param {number} id */
async function heartbeat(id) {
  const revision = owner;
  if (!state || !revision) return;
  const {op,trace} = state;
  // Only a pulse for this exact revision may be repeated. A late pulse cannot
  // revive the server's expired lease or start a different command.
  for (let attempt = 0; attempt < 2; attempt++) {
    if (id !== generation || revision !== owner || document.hidden) return;
    try {
      const next = await api('manual', {action:'pulse',revision}, 650, trace);
      if (id !== generation || revision !== owner || document.hidden) return;
      if (attempt && op && motion.includes(op)) diagnostic(op,'pulse_recovered',trace);
      renderControl(next);
      return;
    } catch (error) {
      if (!(error instanceof Error && 'transport' in error && error.transport) || attempt) throw error;
    }
  }
}
async function poll() {
  if (busy || document.hidden) return;
  const id = ++generation;
  try {
    if (owner) {
      await heartbeat(id);
      return;
    }
    const next = await api('status');
    if (id !== generation) return;
    renderSettings(next);
    fresh = true;
    if (next.live) renderControl(next.control);
    if (!reading && next.enabled && !state?.busy && !state?.uncertain && Date.now() - lastMetrics >= 1900) {
      lastMetrics = Date.now();
      const sample = await api('metrics', undefined, 6500);
      if (id === generation && sample.revision === next.revision) readings(sample);
    }
  } catch (e) {
    if (id !== generation) return;
    fresh = false;
    const lost = owner || (state?.busy && state.op !== 'inspect');
    owner = null;
    readings(null);
    set('feedback', e instanceof Error ? e.message : String(e));
    if (lost && state) {
      if (!recovery && state.op && motion.includes(state.op)) diagnostic(state.op,'pulse_lost',state.trace);
      recovery = {trace:state.trace,action:state.op};
      report('动作状态暂未确认，已停止发送心跳。请立即现场核对，未停转请使用独立急停。');
      try {
        const latest = await api('manual/state',undefined,1200);
        if (id === generation) renderControl(latest);
      } catch { /* Keep the warning until an authoritative state is available. */ }
    }
  } finally {
    if (id === generation) {
      controls();
      schedule(owner ? 220 : state?.busy ? 300 : info?.live ? 850 : 2200);
    }
  }
}
/** @param {ToolPath} path @param {Command} body @param {string} [trace] */
async function send(path, body, trace) {
  const id = ++generation;
  clearTimeout(timer);
  busy = true;
  recovery = null;
  if (body.action === 'stop') owner = null;
  controls();
  report();
  try {
    if (path !== 'manual') {
      const result = await api(path, body, 14000, trace);
      if (id !== generation) return;
      // Only our own limit edits and entry into manual mode may carry a draft
      // across revisions. Reload saved values on external changes or rebinds.
      const keepDraft = info?.live && result.live && endpointKeys.every(k => info?.config[k] === result.config[k])
        && (path === 'connection' || (path === 'handshake' && body.action === 'disable'));
      renderSettings(result, keepDraft);
      if (result.live) renderControl(result.control);
      if (path === 'handshake') {
        set('auto-report', body.action === 'save' ? '默认值已保存到配置文件，重启后继续使用。' : '');
        $('auto-report').dataset.state = 'online';
      } else {
        set('save-result', path === 'disconnect' ? '已断开连接，已保留配置和历史。' : '已验证并保存，重启后继续使用。');
        $('save-result').dataset.state = 'online';
      }
    } else {
      const result = await api(path, body, 3500, trace);
      if (id !== generation) return;
      if (body.action && writes.includes(body.action)) {
        if (result.busy && !document.hidden && (!trace || result.trace === trace) && body.action === result.op) owner = result.revision;
        invalidate('已提交指令，请核对执行状态并重新读取参数。');
      }
      renderControl(result);
    }
  } catch (error) {
    const e = error instanceof Error ? error : Error(String(error));
    const transport = 'transport' in e && e.transport;
    diagnostic(body.action, 'timeout' in e && e.timeout ? 'request_timeout' : 'request_failed', trace);
    if (id !== generation) return;
    fresh = false;
    owner = null;
    if (path !== 'manual') {
      const target = path === 'handshake' ? 'auto-report' : 'save-result';
      set(target, e.message);
      $(target).dataset.state = 'error';
    } else if (transport && body.action === 'stop') {
      report('停止请求未收到应答。请立即现场核对，未停转请使用独立急停。');
    } else if (transport && body.action && writes.includes(body.action)) {
      recovery = {trace,action:body.action};
      report(e.message + '，正在只读核对本次请求。请先确认停机，勿重复启动。');
      try {
        const latest = await api('manual/state',undefined,1500);
        if (id !== generation) return;
        renderControl(latest);
        if (!latest.uncertain && (latest.trace !== trace || latest.op !== body.action)) {
          report('未查到本次指令受理记录。请核对现场和驱动器状态，系统未重发指令。');
        }
      } catch { /* No command retry and no new heartbeat on ambiguous receipt. */ }
    } else {
      report(e.message);
    }
  } finally {
    if (id === generation) {
      busy = false;
      controls();
      schedule(0);
    }
  }
}
/** @param {ToolPath} path @param {Command} body @param {string} summary @param {string} [trace] */
function confirmAction(path, body, summary, trace) {
  confirmation = {path, body, trace};
  const setup = path === 'connection';
  set('question', setup ? '确认电批设置' : '确认真机操作');
  set('summary', trace ? summary + '\n追踪编号 ' + trace : summary);
  set('warning', setup
    ? '请核对站号和工具限值，确认外部设备不会自动重发写指令。保存只会试读寄存器，不启动电批。'
    : '请确认危险区域无人，其他控制端已隔离，配方正确且独立急停可用。');
  set('execute', setup ? '确认保存' : '确认执行');
  $('danger').hidden = body.action !== 'factory';
  $('proof').value = '';
  $('execute').disabled = body.action === 'factory';
  $('confirmBox').showModal();
  diagnostic(body.action, 'dialog', trace);
}
/** @param {boolean} manual */
async function changeDebugMode(manual) {
  if (busy || !info?.live || !fresh || (manual ? $('auto-disable') : $('auto-return')).disabled) return false;
  if (!confirm(manual ? '进入手动调试将暂停机器人拧紧和取钉握手。请确认机器人已停稳且没有待处理的电批请求。'
    : '退出调试将按已保存的通信参数恢复自动握手，未保存的修改不会生效。请确认现场已停稳，两路请求已归零。')) return false;
  await send('handshake', {action:manual ? 'disable' : 'auto', revision:info.revision,
    timeout_ms:info.handshake.timeout_ms, robot_revision:info.robot_revision, confirmed:true});
  return info.handshake.manual_debug === manual;
}
$('auto-disable').onclick = () => changeDebugMode(true);
$('auto-return').onclick = () => changeDebugMode(false);
if (debugMode) debugMode.onclick = () => changeDebugMode(!info?.handshake.manual_debug);
if (returnLink) returnLink.onclick = async event => {
  if (!info?.handshake.manual_debug || event.metaKey || event.ctrlKey) return;
  event.preventDefault();
  if (await changeDebugMode(false)) location.assign('/tasks#e350');
};
$('debug-link').onclick = async event => {
  if (!info?.live || info.handshake.manual_debug || !info.idle || event.metaKey || event.ctrlKey) return;
  event.preventDefault();
  if (await changeDebugMode(true)) location.assign('/e350/manual');
};
for (const action of ['save','enable']) {
  $('auto-' + action).onclick = () => {
    if (!info || !$('parameters').reportValidity() || !$('auto-timeout').reportValidity() ||
        !$('entry-form').reportValidity() || !$('duration').reportValidity() || !validatePickup()) return;
    const body = {action, ...targets(), cap_steps:true, timeout_ms:Number($('auto-timeout').value),
      pickup:pickupSettings(), pickup_enabled:$('auto-pickup').checked,
      manual_entry:$('entry-on').checked ? entrySettings() : null, free_duration_ms:Number($('duration').value),
      robot_revision:info.robot_revision, revision:info.revision};
    if (body.manual_entry && !validEntry(body, body.manual_entry)) return;
    const entry = body.manual_entry;
    const summary = '保存默认值到配置文件\n' + describe(body) +
      '\n手动入牙 · ' + (entry ? entry.speed + ' rpm · ' + entry.angle/10 + '° · ' + nm(entry.limit) + ' N·m' : '沿用驱动器') +
      '\n认帽 · ' + body.pickup.speed + ' rpm · ' + nm(body.pickup.limit) + ' N·m · ' + body.pickup.duration_ms +
      ' ms\n自由运行 · ' + body.free_duration_ms + ' ms\n机器人认帽 · ' + (body.pickup_enabled ? '启用' : '关闭');
    if (action === 'enable') {
      confirmAction('handshake', {...body, confirmed:true}, $('endpoint').textContent + '\n' + summary +
        ' · 超时 ' + body.timeout_ms + ' ms。第一步、第三步超过设定转速时会降至 ' + body.speed +
        ' rpm。请确认 BitOut32、BitIn32–34 映射和通信参数。新的请求会启动电批。' +
        (body.pickup_enabled ? '\n请核对 BitOut33 和 BitIn35–37。保持请求转动，撤销即停。' : ''));
    } else if (confirm(summary + '\n拧紧目标与机器人共用。执行时第一、三步超出设定转速将自动降速。'
      + (info.handshake.manual_debug ? '退出调试后使用新参数。' : '保存后将自动核对握手。'))) {
      send('handshake', body);
    }
  };
}
$('settings').onsubmit = (event) => {
  event.preventDefault();
  if (!info) return;
  /** @type {ConnectionBody} */
  const body = {revision: info.revision, host: $('host').value.trim(), port: Number($('port').value), unit: Number($('unit').value)};
  for (const key of timing) body[key] = Number($(key).value);
  const changed = endpointKeys.some(key => body[key] !== info?.config[key]);
  const endpoint = body.host + ':' + body.port + ' · ' + body.unit + ' 号站';
  if (info.can_authorize && $('manual').checked) {
    if (info.limits && changed) {
      set('save-result', '请先取消真机控制并保存新地址，再为新设备设置限值。');
      $('save-result').dataset.state = 'error';
      return;
    }
    body.control = {manual: true, torque_min_nm: $('min').value, torque_max_nm: $('max').value,
      max_rpm: Number($('max-rpm').value), confirmed: true};
    confirmAction('connection', body, endpoint + ' · 启用控制 · ' + body.control.torque_min_nm + '–' +
      body.control.torque_max_nm + ' N·m · 最高 ' + body.control.max_rpm + ' rpm');
  } else {
    if (info.can_authorize) body.control = {manual: false};
    if ((info.can_authorize && info.limits) || (changed && info.configured)) {
      confirmAction('connection', body, endpoint + ' · 保存为只读连接，更换设备将重置采集站号。');
    } else send('connection', body);
  }
};
$('disconnect').onclick = () => {
  if (info && confirm('确认断开电批？后台采集将暂停，断开期间的结果可能缺失。')) send('disconnect', {revision:info.revision});
};
$('reconnect').onclick = () => info && send('connection',{...info.config,revision:info.revision});
$('setup-control').onclick = () => {
  $('editor').open = true;
  const field = !info?.configured ? $('host') : $('manual').checked ? $('min') : $('manual');
  field.scrollIntoView({block: 'center'});
  field.focus();
};
async function pauseQueue() {
  if (!info?.live || !confirm('确认暂停 MDDriver 任务调度？当前任务会继续运行，等待任务将保留。')) return;
  if (pauseButton) pauseButton.disabled = true;
  $('prepare').disabled = true;
  try {
    const response = await fetch('/api/tasks/pause', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}', signal: AbortSignal.timeout(4000),
    });
    if (!response.ok) throw Error();
    const queue = await response.json();
    if (!queue.paused) throw Error();
    report(queue.active ? '调度已暂停，等待当前任务结束。' : '');
    schedule(0);
  } catch {
    report('未确认调度暂停，请检查任务队列。');
  }
}
if (pauseButton) pauseButton.onclick = pauseQueue;
$('prepare').onclick = () => info?.idle ? changeDebugMode(true) : pauseQueue();
$('parameters').onsubmit = event => event.preventDefault();
$('entry-form').onsubmit = event => event.preventDefault();
$('entry-on').onchange = () => { compareTargets(); controls(); };
$('parameters').oninput = compareTargets;
$('use-current').onclick = async () => {
  if (!await checkAction('tighten') || !inspected('tighten') || !state?.ready || document.hidden) return;
  $('target').value = nm(state.torque);
  $('target-angle').value = String(state.angle/10);
  $('speed').value = String(state.speed);
  $('entry-on').checked = false;
  compareTargets();
  controls();
};
$('pickup-settings').onsubmit = event => event.preventDefault();
$('inspect').onclick = () => state && send('manual', {action:'inspect', ...(mode === 0 ? {task:task()} : {current:true}), revision:state.revision});
$('halt').onclick = () => send('manual', {action: 'stop'});
$('pickup-stop').onclick = $('halt').onclick;

/** @param {string} action */
function inspected(action) {
  return state?.ready && state.mode === mode && mode === (action === 'switch' ? 0 : 1) &&
    (action === 'switch' || action === 'switch_io' || (state.current && state.task === task()));
}

/** @param {string} action @param {string} [trace] */
async function checkAction(action, trace) {
  if (!state || !info) return false;
  if (inspected(action)) return true;
  const id = ++generation;
  const connection = info.revision;
  clearTimeout(timer);
  busy = true;
  controls();
  report();
  set('state', '正在核对控制方式、参数和停机状态，尚未下发…');
  try {
    const read = await api('manual', {action:'inspect', current:true, revision:state.revision}, 3000, trace);
    const deadline = Date.now() + 15000;
    while (id === generation && !document.hidden) {
      const next = await api('status');
      if (id !== generation || document.hidden) return false;
      const s = next.control;
      if (next.revision !== connection || !next.live || s?.revision !== read.revision ||
          s.op !== 'inspect' || !next.idle || next.handshake.enabled) {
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
      await new Promise(resolve => setTimeout(resolve, 150));
    }
  } catch (error) {
    if (id === generation) report(error instanceof Error ? error.message : String(error));
  } finally {
    if (id === generation) {
      busy = false;
      controls();
      schedule(0);
    }
  }
  return false;
}

for (const action of motion) {
  const button = buttons(action);
  button.onclick = async () => {
    if (action === 'tighten' && (!$('parameters').reportValidity() || !$('entry-form').reportValidity())) return;
    if (action === 'pickup' && !validatePickup()) return;
    if (action === 'free' && !$('duration').reportValidity()) return;
    const trace = Array.from(crypto.getRandomValues(new Uint8Array(8)), n => n.toString(16).padStart(2, '0')).join('');
    if (!await checkAction(action, trace) || !state?.ready || button.disabled || document.hidden) return;
    /** @type {MotionBody} */
    const body = {action, revision: state.revision};
    let detail = '从 I/O 切换为通信控制（RS485/232）。请确认外部启动信号已释放。本操作不会下发拧紧指令。';
    if (['loosen','free'].includes(action)) body.task = task();
    if (action === 'switch_io') {
      body.confirm = 'IO';
      detail = '切换为 I/O 控制，请先断开外部启动信号';
    }
    if (action === 'free') {
      body.duration_ms = Number($('duration').value);
      detail = '自由运行 ' + body.duration_ms + ' ms · ' + state.free_speed + ' rpm · 限制 ' + nm(state.free_limit) + ' N·m';
    }
    if (action === 'pickup') {
      const pickup = pickupSettings();
      Object.assign(body, pickup, {current:true});
      detail = pickupSummary(pickup) + '\n手动到时停止，不执行拧紧。';
    }
    if (action === 'tighten') {
      if (state.mode !== 1 || state.tightening_type !== 1) return report('当前驱动器没有处于三步扭矩模式，未启动。');
      const target = targets();
      Object.assign(body, target, {current:true, cap_steps:true});
      let entryNote = '沿用当前第一步，入牙角度 ' + state.first_angle/10 + '°。';
      if ($('entry-on').checked) {
        body.entry = entrySettings();
        const entry = body.entry;
        if (!validEntry(target, entry)) return;
        entryNote = '写入第一步并保留 · ' + entry.speed + ' rpm / ' + entry.angle/10 + '° / 上限 ' + nm(entry.limit) + ' N·m。';
      }
      detail = '驱动器当前 · ' + describe(state) + '\n通信下发并拧紧 · ' + describe(target) +
        '\n' + entryNote + '\n' + speedSummary(target.speed,body.entry) +
        '\n写入变化值并核对后立即启动。此操作不包含认帽。';
    } else if (action === 'loosen') detail = $('reverse').textContent ?? '';
    confirmAction('manual', body, state.limits.device + ' · ' + state.limits.unit + ' 号站 · ' + detail, trace);
  };
}
$('confirmBox').oncancel = () => diagnostic(confirmation?.body.action, 'cancelled', confirmation?.trace);
$('cancel').onclick = () => {
  diagnostic(confirmation?.body.action, 'cancelled', confirmation?.trace);
  $('confirmBox').close();
};
$('execute').onclick = () => {
  if (!confirmation || !info) return;
  const {path, body, trace} = confirmation;
  if (body.action === 'factory' && $('proof').value !== 'RESTORE FACTORY') return;
  $('confirmBox').close();
  if (body.revision !== (path === 'manual' ? state?.revision : info.revision) ||
      (body.action && motion.includes(body.action) && !inspected(body.action)) ||
      (path === 'manual' && (!body.action || buttons(body.action).disabled)) ||
      (path === 'handshake' && (body.robot_revision !== info.robot_revision || $('auto-enable').disabled))) {
    diagnostic(body.action, 'expired', trace);
    report('状态已变化，请重新读取后再操作。');
    return;
  }
  send(path, body, trace);
  diagnostic(body.action, 'confirmed', trace);
};
function leave() {
  if (!owner) return;
  owner = null;
  fetch('/e350/api/manual', {
    method: 'POST', headers: {'X-E350-Action': '1', 'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'stop'}), keepalive: true,
  }).catch(() => {});
}
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !$('confirmBox').open && state?.busy) $('halt').click();
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) leave();
  else schedule(0);
});
window.addEventListener('pagehide', leave);

$('proof').oninput = () => { $('execute').disabled = $('proof').value !== 'RESTORE FACTORY'; };
$('resetFault').onclick = () => state && confirmAction('manual',
  {action: 'reset', confirm: 'RESET', revision: state.revision}, $('endpoint').textContent + ' · 复位故障。请先排除故障原因。');
$('factory').onclick = () => state && confirmAction('manual',
  {action: 'factory', confirm: 'RESTORE FACTORY', revision: state.revision},
  $('endpoint').textContent + ' · 恢复出厂设置会清除驱动器配置，可能导致通信中断。请先备份配方。');

const hints = {
  basic: '浮锁和滑牙判定为 0 时关闭该项。基本参数变化可能重算三步参数，写入后请复读。',
  steps: '第二步速度与基本参数共用。贴合点扭矩须为目标扭矩的 10%–100%。',
  reverse: '第二步角度为 0 时仅执行第一步。当前调试要求有效步骤使用负转速。',
  free: '速度正负表示转向，执行时受工作台时长和心跳限制。',
  calibration: '作用于整个驱动器。偏置限制为所选任务目标扭矩的 ±20%。请使用已校准的扭矩测量仪器。',
  home: '启用前请确认回归路径及方向。开关、速度、偏移和延时为驱动器全局参数。',
  system: '仅设置电批一侧的通信参数。修改站号或波特率后需断电重启驱动器，并同步调整外部设备和 TCP 连接。',
};
/** @param {string} message */
function paramNote(message, error = false) {
  set('param-note', message);
  $('param-note').dataset.state = error ? 'error' : '';
}
function invalidate(message = '') {
  readId++;
  reading = edits = false;
  snapshot = null;
  $('values').replaceChildren();
  paramNote(message);
  if (group) showGroup();
}
/** @param {number} value @param {Field} f */
function scaled(value, f) {
  return (value / (10 ** f.digits)).toFixed(f.digits);
}
function showGroup() {
  if (!group || !catalog) return;
  set('panel-title', (group.global ? '全局' : mode === 0 ? '任务 ' + task() : '当前通信参数') + ' · ' + group.title);
  set('help', hints[group.id]);
  for (const b of $('groups').children) b.setAttribute('aria-pressed', String(b.getAttribute('data-id') === group.id));
  $('values').replaceChildren();
  for (const f of group.fields) {
    const value = snapshot?.values[f.key];
    const label = document.createElement('label');
    label.append(f.label + (f.unit ? ' · ' + f.unit : ''));
    const choices = f.unit === 'bps' ? catalog.baud : f.key === 'enabled' ? ['关闭','开启']
      : ['mode','mode_config'].includes(f.key) ? ['I/O','RS485/232'] : null;
    const el = choices ? document.createElement('select') : document.createElement('input');
    if (el instanceof HTMLSelectElement && choices) {
      el.add(new Option('—',''));
      choices.forEach((v,i) => el.add(new Option(String(v), String(i))));
      if (value != null && choices[value] == null) el.add(new Option('原始值 ' + hex(value),String(value)));
    } else if (el instanceof HTMLInputElement) {
      el.type = 'number';
      el.step = String(10 ** -f.digits);
      el.min = scaled(f.low,f);
      el.max = scaled(f.high,f);
      el.placeholder = '—';
    }
    el.dataset.key = f.key;
    el.dataset.locked = String(f.readonly || value == null || (choices && choices[value] == null));
    el.value = value == null ? '' : scaled(value,f);
    el.oninput = () => {
      el.dataset.edited = String(value == null || el.value === '' || Number(el.value) !== value / (10 ** f.digits));
      edits = Boolean($('values').querySelector('[data-edited="true"]'));
      controls();
    };
    const note = document.createElement('small');
    note.textContent = hex(f.register + (group.global ? 0 : task()*100)) + (f.words === 2 ? ' · 32 位整组读写' : '') +
      (['torque','speed','first_speed','angle','duration'].includes(f.key) ? ' · 不能为零' : '') +
      (f.readonly ? ' · 只读' : '') + (snapshot?.errors[f.key] ? ' · ' + snapshot.errors[f.key] : '');
    label.append(el,note);
    $('values').append(label);
  }
  controls();
}
async function loadCatalog() {
  const revision = info?.revision;
  try {
    const result = await api('parameters');
    if (revision !== info?.revision) return;
    catalog = result;
    $('groups').replaceChildren();
    for (const item of catalog.groups) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = item.title;
      button.className = 'button refresh-button';
      button.dataset.id = item.id;
      button.onclick = () => {
        if (item === group || (edits && !confirm('切换分组将放弃未写入的修改，是否继续？'))) return;
        group = item;
        invalidate('请先读取本组。');
      };
      $('groups').append(button);
    }
    group = result.groups[0];
    invalidate(info?.enabled ? '请先读取本组。' : '请先建立 TCP 连接。');
  } catch (err) { paramNote(err instanceof Error ? err.message : String(err),true); }
}
$('open').onclick = () => {
  $('panel').hidden = false;
  if (!group) loadCatalog();
  $('panel').scrollIntoView({block:'nearest'});
};
$('close').onclick = () => { $('panel').hidden = true; };
$('task').onchange = () => {
  loaded = null;
  invalidate('任务号已切换，请重新读取。');
  if (state) renderControl(state);
};
$('read').onclick = async () => {
  if (!group || !info) return;
  if (edits && !confirm('读取将放弃未写入的修改，是否继续？')) return;
  const id = ++readId;
  reading = true;
  controls();
  paramNote('正在读取驱动器…');
  try {
    const result = await api(`parameters?group=${group.id}&task=${task()}`,undefined,25000);
    if (id !== readId) return;
    if (result.revision !== info.revision) throw Error('连接设置已变化。');
    snapshot = result;
    edits = false;
    const failed = Object.keys(result.errors).length;
    paramNote(failed ? failed + ' 项未能读取，已禁用。' : '读取完成。仅写入已修改项。', Boolean(failed));
    showGroup();
  } catch (err) {
    if (id === readId) { invalidate(); paramNote(err instanceof Error ? err.message : String(err),true); }
  } finally {
    if (id === readId) { reading = false; controls(); }
  }
};
$('recipe').noValidate = true;
$('recipe').onsubmit = event => {
  event.preventDefault();
  if ($('configure').disabled || !group || !catalog || !snapshot || !state) return;
  /** @type {Record<string,number>} */
  const before = {};
  /** @type {Record<string,number>} */
  const values = {};
  const changes = [];
  for (const el of $('values').querySelectorAll('[data-edited="true"]')) {
    if (!(el instanceof HTMLInputElement || el instanceof HTMLSelectElement)) return;
    const f = group.fields.find(x => x.key === el.dataset.key);
    if (!f) return;
    if (el.disabled || el.value === '' || !el.reportValidity() ||
        (['first_speed','speed'].includes(f.key) && Number(el.value) === 0)) {
      paramNote('请核对 ' + f.label + ' 的范围和小数位。',true);
      return;
    }
    before[f.key] = snapshot.values[f.key];
    values[f.key] = Math.round(Number(el.value) * (10 ** f.digits));
    /** @param {number} v */
    const show = v => f.unit === 'bps' ? catalog?.baud[v] : scaled(v,f);
    changes.push(f.label + '　' + show(before[f.key]) + ' → ' + show(values[f.key]) + ' ' + f.unit);
  }
  confirmAction('manual', {action:'configure',group:group.id,task:task(),before,values,confirmed:true,revision:state.revision},
    [$('endpoint').textContent, $('panel-title').textContent, ...changes, hints[group.id]].join('\n'));
};
document.getElementById('refresh-feedback')?.addEventListener('click', () => schedule(0));
poll();
