'use strict';

const $ = (id) => document.getElementById(id);
const setText = (node, text) => { const el = typeof node === 'string' ? $(node) : node, t = String(text ?? ''); if (el && el.textContent !== t) el.textContent = t; };
const el = (tag, props = {}, ...kids) => { const n = Object.assign(document.createElement(tag), props); for (const k of kids) if (k != null) n.append(k); return n; };
const setMsg = (id, msg, state = '') => { const f = $(id); setText(f, msg); if (state) f.dataset.state = state; else delete f.dataset.state; f.hidden = !msg; };
const isValidIPv4 = (h) => { const p = h.split('.'); return p.length === 4 && p.every((s) => /^(?:0|[1-9]\d{0,2})$/.test(s) && Number(s) <= 255); };
const hexWord = (w) => `0x${w.toString(16).toUpperCase().padStart(4, '0')}`;
const nowClock = (sec) => (Number.isFinite(sec) ? new Date(sec * 1000) : new Date()).toLocaleTimeString('zh-CN', { hour12: false });

async function requestJSON(path, body) {
  const res = await fetch(path, body === undefined ? { cache: 'no-store' }
    : { method: 'POST', cache: 'no-store', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const payload = await res.json();
  if (!payload || typeof payload !== 'object') throw new Error('服务返回了无效响应。');
  return payload;
}

function createPoller(task, onDone) {
  let timer = null, inflight = null;
  return {
    get inflight() { return inflight; },
    schedule(enabled) {
      if (!enabled) { clearTimeout(timer); timer = null; }
      else if (timer === null && inflight === null) {
        timer = setTimeout(() => {
          timer = null;
          if (!document.hidden) inflight = task().finally(() => { inflight = null; onDone(); });
        }, 1000);
      }
    },
  };
}

function showFieldError(msgId, input, message, disclosures = []) {
  for (const id of disclosures) if ($(id)) $(id).open = true;
  setMsg(msgId, message, 'error');
  input.setAttribute('aria-invalid', 'true');
  input.focus();
}

// ==================== Robot (Modbus TCP v2.0) ====================

const routeItemsList = $('route-items-list'), addRouteButton = $('add-route-button');
const confirmation = $('confirmed'), startButton = $('start-button'), exclusiveWord = $('exclusive-control-word');
const manualWriteType = $('manual-write-type'), manualWriteAddress = $('manual-write-address');
const manualWriteValue = $('manual-write-value'), manualWriteBool = $('manual-write-bool'), manualWriteButton = $('manual-write-button');
const refreshButton = $('refresh-button'), disconnectButton = $('disconnect-button'), autoRefresh = $('auto-refresh');
const statusMessage = $('status-message'), connectButton = $('connect-button'), saveSettingsButton = $('save-settings-button');

const connectionFields = { host: $('robot-ip'), port: $('robot-port'), unit_id: $('robot-unit'), plan_id: $('robot-plan'), route_index: $('robot-route-index') };
const tcpInputs = [connectionFields.host, connectionFields.port];
const settingsNumbers = ['unit_id', 'plan_id', 'route_index'];
const ioFields = {
  inputs: { start: $('io-start'), allow_move: $('io-allow-move'), validate: $('io-validate'), motor_on: $('io-motor-on'), clear_error: $('io-clear-error') },
  outputs: { safety_ok: $('io-safety-ok'), remote: $('io-remote'), request: $('io-request'), running: $('io-running'), paused: $('io-paused'), fault: $('io-fault'), motor: $('io-motor') },
};
const settingsInputs = [exclusiveWord, connectionFields.unit_id, connectionFields.plan_id, connectionFields.route_index, ...Object.values(ioFields.inputs), ...Object.values(ioFields.outputs)];

const statusFields = {
  remote: [['已启用', 'positive'], ['未启用', 'attention']], safety_ok: [['已解除', 'positive'], ['未解除', 'negative']],
  motor: [['已打开', 'positive'], ['已关闭', 'neutral']], request: [['有效', 'attention'], ['未激活', 'neutral']],
  running: [['运行中', 'positive'], ['未运行', 'neutral']], paused: [['已暂停', 'attention'], ['未暂停', 'neutral']],
  fault: [['有故障', 'negative'], ['无故障', 'positive']],
};
const stepLabels = { ok: '已完成', error: '失败', pending: '未执行' };
const inputLabels = { clear_error: '清错', motor_on: '电机使能', validate: '确认方案', allow_move: '允许运动', start: '启动' };

let config = null, busy = null, unknownOutcome = false, staleConnectionMessage = '';
let lastFeedback = null, lastFeedbackTime = '', feedbackCurrent = false;
let activeTab = 'robot', nextRouteRowId = 1;
let routeItems = [{ id: 0, primary: true, type: 'int', index: 3, value: '' }];
const manualWriteHistory = [];

const ioMetaForType = (t) => (t === 'bool' ? { label: 'BitIn 编号', prefix: 'BitIn', max: 255 } : t === 'float' ? { label: 'FloatIn 编号', prefix: 'FloatIn', max: 31 } : { label: 'IntIn 编号', prefix: 'IntIn', max: 15 });
const ioIndexToAddress = (t, i) => (t === 'bool' ? 64 + i : (t === 'float' ? 52 : 20) + 2 * i);
const configuredHandshakeBits = () => new Set((config?.inputs ? Object.values(config.inputs) : [0, 2, 3, 4, 6]).filter(Number.isInteger));

function describeWriteIndex(type, index, { isStartRoute = false } = {}) {
  const meta = ioMetaForType(type);
  if (!Number.isInteger(index) || index < 0 || index > meta.max) return `请输入 0–${meta.max} 的 ${type} 编号（${meta.prefix}0–${meta.max}）。`;
  const addr = ioIndexToAddress(type, index);
  if (type === 'bool') {
    const base = `bool ${index}（mTBitIn${index}）→ FC05 · 线圈 ${addr}（HR[${4 + Math.floor(index / 16)}] bit ${index % 16}）`;
    return isStartRoute && configuredHandshakeBits().has(index) ? `${base} · 与启动握手控制位冲突` : base;
  }
  if (type === 'int') {
    const base = `int ${index}（mTIntIn${index}）→ FC10 · HR ${addr}–${addr + 1}（int32 低字在前）`;
    return isStartRoute && index === 0 ? `${base} · IntIn0 为工程 ID，不可占用` : base;
  }
  return `float ${index}（mTFloatIn${index}）→ FC10 · HR ${addr}–${addr + 1}（float32 低字在前）`;
}

function defaultIndexForType(type) {
  const used = new Set(routeItems.filter((x) => x.type === type).map((x) => Number(x.index)));
  if (type === 'int') {
    const start = Number.isInteger(config?.route_index) ? config.route_index : 3;
    for (let i = start; i <= 15; i++) if (!used.has(i)) return i;
    for (let i = 1; i <= 15; i++) if (!used.has(i)) return i;
    return 1;
  }
  if (type === 'float') { for (let i = 0; i <= 31; i++) if (!used.has(i)) return i; return 0; }
  const reserved = configuredHandshakeBits();
  for (let i = 1; i <= 255; i++) if (!used.has(i) && !reserved.has(i)) return i;
  return 1;
}

function syncRouteItemsDisabled() {
  const disabled = Boolean(staleConnectionMessage || unknownOutcome) || busy !== null;
  addRouteButton.disabled = disabled || routeItems.length >= 32;
  for (const ctrl of routeItemsList.querySelectorAll('input, select')) ctrl.disabled = disabled;
  for (const btn of routeItemsList.querySelectorAll('.route-remove-button')) btn.disabled = disabled || routeItems.length <= 1;
}

function renderRouteItems() {
  const disabled = Boolean(staleConnectionMessage || unknownOutcome) || busy !== null;
  addRouteButton.disabled = disabled || routeItems.length >= 32;
  routeItemsList.replaceChildren(...routeItems.map((item, idx) => {
    const meta = ioMetaForType(item.type);
    const typeId = `route-type-${item.id}`, addrId = `route-idx-${item.id}`, valId = `route-val-${item.id}`;
    const typeSelect = el('select', { id: typeId, disabled }, ...['int', 'bool', 'float'].map((v) => new Option(v, v, false, item.type === v)));
    const addrInput = el('input', { id: addrId, type: 'number', min: '0', max: String(meta.max), step: '1', required: true, autocomplete: 'off', value: item.index === '' ? '' : String(item.index), disabled });
    const valControl = item.type === 'bool'
      ? el('select', { id: valId, disabled }, new Option('True (1)', 'true', false, Boolean(item.value)), new Option('False (0)', 'false', false, !item.value))
      : el('input', { id: valId, type: 'number', step: item.type === 'int' ? '1' : 'any', required: true, autocomplete: 'off', placeholder: item.type === 'int' ? '输入整数' : '输入浮点数', value: item.value === '' ? '' : String(item.value), disabled });
    const removeBtn = el('button', { type: 'button', className: 'route-remove-button', textContent: '×', title: '移除该路由项', disabled: disabled || routeItems.length <= 1 });
    const hint = el('span', { className: 'route-item-hint', textContent: describeWriteIndex(item.type, Number(item.index), { isStartRoute: true }) });

    typeSelect.addEventListener('change', () => {
      Object.assign(item, { type: typeSelect.value, primary: false, index: defaultIndexForType(typeSelect.value), value: typeSelect.value === 'bool' ? true : '' });
      setMsg('route-error', ''); renderRouteItems();
    });
    addrInput.addEventListener('input', () => {
      item.primary = false; item.index = addrInput.value === '' ? '' : addrInput.valueAsNumber;
      setText(hint, describeWriteIndex(item.type, addrInput.valueAsNumber, { isStartRoute: true })); setMsg('route-error', '');
    });
    valControl.addEventListener(item.type === 'bool' ? 'change' : 'input', () => {
      item.value = item.type === 'bool' ? valControl.value === 'true' : valControl.value; setMsg('route-error', '');
    });
    removeBtn.addEventListener('click', () => {
      if (routeItems.length > 1) { routeItems = routeItems.filter((x) => x.id !== item.id); setMsg('route-error', ''); renderRouteItems(); }
    });
    return el('div', { className: 'route-item' },
      el('div', { className: 'route-item-row' },
        el('div', { className: 'field' }, el('label', { htmlFor: typeId, textContent: idx === 0 ? '类型（主路由）' : `类型 #${idx + 1}` }), typeSelect),
        el('div', { className: 'field' }, el('label', { htmlFor: addrId, textContent: meta.label }), addrInput),
        el('div', { className: 'field' }, el('label', { htmlFor: valId, textContent: '路由值' }), valControl),
        removeBtn), hint);
  }));
}

function parseWritePayload(type, rawIndex, rawValue, boolValue) {
  const meta = ioMetaForType(type);
  if (!/^\d+$/.test(String(rawIndex).trim())) return { error: `请输入 0–${meta.max} 的 ${type} 编号（${meta.prefix}0–${meta.max}）。` };
  const index = Number(rawIndex);
  if (!Number.isInteger(index) || index < 0 || index > meta.max) return { error: `${type} 编号（${meta.prefix}）必须在 0–${meta.max} 之间。` };
  if (type === 'bool') return { item: { type: 'bool', index, value: Boolean(boolValue) } };
  const text = String(rawValue ?? '').trim(), num = Number(text);
  if (type === 'int') {
    if (!/^-?\d+$/.test(text) || !Number.isInteger(num) || num < -2147483648 || num > 2147483647) return { error: 'int 值必须是 −2147483648 到 2147483647 之间的整数。' };
    return { item: { type: 'int', index, value: num } };
  }
  if (text === '' || !Number.isFinite(num) || Math.abs(num) > 3.4028234663852886e38) return { error: 'float 值必须是有限的 32 位浮点数。' };
  return { item: { type: 'float', index, value: num } };
}

function updateManualWriteUI() {
  const type = manualWriteType.value, isBool = type === 'bool', meta = ioMetaForType(type);
  setText('manual-write-address-label', `${meta.label}（0–${meta.max}）`);
  manualWriteAddress.max = String(meta.max);
  manualWriteValue.hidden = isBool;
  manualWriteBool.hidden = !isBool;
  if (!isBool) { manualWriteValue.step = type === 'int' ? '1' : 'any'; manualWriteValue.placeholder = type === 'int' ? '输入整数，如 3' : '输入浮点数，如 1.25'; }
  setText('manual-write-address-help', describeWriteIndex(type, manualWriteAddress.valueAsNumber));
}

function renderManualWriteHistory() {
  const wrap = $('manual-write-history'), body = $('manual-write-rows');
  body.replaceChildren();
  wrap.hidden = manualWriteHistory.length === 0;
  for (const r of manualWriteHistory) {
    const tr = body.insertRow();
    for (const v of [r.time, r.function, r.addrText, r.valueText, r.wordsText, r.ok ? '已收到' : `失败：${r.error}`]) tr.insertCell().textContent = v;
  }
}

const bitDraft = (fields) => Object.fromEntries(Object.entries(fields).map(([k, i]) => [k, i.value === '' ? null : i.valueAsNumber]));
const settingsDraft = () => ({ unit_id: connectionFields.unit_id.valueAsNumber, plan_id: connectionFields.plan_id.valueAsNumber, route_index: connectionFields.route_index.valueAsNumber, exclusive_control_word: exclusiveWord.checked, inputs: bitDraft(ioFields.inputs), outputs: bitDraft(ioFields.outputs) });
const sameObj = (a, b) => Object.entries(a).every(([k, v]) => b?.[k] === v);
function isRobotSettingsChanged() {
  if (!config || config.mode !== 'robot' || config.can_configure !== true) return false;
  const { inputs, outputs, ...rest } = settingsDraft();
  return !(sameObj(rest, config) && sameObj(inputs, config.inputs) && sameObj(outputs, config.outputs));
}

const robotPoller = createPoller(() => readStatus(true), updateControls);

function updateControls() {
  const canConfigure = config?.can_configure === true, configured = config?.mode === 'robot', connected = config?.session_connected === true;
  const settingsChanged = isRobotSettingsChanged(), locked = Boolean(staleConnectionMessage || unknownOutcome);
  const available = connected && feedbackCurrent && config.exclusive_control_word === true && config.start_allowed === true && !settingsChanged && !locked;
  const canEdit = config?.can_reconfigure ?? !(configured && config.blocked_reason);
  const editingTcp = canConfigure && !connected && busy === null && canEdit && !locked;
  const editingSettings = canConfigure && busy === null && canEdit && !locked;

  for (const input of tcpInputs) input.disabled = !editingTcp;
  connectButton.disabled = !editingTcp;
  setText(connectButton, busy === 'connect' ? '正在连接…' : (connected ? '已连接' : '连接机器人'));

  $('settings-card').hidden = !canConfigure || !connected;
  if (settingsChanged) $('settings-disclosure').open = true;
  $('manual-write-card').hidden = !connected || config?.manual_write_allowed !== true;
  $('robot-start-controls').hidden = $('confirmation').hidden = startButton.hidden = !connected;

  for (const input of settingsInputs) input.disabled = !editingSettings;
  saveSettingsButton.hidden = !connected;
  saveSettingsButton.disabled = !connected || !editingSettings || !settingsChanged;
  setText(saveSettingsButton, busy === 'settings' ? '正在应用…' : '应用参数');

  confirmation.disabled = !available || busy !== null;
  startButton.disabled = confirmation.disabled || !confirmation.checked;

  const canManualWrite = connected && config?.manual_write_allowed === true && !locked && busy === null;
  for (const c of [manualWriteType, manualWriteAddress, manualWriteValue, manualWriteBool, manualWriteButton]) c.disabled = !canManualWrite;
  setText(manualWriteButton, busy === 'write' ? '正在写入…' : '发送写入');
  syncRouteItemsDisabled();
  updateManualWriteUI();

  refreshButton.disabled = !configured || (!connected && canConfigure) || busy !== null || Boolean(staleConnectionMessage);
  disconnectButton.hidden = !connected;
  disconnectButton.disabled = !connected || busy !== null || Boolean(staleConnectionMessage);
  if (config) {
    $('mode-tag').dataset.mode = connected ? 'robot' : 'disconnected';
    setText('mode-text', connected ? '已连接' : (configured ? '已断开' : '待连接'));
  }
  setText('start-button-text', busy === 'start' ? '正在启动…' : '启动机器人');

  const block = staleConnectionMessage || (unknownOutcome && '启动结果未确认。核对当前状态后再恢复操作。')
    || (connected && settingsChanged && '运行参数已修改，请点击「应用参数」使其生效（不会断开 TCP）。')
    || config?.blocked_reason || (connected && !feedbackCurrent && '当前反馈未知，请先成功读取状态。')
    || (!connected && (canConfigure ? '请先在上方建立机器人 TCP 连接。' : '请先刷新状态建立连接。')) || '';
  setMsg('blocked-reason', block);
  robotPoller.schedule(activeTab === 'robot' && config?.supports_status_poll === true && connected && !staleConnectionMessage && !busy && !document.hidden && autoRefresh.checked);
}

function showRouteRegisterPreview() {
  const i = connectionFields.route_index.valueAsNumber, reg = 20 + 2 * i;
  setText('route-preview', Number.isInteger(i) && i >= 2 && i <= 15 ? `工程 ID（IntIn0）固定写 HR 20–21，主路由 mTIntIn${i} 写 HR ${reg}–${reg + 1}。` : '请输入 2–15 范围内的路由变量编号。');
}
function showControlPreview() {
  const groups = new Map();
  for (const [name, bit] of Object.entries(bitDraft(ioFields.inputs))) {
    if (!Number.isInteger(bit) || bit < 0 || bit > 255) continue;
    const addr = 4 + Math.floor(bit / 16);
    if (!groups.has(addr)) groups.set(addr, []);
    groups.get(addr).push(`${inputLabels[name]} bit ${bit % 16}`);
  }
  const lines = [...groups].sort(([a], [b]) => a - b).map(([addr, sigs]) => `HR[${addr}]（${sigs.join('、')}）`);
  setText('control-inputs-preview', lines.length ? `FC10 整字写入 ${lines.join('、')}。` : '请填写控制输入位号。');
}

function syncRawRegisters() {
  if ($('register-details').open) setText('register-values', Object.entries(lastFeedback?.registers ?? {}).map(([a, w]) => `FC03 · HR[${a}]  ${hexWord(w)}`).join('\n'));
}
$('register-details').addEventListener('toggle', syncRawRegisters);

function renderFeedback() {
  const status = lastFeedback, historical = status !== null && !feedbackCurrent;
  for (const [name, values] of Object.entries(statusFields)) {
    const val = status?.[name], [label, state] = typeof val === 'boolean' ? values[val ? 0 : 1] : ['未知', 'unknown'];
    const field = $(`status-${name}`);
    field.textContent = historical ? `上次${label}` : label;
    field.dataset.state = historical ? 'stale' : state;
    const bit = config?.outputs?.[name];
    if (typeof val === 'boolean' && Number.isInteger(bit)) {
      const addr = 202 + Math.floor(bit / 16), word = status.registers?.[addr];
      field.append(el('small', { className: 'signal-source', textContent: `BitOut${bit} · HR[${addr}] bit ${bit % 16}${Number.isInteger(word) ? ` = ${(word >>> (bit % 16)) & 1}` : ''}` }));
    }
  }
  const planField = $('status-plan_id');
  setText(planField, Number.isInteger(status?.plan_id) ? `${historical ? '上次 ' : ''}${status.plan_id}` : (status ? '未读取' : '未知'));
  planField.dataset.state = historical ? 'stale' : (status ? 'neutral' : 'unknown');

  const hasWords = Object.keys(status?.registers ?? {}).length > 0, details = $('register-details');
  details.hidden = !hasWords;
  if (hasWords) {
    setText(details.querySelector('summary'), historical ? `上次成功读取的原始反馈 · ${lastFeedbackTime}` : '本次读取的原始寄存器反馈（HR 202–219）');
    syncRawRegisters();
  }
}

function showStatus(status, sampledAt) {
  lastFeedback = status; feedbackCurrent = Boolean(status); lastFeedbackTime = status ? nowClock(sampledAt) : '';
  renderFeedback();
  statusMessage.dataset.state = status ? 'current' : 'unknown';
  if (status) setText(statusMessage, `读取于 ${lastFeedbackTime}`);
}
function markFeedbackUnknown(reason) {
  feedbackCurrent = false; confirmation.checked = false; renderFeedback();
  statusMessage.dataset.state = 'stale';
  setText(statusMessage, `当前反馈未知。${reason} ${lastFeedback ? `上次读取于 ${lastFeedbackTime}。` : '尚无有效读数。'}`);
}

function showRegisterWrites(writes) {
  const body = $('register-write-rows');
  body.replaceChildren();
  $('register-write-log').hidden = !Array.isArray(writes);
  if (!Array.isArray(writes)) return;
  if (!writes.length) { const c = body.insertRow().insertCell(); c.colSpan = 4; c.textContent = '本次启动未下发寄存器写请求。'; return; }
  for (const w of writes) {
    const row = body.insertRow();
    row.insertCell().textContent = String(w.elapsed_ms);
    if (w.function === 'FC05') {
      row.insertCell().textContent = w.io_name ? `${w.io_name}（线圈 ${w.address}）` : `FC05 线圈 ${w.address}`;
      row.insertCell().textContent = w.value ? 'True (0xFF00)' : 'False (0x0000)';
    } else {
      const end = w.address + w.words.length - 1, reg = end === w.address ? `HR ${w.address}` : `HR ${w.address}–${end}`;
      row.insertCell().textContent = w.io_name ? `${w.io_name}（${reg}）` : reg;
      row.insertCell().textContent = w.words.map(hexWord).join(' ');
    }
    row.insertCell().textContent = w.acknowledged ? '已收到' : '未确认';
  }
}

function showResult(message, outcome, steps = [], registerWrites, reveal = true) {
  $('robot-results-card').hidden = !reveal;
  showRegisterWrites(registerWrites);
  const res = $('result-message');
  res.dataset.state = outcome;
  setText(res, message);
  const list = $('result-steps');
  list.replaceChildren(...steps.map((s) => {
    const st = el('span', { className: 'step-state', textContent: stepLabels[s.state] ?? '状态未知' });
    st.dataset.state = s.state;
    return el('li', {}, el('span', { textContent: s.label }), st);
  }));
  list.hidden = steps.length === 0;
}

function invalidateConnection(msg, clearHistory = true) {
  showRegisterWrites(); staleConnectionMessage = msg;
  if (clearHistory) showStatus(null);
  markFeedbackUnknown(msg); setMsg('connection-message', msg, 'error');
}
function matchesCurrentConnection(res) {
  if (!Number.isInteger(res.connection_id) || res.connection_id === config.connection_id) {
    if (typeof res.session_connected === 'boolean') {
      config.session_connected = res.session_connected;
      if (!res.session_connected) markFeedbackUnknown(res.message || '连接已断开。');
    }
    return true;
  }
  invalidateConnection('当前连接已在其他页面切换，请重新加载页面。');
  return false;
}

function applyConfig(nextConfig, { preserveFeedback = false } = {}) {
  if (nextConfig.supports_register_io !== true) throw new Error('当前端口运行的是旧版工作台服务。');
  if (!['disconnected', 'robot'].includes(nextConfig.mode) || !Number.isInteger(nextConfig.connection_id)) throw new Error('运行配置无效。');
  config = nextConfig;
  $('auto-refresh-option').hidden = config.supports_status_poll !== true;
  const connected = config.mode === 'robot', canConfigure = config.can_configure === true;
  staleConnectionMessage = ''; confirmation.checked = false;
  if (!preserveFeedback) {
    showStatus(null);
    setText(statusMessage, config.session_connected || !canConfigure ? '请点击刷新状态' : '请先连接机器人');
    setMsg('route-error', '');
    showResult('发起启动后，这里会显示执行步骤和结果。', 'idle', [], undefined, false);
  }
  if (Number.isInteger(config.route_index) && routeItems[0]?.primary && routeItems[0].type === 'int') routeItems[0].index = config.route_index;
  renderRouteItems();

  setText('mode-description', connected ? (config.start_allowed ? '填写路由参数并确认现场后，可向当前机器人发起安全启动握手。' : '当前仅提供状态只读监控。') : '建立 TCP 连接后自动展开路由参数、热更新设置与启动控件。');
  setText('endpoint', config.endpoint || '—');
  setText('plan-id', connected ? config.plan_id : '—');
  setText('route-address', connected && Number.isInteger(config.route_address) ? `${config.route_address}–${config.route_address + 1}` : '—');
  const routeIndex = $('route-index');
  routeIndex.hidden = !connected || !Number.isInteger(config.route_index);
  setText(routeIndex, routeIndex.hidden ? '' : `mTIntIn${config.route_index}`);
  const regs = Array.isArray(config.control_addresses) && config.control_addresses.length ? ` ${config.control_addresses.join('、')} ` : '';
  setText('confirmation-text', `我已核对现场，确认写入控制字 HR${regs}并启动方案 ${config.plan_id}。`);
  $('connection-card').hidden = !canConfigure;
  if (canConfigure) {
    for (const [k, input] of Object.entries(connectionFields)) input.value = config[k];
    exclusiveWord.checked = config.exclusive_control_word === true;
    showRouteRegisterPreview();
    for (const [dir, fields] of Object.entries(ioFields)) for (const [k, input] of Object.entries(fields)) input.value = config[dir][k] ?? '';
    showControlPreview();
  }
  updateControls();
}

function validateRobotSettings(onError) {
  const badKey = settingsNumbers.find((k) => !connectionFields[k].validity.valid);
  if (badKey) { const i = connectionFields[badKey]; onError(i, `${i.labels[0].textContent}必须是 ${i.min}–${i.max} 范围内的整数。`, ['settings-disclosure']); return false; }
  for (const [dir, fields] of Object.entries(ioFields)) {
    const label = dir === 'inputs' ? '控制输入（mTBitIn）' : '状态反馈（mTBitOut）', used = new Set();
    for (const input of Object.values(fields)) {
      if (!input.required && input.value === '' && !input.validity.badInput) continue;
      if (!input.validity.valid) { onError(input, `${label}位号必须是 0–255 的整数。`, ['settings-disclosure', 'io-options']); return false; }
      if (used.has(input.valueAsNumber)) { onError(input, `${label}位号不能重复。`, ['settings-disclosure', 'io-options']); return false; }
      used.add(input.valueAsNumber);
    }
  }
  return true;
}

async function connectRobot(e) {
  e.preventDefault();
  if (connectButton.disabled || busy !== null) return;
  const draft = { host: connectionFields.host.value.trim(), port: connectionFields.port.valueAsNumber, ...settingsDraft() };
  if (!isValidIPv4(draft.host)) return showFieldError('connection-message', connectionFields.host, '请输入有效的机器人 IPv4 地址。');
  if (!connectionFields.port.validity.valid) return showFieldError('connection-message', connectionFields.port, '端口必须是 1–65535 范围内的整数。');
  if (!validateRobotSettings((i, m, d) => showFieldError('settings-message', i, m, d))) return;

  busy = 'connect'; confirmation.checked = false; setMsg('settings-message', '');
  setMsg('connection-message', '正在建立 TCP 连接，建连后等待 3 秒再读取状态…');
  updateControls();
  try {
    await robotPoller.inflight;
    if (staleConnectionMessage) return;
    showStatus(null);
    const res = await requestJSON('/api/connection', { ...draft, connection_id: config.connection_id });
    if (res.ok !== true) { if (matchesCurrentConnection(res)) { const r = res.message || '无法连接机器人。'; markFeedbackUnknown(r); setMsg('connection-message', r, 'error'); } return; }
    applyConfig(res.config); showStatus(res.status, res.sampled_at); $('io-options').open = false;
    setMsg('connection-message', `已建立 TCP 连接 ${config.host}:${config.port}。`, 'connected');
  } catch { invalidateConnection('未收到连接结果，请重新加载页面核对当前目标。', true); }
  finally { busy = null; updateControls(); }
}

async function saveRobotSettings(e) {
  if (e) e.preventDefault();
  if (!config?.session_connected || busy !== null || !isRobotSettingsChanged()) return;
  if (!validateRobotSettings((i, m, d) => showFieldError('settings-message', i, m, d))) return;
  busy = 'settings'; confirmation.checked = false; setMsg('settings-message', '正在应用运行参数…'); updateControls();
  try {
    await robotPoller.inflight;
    if (staleConnectionMessage) return;
    const res = await requestJSON('/api/settings', { ...settingsDraft(), connection_id: config.connection_id });
    if (res.ok !== true) { if (matchesCurrentConnection(res)) setMsg('settings-message', res.message || '应用参数失败。', 'error'); return; }
    applyConfig(res.config, { preserveFeedback: true });
    if (res.status) showStatus(res.status, res.sampled_at);
    setMsg('settings-message', '参数已热更新（TCP 连接保持不断）。', 'connected');
  } catch { invalidateConnection('未收到参数更新结果，请重新加载页面核对。', false); }
  finally { busy = null; updateControls(); }
}

async function readStatus(auto) {
  try {
    const res = await requestJSON(auto ? `/api/status?poll=1&include_plan_id=1&connection_id=${config.connection_id}` : '/api/status');
    if (!matchesCurrentConnection(res) || (auto && res.ok && res.skipped)) return;
    if (res.ok !== true || !res.status || config.session_connected !== true) return markFeedbackUnknown(res.message || (config.session_connected ? '读取状态失败。' : '连接已断开。'));
    showStatus(res.status, res.sampled_at);
  } catch (err) { markFeedbackUnknown(`工作台未能取得刷新结果。${err.message}`); }
}

async function refreshStatus() {
  if (refreshButton.disabled) return;
  busy = 'status'; setText(statusMessage, config.session_connected ? '正在读取机器人状态…' : '正在连接机器人，建连后等待 3 秒再读取…'); updateControls();
  try { await robotPoller.inflight; if (!staleConnectionMessage && (config.session_connected || !config.can_configure)) await readStatus(false); }
  finally { busy = null; updateControls(); }
}

async function disconnectRobot() {
  if (disconnectButton.disabled) return;
  busy = 'disconnect'; updateControls();
  try {
    await robotPoller.inflight;
    if (staleConnectionMessage || !config.session_connected) return;
    const res = await requestJSON('/api/disconnect', { connection_id: config.connection_id });
    if (res.ok === true) { config = res.config; showRegisterWrites(); setMsg('connection-message', ''); markFeedbackUnknown('连接已断开。'); }
    else if (matchesCurrentConnection(res)) setText(statusMessage, res.message || '断开失败。');
  } catch { invalidateConnection('未收到断开结果，请重新加载页面核对当前连接。', false); }
  finally { busy = null; updateControls(); }
}

async function startRobot(e) {
  e.preventDefault();
  if (startButton.disabled || busy !== null) return;
  const parsedRoutes = [];
  for (let i = 0; i < routeItems.length; i++) {
    const p = parseWritePayload(routeItems[i].type, routeItems[i].index, routeItems[i].value, routeItems[i].value);
    if (p.error) return setMsg('route-error', `第 ${i + 1} 条路由值无效：${p.error}`);
    parsedRoutes.push(p.item);
  }
  setMsg('route-error', ''); busy = 'start'; showResult('正在发送路由值并执行启动握手…', 'idle'); updateControls();
  try {
    await robotPoller.inflight;
    if (staleConnectionMessage || !config.session_connected || !feedbackCurrent || !confirmation.checked) return showResult('当前反馈未确认，未发送启动请求。', 'rejected');
    const res = await requestJSON('/api/start', { routes: parsedRoutes, confirmed: confirmation.checked, connection_id: config.connection_id });
    if (typeof res.ok !== 'boolean') throw new Error('启动结果格式无效。');
    if (!matchesCurrentConnection(res)) return showResult(res.message || staleConnectionMessage, 'rejected');
    const outcome = res.outcome || (res.ok ? 'started' : 'rejected');
    showResult(res.message || '已收到启动操作结果。', outcome, Array.isArray(res.steps) ? res.steps : [], res.register_writes);
    if (res.status && config.session_connected && outcome !== 'unknown') showStatus(res.status, res.sampled_at);
    if (outcome === 'unknown') { unknownOutcome = true; markFeedbackUnknown(res.message || '启动结果未确认。'); }
  } catch { unknownOutcome = true; showResult('未收到启动结果，机器人可能已收到请求。', 'unknown'); markFeedbackUnknown('未收到启动结果。'); }
  finally { confirmation.checked = false; busy = null; updateControls(); }
}

async function submitManualWrite(e) {
  e.preventDefault();
  if (manualWriteButton.disabled || busy !== null) return;
  const type = manualWriteType.value, parsed = parseWritePayload(type, manualWriteAddress.value, manualWriteValue.value, manualWriteBool.value === 'true');
  if (parsed.error) return setMsg('manual-write-message', parsed.error, 'error');
  busy = 'write'; setMsg('manual-write-message', '正在发送写入请求…'); updateControls();
  try {
    await robotPoller.inflight;
    if (staleConnectionMessage || !config.session_connected) return setMsg('manual-write-message', '连接未就绪，未发送写入请求。', 'error');
    const res = await requestJSON('/api/write', { ...parsed.item, connection_id: config.connection_id });
    if (!matchesCurrentConnection(res)) return setMsg('manual-write-message', res.message || staleConnectionMessage, 'error');
    const meta = ioMetaForType(type), addr = ioIndexToAddress(type, parsed.item.index), w = res.write ?? {};
    const addrText = type === 'bool' ? `${meta.prefix}${parsed.item.index}（线圈 ${addr}）` : `${meta.prefix}${parsed.item.index}（HR ${addr}–${addr + 1}）`;
    const wordsText = res.ok !== true ? '—' : w.function === 'FC05' ? (w.value ? '0xFF00' : '0x0000') : (Array.isArray(w.words) ? w.words.map(hexWord).join(' ') : '—');
    manualWriteHistory.unshift({ time: nowClock(), function: w.function || (type === 'bool' ? 'FC05' : 'FC10'), addrText, valueText: `${type}: ${type === 'bool' ? (parsed.item.value ? 'True' : 'False') : parsed.item.value}`, wordsText, ok: res.ok === true, error: res.message || '写入失败。' });
    if (manualWriteHistory.length > 10) manualWriteHistory.pop();
    renderManualWriteHistory();
    if (res.ok !== true) return setMsg('manual-write-message', res.message || '写入失败。', 'error');
    setMsg('manual-write-message', res.message || '写入成功。', 'connected');
    if (res.status && config.session_connected) showStatus(res.status, res.sampled_at);
  } catch (err) { setMsg('manual-write-message', `未收到写入响应：${err.message}`, 'error'); }
  finally { busy = null; updateControls(); }
}

$('connection-form').addEventListener('submit', connectRobot);
$('settings-form').addEventListener('submit', saveRobotSettings);
for (const input of tcpInputs) input.addEventListener('input', () => { for (const f of tcpInputs) f.removeAttribute('aria-invalid'); exclusiveWord.checked = confirmation.checked = false; setMsg('connection-message', ''); updateControls(); });
for (const input of settingsInputs) {
  input.addEventListener('input', () => {
    for (const f of settingsInputs) f.removeAttribute('aria-invalid');
    if (input === connectionFields.unit_id || Object.values(ioFields.inputs).includes(input)) exclusiveWord.checked = false;
    confirmation.checked = false; setMsg('settings-message', ''); showRouteRegisterPreview(); showControlPreview(); updateControls();
  });
  input.addEventListener('change', () => { if (config?.session_connected && busy === null && isRobotSettingsChanged()) saveRobotSettings(); });
}
$('start-form').addEventListener('submit', startRobot);
addRouteButton.addEventListener('click', () => { if (routeItems.length < 32) { routeItems.push({ id: nextRouteRowId++, primary: false, type: 'int', index: defaultIndexForType('int'), value: '' }); setMsg('route-error', ''); renderRouteItems(); } });
$('manual-write-form').addEventListener('submit', submitManualWrite);
manualWriteType.addEventListener('change', () => {
  const t = manualWriteType.value;
  manualWriteAddress.value = t === 'int' ? String(config?.route_index ?? 3) : t === 'bool' ? '1' : '0';
  manualWriteValue.value = ''; setMsg('manual-write-message', ''); updateManualWriteUI();
});
manualWriteAddress.addEventListener('input', () => { setMsg('manual-write-message', ''); updateManualWriteUI(); });
manualWriteValue.addEventListener('input', () => setMsg('manual-write-message', ''));
manualWriteBool.addEventListener('change', () => setMsg('manual-write-message', ''));
refreshButton.addEventListener('click', refreshStatus);
autoRefresh.addEventListener('change', updateControls);
disconnectButton.addEventListener('click', disconnectRobot);
confirmation.addEventListener('change', updateControls);

// ==================== Tabs & AGV (Flexiv AMR SDK) ====================

const tabRobot = $('tab-robot'), tabAgv = $('tab-agv'), panelRobot = $('panel-robot'), panelAgv = $('panel-agv');
function setActiveTab(tab) {
  activeTab = tab === 'agv' ? 'agv' : 'robot';
  tabRobot.setAttribute('aria-selected', String(activeTab === 'robot'));
  tabAgv.setAttribute('aria-selected', String(activeTab === 'agv'));
  if (activeTab === 'robot') { panelRobot.hidden = false; panelAgv.setAttribute('hidden', 'until-found'); }
  else { panelAgv.hidden = false; panelRobot.setAttribute('hidden', 'until-found'); }
  updateControls(); updateAgvControls();
}
tabRobot.addEventListener('click', () => setActiveTab('robot'));
tabAgv.addEventListener('click', () => setActiveTab('agv'));
panelRobot.addEventListener('beforematch', () => setActiveTab('robot'));
panelAgv.addEventListener('beforematch', () => setActiveTab('agv'));

const agvConnectButton = $('agv-connect-button'), agvSaveStationsButton = $('agv-save-stations-button');
const agvRefreshButton = $('agv-refresh-button'), agvDisconnectButton = $('agv-disconnect-button');
const agvAutoRefresh = $('agv-auto-refresh'), agvStatusMessage = $('agv-status-message');
const agvSourceInput = $('agv-source-station'), agvTargetInput = $('agv-target-stations');
const agvMaxSpeedInput = $('agv-max-speed'), agvAngleInput = $('agv-angle'), agvMethodSelect = $('agv-method');
const agvConfirmed = $('agv-confirmed'), agvNavButton = $('agv-nav-button'), agvStationsInput = $('agv-stations');
const agvControlButtons = [...document.querySelectorAll('[data-agv-action]')];

const agvPortKeys = ['status_port', 'control_port', 'navigation_port', 'config_port', 'operation_port', 'connect_timeout_ms', 'send_timeout_ms', 'recv_timeout_ms'];
const agvConnectionFields = {
  host: $('agv-ip'), status_port: $('agv-status-port'), control_port: $('agv-control-port'), navigation_port: $('agv-navigation-port'),
  config_port: $('agv-config-port'), operation_port: $('agv-operation-port'), connect_timeout_ms: $('agv-connect-timeout'),
  send_timeout_ms: $('agv-send-timeout'), recv_timeout_ms: $('agv-recv-timeout'),
};
const agvTcpInputs = Object.values(agvConnectionFields);

let agvConfig = null, agvBusy = null, agvStaleMessage = '', agvLastFeedback = null, agvLastFeedbackTime = '', agvFeedbackCurrent = false, agvRecentStations = [];

const parseStationText = (raw) => raw.split(/[\s,，;；]+/).map((s) => s.trim()).filter(Boolean);
const uniqueStations = (list) => [...new Set(list)];
const agvStationsDraft = () => uniqueStations(parseStationText(agvStationsInput.value));
const isAgvStationsChanged = () => {
  if (!agvConfig || agvConfig.mode !== 'agv' || agvConfig.can_configure !== true) return false;
  const a = agvStationsDraft(), b = agvConfig.stations ?? [];
  return a.length !== b.length || a.some((v, i) => v !== b[i]);
};
const showAgvTargetError = (msg) => { setMsg('agv-target-error', msg); if (msg) agvTargetInput.setAttribute('aria-invalid', 'true'); else agvTargetInput.removeAttribute('aria-invalid'); };

function renderAgvStationChips() {
  const wrap = $('agv-station-chips-wrap'), container = $('agv-station-chips');
  const all = uniqueStations([...(agvConfig?.stations || []), ...agvRecentStations, agvLastFeedback?.pose?.current_station, agvLastFeedback?.pose?.last_station].filter(Boolean));
  container.replaceChildren(...all.map((st) => {
    const chip = el('button', { type: 'button', className: 'station-chip', textContent: st, disabled: agvTargetInput.disabled });
    chip.addEventListener('click', () => { agvTargetInput.value = st; showAgvTargetError(''); agvTargetInput.focus(); });
    return chip;
  }));
  wrap.hidden = all.length === 0;
}

const agvPoller = createPoller(() => readAgvStatus(true), updateAgvControls);

function updateAgvControls() {
  const sdkOk = agvConfig?.sdk_available === true, canConfigure = agvConfig?.can_configure === true;
  const configured = agvConfig?.mode === 'agv', connected = agvConfig?.session_connected === true;
  const stationsChanged = isAgvStationsChanged(), locked = Boolean(agvStaleMessage);
  const editingTcp = canConfigure && sdkOk && !connected && agvBusy === null && !locked;
  const editingSettings = canConfigure && sdkOk && agvBusy === null && !locked;

  for (const input of agvTcpInputs) input.disabled = !editingTcp;
  agvConnectButton.disabled = !editingTcp;
  setText(agvConnectButton, agvBusy === 'connect' ? '正在连接…' : (connected ? '已连接' : '连接 AGV'));

  $('agv-nav-controls').hidden = $('agv-confirmation').hidden = !connected;
  agvStationsInput.disabled = !editingSettings;
  agvSaveStationsButton.hidden = !connected;
  agvSaveStationsButton.disabled = !connected || !editingSettings || !stationsChanged;
  setText(agvSaveStationsButton, agvBusy === 'settings' ? '正在保存…' : '保存站点');

  const status = agvFeedbackCurrent ? agvLastFeedback : null, emc = status?.emergency?.active === true, navCode = status?.navigation?.task_status;
  const navAvailable = sdkOk && connected && !locked, navDisabled = !navAvailable || agvBusy !== null;
  for (const c of [agvSourceInput, agvTargetInput, agvMaxSpeedInput, agvAngleInput, agvMethodSelect]) c.disabled = navDisabled;
  agvConfirmed.disabled = navDisabled || emc;
  agvNavButton.disabled = navDisabled || emc || !agvConfirmed.checked;

  $('agv-pause-button').hidden = navCode === 3;
  $('agv-resume-button').hidden = navCode !== 3;
  $('agv-clear-error-button').hidden = !(emc || navCode === 5 || status?.block?.blocked);
  for (const btn of agvControlButtons) btn.disabled = !navAvailable || agvBusy !== null;

  agvRefreshButton.disabled = !sdkOk || !configured || (!connected && canConfigure) || agvBusy !== null || locked;
  agvDisconnectButton.hidden = !connected;
  agvDisconnectButton.disabled = !connected || agvBusy !== null || locked;

  if (agvConfig) {
    $('agv-mode-tag').dataset.mode = !sdkOk ? 'error' : (connected ? 'robot' : 'disconnected');
    setText('agv-mode-text', !sdkOk ? 'SDK 未安装' : (connected ? '已连接' : (configured ? '已断开' : '待连接')));
  }
  setText('agv-nav-button-text', agvBusy === 'navigate' ? '正在下发…' : '调用站点');

  const block = agvStaleMessage || (!sdkOk && (agvConfig?.blocked_reason || '未安装 flexiv_amr SDK。'))
    || (emc && 'AGV 急停已触发，解除急停前禁止下发站点导航。')
    || (!connected && (canConfigure ? '请先在上方建立 AGV TCP 连接。' : '请先刷新状态建立 AGV 连接。')) || '';
  setMsg('agv-blocked-reason', block);
  renderAgvStationChips();
  agvPoller.schedule(activeTab === 'agv' && sdkOk && agvConfig?.supports_status_poll === true && connected && !agvStaleMessage && agvBusy === null && !document.hidden && agvAutoRefresh.checked);
}

function setAgvMetric(id, main, state, detail = '') {
  const f = $(id); f.textContent = main; f.dataset.state = state;
  if (detail) f.append(el('small', { className: 'signal-source', textContent: detail }));
}
const syncAgvRawJson = () => { if ($('agv-raw-details').open && agvLastFeedback) setText('agv-raw-json', JSON.stringify(agvLastFeedback, null, 2)); };
$('agv-raw-details').addEventListener('toggle', syncAgvRawJson);

function renderAgvFeedback() {
  const s = agvLastFeedback, hist = s !== null && !agvFeedbackCurrent, p = hist ? '上次 ' : '';
  if (!s) {
    for (const k of ['battery', 'pose', 'station', 'navigation', 'task', 'emergency', 'block', 'speed', 'location', 'info']) setAgvMetric(`agv-status-${k}`, '未知', 'unknown');
    setText('agv-map', '—'); setText('agv-current-station', '—'); $('agv-raw-details').hidden = true; return;
  }
  const bat = s.battery ?? {}, pct = Number.isFinite(bat.battery_percent) ? bat.battery_percent : 0;
  setAgvMetric('agv-status-battery', `${p}${pct.toFixed(1)}% · ${bat.charging ? (bat.auto_charge ? '自动充电中' : bat.manual_charge ? '手动充电中' : '充电中') : '未充电'}`,
    hist ? 'stale' : (bat.charging ? 'positive' : pct < 20 ? 'negative' : pct < 40 ? 'attention' : 'positive'),
    `${Number(bat.voltage ?? 0).toFixed(2)} V · ${Number(bat.current ?? 0).toFixed(2)} A · ${Number(bat.battery_temp ?? 0).toFixed(1)} °C`);
  const pose = s.pose ?? {};
  setAgvMetric('agv-status-pose', `${p}(${Number(pose.x ?? 0).toFixed(3)}, ${Number(pose.y ?? 0).toFixed(3)}) m`, hist ? 'stale' : 'neutral',
    `航向 ${Number(pose.angle_deg ?? 0).toFixed(1)}° (${Number(pose.angle ?? 0).toFixed(3)} rad) · 置信度 ${Number.isFinite(pose.confidence) ? `${(pose.confidence * 100).toFixed(1)}%` : '—'}`);
  setAgvMetric('agv-status-station', `${p}${pose.current_station || '无（非站点处）'}`, hist ? 'stale' : (pose.current_station ? 'positive' : 'neutral'), `上一站点：${pose.last_station || '—'}`);
  const nav = s.navigation ?? {}, nc = nav.task_status;
  setAgvMetric('agv-status-navigation', `${p}${nav.task_status_text || '未知'}`, hist ? 'stale' : (nc === 2 ? 'positive' : nc === 3 ? 'attention' : nc === 5 ? 'negative' : 'neutral'),
    `目标：${nav.target_id || '—'} · 已过 ${(nav.finished_path || []).length} / 待过 ${(nav.unfinished_path || []).length}`);
  const t = s.task ?? {};
  setAgvMetric('agv-status-task', `${p}${Number(t.percentage ?? 0).toFixed(1)}%`, hist ? 'stale' : 'neutral', `距离 ${Number(t.distance ?? 0).toFixed(2)} m · 最近点 ${t.closest_target || '—'}`);
  const emc = s.emergency ?? {}, tags = [['emergency', '物理急停'], ['driver_emc', '驱动急停'], ['soft_emc', '软急停']].filter(([k]) => emc[k]).map(([, v]) => v);
  setAgvMetric('agv-status-emergency', `${p}${emc.active ? tags.join(' / ') : '正常'}`, hist ? 'stale' : (emc.active ? 'negative' : 'positive'), `继电器上电：${emc.electric ? '是' : '否'}`);
  const blk = s.block ?? {};
  setAgvMetric('agv-status-block', `${p}${blk.blocked ? '已受阻' : blk.slowed ? '避障减速' : '畅通'}`, hist ? 'stale' : (blk.blocked ? 'negative' : blk.slowed ? 'attention' : 'positive'), blk.blocked ? `原因：${blk.block_reason_text || '未知'} (传感器 ${blk.block_id})` : '无障碍物阻挡');
  const spd = s.speed ?? {};
  setAgvMetric('agv-status-speed', `${p}${spd.is_stop ? '静止' : '行驶中'}`, hist ? 'stale' : (spd.is_stop ? 'neutral' : 'positive'), `vx ${Number(spd.vx ?? 0).toFixed(2)} · vy ${Number(spd.vy ?? 0).toFixed(2)} m/s · w ${Number(spd.w ?? 0).toFixed(2)} rad/s`);
  setAgvMetric('agv-status-location', `${p}${s.location_status_text || '未知'}`, hist ? 'stale' : ([1, 3].includes(s.location_status) ? 'positive' : 'attention'), `定位方式码：${pose.localization_method ?? '—'}`);
  const info = s.info ?? {};
  setAgvMetric('agv-status-info', `${p}${[info.amr_name || info.amr_id || '未命名', info.amr_model_name].filter(Boolean).join(' · ') || '—'}`, hist ? 'stale' : 'neutral', `地图：${info.current_map || '—'} · 版本：${info.robokit_version || '—'}`);
  setText('agv-map', info.current_map || '—'); setText('agv-current-station', pose.current_station || '—');
  $('agv-raw-details').hidden = false;
  setText($('agv-raw-details').querySelector('summary'), hist ? `上次成功读取的原始状态（JSON） · ${agvLastFeedbackTime}` : '本次读取的原始状态（JSON）');
  syncAgvRawJson();
}

function showAgvStatus(status, sampledAt) {
  agvLastFeedback = status; agvFeedbackCurrent = Boolean(status); agvLastFeedbackTime = status ? nowClock(sampledAt) : '';
  renderAgvFeedback(); agvStatusMessage.dataset.state = status ? 'current' : 'unknown';
  if (status) setText(agvStatusMessage, `读取于 ${agvLastFeedbackTime}`);
  renderAgvStationChips();
}
function markAgvFeedbackUnknown(reason) {
  agvFeedbackCurrent = false; agvConfirmed.checked = false; renderAgvFeedback();
  agvStatusMessage.dataset.state = 'stale';
  setText(agvStatusMessage, `当前 AGV 状态未知。${reason} ${agvLastFeedback ? `上次读取于 ${agvLastFeedbackTime}。` : '尚无有效读数。'}`);
}
function showAgvResult(message, state, meta = null, reveal = true) {
  $('agv-results-card').hidden = !reveal;
  const f = $('agv-result-message'); f.dataset.state = state; setText(f, message);
  const list = $('agv-result-meta'); list.replaceChildren();
  if (!meta) { list.hidden = true; return; }
  const rows = [['导航模式', meta.api_label || '—', false], ['执行路径', `${meta.source_id || '—'} → ${(meta.target_ids || []).join(' → ')}`, false], ['任务 ID', (meta.task_ids || []).join(', ') || '—', true]];
  if (Array.isArray(meta.warnings) && meta.warnings.length) rows.push(['现场提示', meta.warnings.join('；'), true]);
  for (const [l, v, full] of rows) list.append(el('div', full ? { className: 'meta-full' } : {}, el('dt', { textContent: l }), el('dd', { textContent: v })));
  list.hidden = false;
}

function invalidateAgvConnection(msg, clearHistory = true) {
  agvStaleMessage = msg; if (clearHistory) showAgvStatus(null);
  markAgvFeedbackUnknown(msg); setMsg('agv-connection-message', msg, 'error');
}
function matchesCurrentAgvConnection(res) {
  if (!Number.isInteger(res.connection_id) || res.connection_id === agvConfig.connection_id) {
    if (typeof res.session_connected === 'boolean') { agvConfig.session_connected = res.session_connected; if (!res.session_connected) markAgvFeedbackUnknown(res.message || 'AGV 连接已断开。'); }
    return true;
  }
  invalidateAgvConnection('当前 AGV 连接已在其他页面切换，请重新加载页面。');
  return false;
}

function applyAgvConfig(nextConfig, { preserveFeedback = false } = {}) {
  if (!['disconnected', 'agv'].includes(nextConfig.mode) || !Number.isInteger(nextConfig.connection_id)) throw new Error('AGV 运行配置无效。');
  agvConfig = nextConfig;
  const canConfigure = agvConfig.can_configure === true;
  agvStaleMessage = '';
  if (!preserveFeedback) {
    agvConfirmed.checked = false; showAgvStatus(null);
    setText(agvStatusMessage, agvConfig.session_connected || !canConfigure ? '请点击刷新状态' : '请先连接 AGV');
    showAgvTargetError(''); showAgvResult('发送站点调用或导航控制后，这里会显示执行结果。', 'idle', null, false);
  }
  setText('agv-endpoint', agvConfig.endpoint || '—');
  $('agv-connection-card').hidden = $('agv-stations-panel').hidden = !canConfigure;
  if (canConfigure) {
    agvConnectionFields.host.value = agvConfig.host || '';
    for (const k of agvPortKeys) agvConnectionFields[k].value = agvConfig[k];
    agvStationsInput.value = Array.isArray(agvConfig.stations) ? agvConfig.stations.join(', ') : '';
  }
  updateAgvControls();
}

async function connectAgv(e) {
  e.preventDefault();
  if (agvConnectButton.disabled || agvBusy !== null) return;
  const draft = { host: agvConnectionFields.host.value.trim(), stations: agvStationsDraft(), ...Object.fromEntries(agvPortKeys.map((k) => [k, agvConnectionFields[k].valueAsNumber])) };
  if (!isValidIPv4(draft.host)) return showFieldError('agv-connection-message', agvConnectionFields.host, '请输入有效的 AGV IPv4 地址。');
  for (const k of agvPortKeys) {
    const i = agvConnectionFields[k];
    if (!i.validity.valid) return showFieldError('agv-connection-message', i, `${i.labels[0].textContent}必须是 ${i.min}–${i.max} 范围内的整数。`, ['agv-connection-options']);
  }
  agvBusy = 'connect'; agvConfirmed.checked = false; setMsg('agv-settings-message', ''); setMsg('agv-connection-message', '正在建立 AGV TCP 连接并读取状态…'); updateAgvControls();
  try {
    await agvPoller.inflight;
    if (agvStaleMessage) return;
    showAgvStatus(null);
    const res = await requestJSON('/api/agv/connection', { ...draft, connection_id: agvConfig.connection_id });
    if (res.ok !== true) { if (matchesCurrentAgvConnection(res)) { const r = res.message || '无法连接 AGV。'; markAgvFeedbackUnknown(r); setMsg('agv-connection-message', r, 'error'); } return; }
    applyAgvConfig(res.config); showAgvStatus(res.status, res.sampled_at); $('agv-connection-options').open = false;
    setMsg('agv-connection-message', `已建立 AGV 连接 ${agvConfig.endpoint}。`, 'connected');
  } catch { invalidateAgvConnection('未收到 AGV 连接结果，请重新加载页面核对。', true); }
  finally { agvBusy = null; updateAgvControls(); }
}

async function saveAgvStations(e) {
  if (e) e.preventDefault();
  if (!agvConfig?.session_connected || agvBusy !== null || !isAgvStationsChanged()) return;
  agvBusy = 'settings'; setMsg('agv-settings-message', '正在保存常用站点…'); updateAgvControls();
  try {
    await agvPoller.inflight;
    if (agvStaleMessage) return;
    const res = await requestJSON('/api/agv/settings', { stations: agvStationsDraft(), connection_id: agvConfig.connection_id });
    if (res.ok !== true) { if (matchesCurrentAgvConnection(res)) setMsg('agv-settings-message', res.message || '保存站点失败。', 'error'); return; }
    applyAgvConfig(res.config, { preserveFeedback: true }); setMsg('agv-settings-message', '常用站点已更新（连接保持不断）。', 'connected');
  } catch { invalidateAgvConnection('未收到站点保存结果，请重新加载页面核对。', false); }
  finally { agvBusy = null; updateAgvControls(); }
}

async function readAgvStatus(auto) {
  try {
    const res = await requestJSON(auto ? `/api/agv/status?poll=1&connection_id=${agvConfig.connection_id}` : '/api/agv/status');
    if (!matchesCurrentAgvConnection(res) || (auto && res.ok && res.skipped)) return;
    if (res.ok !== true || !res.status || agvConfig.session_connected !== true) return markAgvFeedbackUnknown(res.message || (agvConfig.session_connected ? '读取 AGV 状态失败。' : 'AGV 连接已断开。'));
    showAgvStatus(res.status, res.sampled_at);
  } catch (err) { markAgvFeedbackUnknown(`工作台未能取得 AGV 刷新结果。${err.message}`); }
}

async function refreshAgvStatus() {
  if (agvRefreshButton.disabled) return;
  agvBusy = 'status'; setText(agvStatusMessage, agvConfig.session_connected ? '正在读取测试车辆状态…' : '正在连接测试车辆并读取状态…'); updateAgvControls();
  try { await agvPoller.inflight; if (!agvStaleMessage && (agvConfig.session_connected || !agvConfig.can_configure)) await readAgvStatus(false); }
  finally { agvBusy = null; updateAgvControls(); }
}

async function disconnectAgv() {
  if (agvDisconnectButton.disabled) return;
  agvBusy = 'disconnect'; updateAgvControls();
  try {
    await agvPoller.inflight;
    if (agvStaleMessage || !agvConfig.session_connected) return;
    const res = await requestJSON('/api/agv/disconnect', { connection_id: agvConfig.connection_id });
    if (res.ok === true) { agvConfig = res.config; setMsg('agv-connection-message', ''); markAgvFeedbackUnknown('AGV 连接已断开。'); }
    else if (matchesCurrentAgvConnection(res)) setText(agvStatusMessage, res.message || 'AGV 断开失败。');
  } catch { invalidateAgvConnection('未收到 AGV 断开结果，请重新加载页面核对。', false); }
  finally { agvBusy = null; updateAgvControls(); }
}

async function navigateAgv(e) {
  e.preventDefault();
  if (agvNavButton.disabled || agvBusy !== null) return;
  const targetIds = parseStationText(agvTargetInput.value);
  if (!targetIds.length || targetIds.length > 16) {
    showAgvTargetError(!targetIds.length ? '请填写至少一个目标站点 ID（例如 LM2）。' : '单次路径最多支持 16 个目标站点。');
    return agvTargetInput.focus();
  }
  const payload = { connection_id: agvConfig.connection_id, confirmed: agvConfirmed.checked, target_ids: targetIds };
  if (agvSourceInput.value.trim()) payload.source_id = agvSourceInput.value.trim();
  for (const [input, key, msg] of [[agvMaxSpeedInput, 'max_speed', '最大线速度必须在 0.05–3.0 m/s 之间。'], [agvAngleInput, 'angle', '目标朝向角必须在 −6.28 至 6.28 rad 之间。']]) {
    if (input.value !== '' || input.validity.badInput) {
      if (!input.validity.valid) { $('agv-nav-options').open = true; showAgvTargetError(msg); return input.focus(); }
      payload[key] = input.valueAsNumber;
    }
  }
  if (agvMethodSelect.value) payload.method = agvMethodSelect.value;

  showAgvTargetError(''); agvBusy = 'navigate'; showAgvResult('正在检查 AGV 安全状态并下发站点导航指令…', 'idle'); updateAgvControls();
  try {
    await agvPoller.inflight;
    if (agvStaleMessage || !agvConfig.session_connected || !agvConfirmed.checked) return showAgvResult('当前状态未确认，未发送导航指令。', 'rejected');
    const res = await requestJSON('/api/agv/navigate', payload);
    if (!matchesCurrentAgvConnection(res)) return showAgvResult(res.message || agvStaleMessage, 'rejected');
    if (res.ok !== true) return showAgvResult(res.message || '站点导航指令被拒绝。', 'rejected');
    agvRecentStations = uniqueStations([...targetIds, ...agvRecentStations]).slice(0, 12);
    showAgvResult(res.message || '已下发站点导航指令。', 'started', res);
    if (res.status && agvConfig.session_connected) showAgvStatus(res.status, res.sampled_at);
  } catch { showAgvResult('未收到 AGV 导航结果，请核对车辆实际状态。', 'unknown'); markAgvFeedbackUnknown('未收到 AGV 导航结果。'); }
  finally { agvConfirmed.checked = false; agvBusy = null; updateAgvControls(); }
}

async function sendAgvControl(action) {
  if (agvBusy !== null || !agvConfig?.session_connected) return;
  agvBusy = 'control'; updateAgvControls();
  try {
    await agvPoller.inflight;
    if (agvStaleMessage || !agvConfig.session_connected) return;
    const res = await requestJSON('/api/agv/control', { connection_id: agvConfig.connection_id, action });
    if (!matchesCurrentAgvConnection(res)) return showAgvResult(res.message || agvStaleMessage, 'rejected');
    showAgvResult(res.message || (res.ok ? '指令已执行。' : '指令执行失败。'), res.ok ? 'started' : 'rejected');
    if (res.status && agvConfig.session_connected) showAgvStatus(res.status, res.sampled_at);
  } catch { showAgvResult('未收到 AGV 控制响应，请核对车辆状态。', 'unknown'); markAgvFeedbackUnknown('未收到 AGV 控制响应。'); }
  finally { agvBusy = null; updateAgvControls(); }
}

$('agv-connection-form').addEventListener('submit', connectAgv);
$('agv-settings-form').addEventListener('submit', saveAgvStations);
for (const input of agvTcpInputs) input.addEventListener('input', () => { for (const f of agvTcpInputs) f.removeAttribute('aria-invalid'); agvConfirmed.checked = false; setMsg('agv-connection-message', ''); updateAgvControls(); });
agvStationsInput.addEventListener('input', () => { setMsg('agv-settings-message', ''); updateAgvControls(); });
agvStationsInput.addEventListener('change', () => { if (agvConfig?.session_connected && agvBusy === null && isAgvStationsChanged()) saveAgvStations(); });
$('agv-nav-form').addEventListener('submit', navigateAgv);
agvRefreshButton.addEventListener('click', refreshAgvStatus);
agvDisconnectButton.addEventListener('click', disconnectAgv);
agvAutoRefresh.addEventListener('change', updateAgvControls);
agvConfirmed.addEventListener('change', updateAgvControls);
agvTargetInput.addEventListener('input', () => showAgvTargetError(''));
for (const btn of agvControlButtons) btn.addEventListener('click', () => sendAgvControl(btn.dataset.agvAction));
document.addEventListener('visibilitychange', () => { updateControls(); updateAgvControls(); });

(async () => {
  const [r, a] = await Promise.allSettled([requestJSON('/api/config'), requestJSON('/api/agv/config')]);
  if (r.status === 'fulfilled') {
    try { applyConfig(r.value); } catch (err) { $('mode-tag').dataset.mode = 'error'; setText('mode-text', '配置不可用'); setMsg('blocked-reason', err.message); }
  } else {
    $('mode-tag').dataset.mode = 'error'; setText('mode-text', '配置不可用');
    setText('mode-description', '请确认本地服务已运行，再重新打开页面。'); setMsg('blocked-reason', r.reason?.message || '无法读取启动配置。');
  }
  if (a.status === 'fulfilled') {
    try { applyAgvConfig(a.value); if (a.value.mode === 'agv' && config?.mode === 'disconnected') setActiveTab('agv'); }
    catch (err) { $('agv-mode-tag').dataset.mode = 'error'; setText('agv-mode-text', '配置不可用'); setMsg('agv-blocked-reason', err.message); }
  } else {
    $('agv-mode-tag').dataset.mode = 'error'; setText('agv-mode-text', '配置不可用'); setMsg('agv-blocked-reason', a.reason?.message || '无法读取 AGV 配置。');
  }
})();
