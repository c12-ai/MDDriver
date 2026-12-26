'use strict';

/** @import {RobotControl} from "../../types/controls" */
/** @import {RobotConfig, AgvConfig, ArmFeedback, AgvFeedback, ManualEntry, RegisterWrite,
 * Step, Navigation, Reply, DeviceResponse} from "../../types/devices" */
/** @template {string} Id @param {Id} id */
function element(id) {
  const node = document.getElementById(id);
  if (!node) throw new Error(`页面缺少控件 ${id}`);
  return /** @type {RobotControl<Id>} */ (node);
}
const routeItemsList = element('route-items-list');
const addRouteButton = element('add-route-button');
const confirmation = element('confirmed');
const startButton = element('start-button');
const manualWriteType = element('manual-write-type');
const manualWriteAddressLabel = element('manual-write-address-label');
const manualWriteAddress = element('manual-write-address');
const manualWriteValue = element('manual-write-value');
const manualWriteBool = element('manual-write-bool');
const manualWriteButton = element('manual-write-button');
const manualWriteAddressHelp = element('manual-write-address-help');
/** @type {ManualEntry[]} */
const manualWriteHistory = [];
const refreshButton = element('refresh-button');
const disconnectButton = element('disconnect-button');
const autoRefresh = element('auto-refresh');
const exclusiveWord = element('exclusive-control-word');
const statusMessage = element('status-message');
const connectButton = element('connect-button');
const saveSettingsButton = element('save-settings-button');
const connectionFields = {
  host: element('robot-ip'),
  port: element('robot-port'),
  unit_id: element('robot-unit'),
  plan_id: element('robot-plan'),
  route_index: element('robot-route-index'),
};
const tcpInputs = [connectionFields.host, connectionFields.port];
/** @type {(keyof typeof connectionFields)[]} */
const settingsNumbers = ['unit_id', 'plan_id', 'route_index'];
const ioFields = {
  inputs: {
    start: element('io-start'),
    allow_move: element('io-allow-move'),
    validate: element('io-validate'),
    motor_on: element('io-motor-on'),
    clear_error: element('io-clear-error'),
  },
  outputs: {
    safety_ok: element('io-safety-ok'),
    remote: element('io-remote'),
    request: element('io-request'),
    running: element('io-running'),
    paused: element('io-paused'),
    fault: element('io-fault'),
    motor: element('io-motor'),
  },
};
const settingsInputs = [
  exclusiveWord,
  connectionFields.unit_id,
  connectionFields.plan_id,
  connectionFields.route_index,
  ...Object.values(ioFields.inputs),
  ...Object.values(ioFields.outputs),
];

const statusFields = {
  remote: [['已启用', 'positive'], ['未启用', 'attention']],
  safety_ok: [['已解除', 'positive'], ['未解除', 'negative']],
  motor: [['已打开', 'positive'], ['已关闭', 'neutral']],
  request: [['有效', 'attention'], ['未激活', 'neutral']],
  running: [['运行中', 'positive'], ['未运行', 'neutral']],
  paused: [['已暂停', 'attention'], ['未暂停', 'neutral']],
  fault: [['有故障', 'negative'], ['无故障', 'positive']],
};

/** @type {Record<string,string>} */
const stepLabels = { ok: '已完成', error: '失败', pending: '未执行' };
/** @type {RobotConfig|null} */
let config = null;
/** @type {string|null} */
let busy = null;
let unknownOutcome = false;
let staleConnectionMessage = '';
/** @type {ArmFeedback|null} */
let lastFeedback = null;
let lastFeedbackTime = '';
let feedbackCurrent = false;
/** @type {number|null} */
let pollTimer = null;
/** @type {Promise<void>|null} */
let pollRequest = null;
let activeTab = 'robot';
let nextRouteRowId = 1;
/** @type {{id:number, primary:boolean, type:string, index:number|'', value:string|boolean}[]} */
let routeItems = [{ id: 0, primary: true, type: 'int', index: 3, value: '' }];

/** @param {string} type */
function ioMetaForType(type) {
  if (type === 'bool') return { label: 'BitIn 编号', prefix: 'BitIn', max: 255 };
  if (type === 'float') return { label: 'FloatIn 编号', prefix: 'FloatIn', max: 31 };
  return { label: 'IntIn 编号', prefix: 'IntIn', max: 15 };
}

/** @param {string} type @param {number} index */
function ioIndexToAddress(type, index) {
  if (type === 'bool') return 64 + index;
  if (type === 'float') return 52 + 2 * index;
  return 20 + 2 * index;
}

function configuredHandshakeBits() {
  const bits = new Set();
  const inputs = config?.inputs;
  if (inputs && typeof inputs === 'object') {
    for (const bit of Object.values(inputs)) {
      if (Number.isInteger(bit)) bits.add(bit);
    }
  } else {
    for (const bit of [0, 2, 3, 4, 6]) bits.add(bit);
  }
  return bits;
}

/** @param {string} type @param {number} index */
function describeWriteIndex(type, index, { isStartRoute = false } = {}) {
  const meta = ioMetaForType(type);
  if (!Number.isInteger(index) || index < 0 || index > meta.max) {
    return `请输入 0–${meta.max} 的 ${type} 编号（${meta.prefix}0–${meta.max}）。`;
  }
  const address = ioIndexToAddress(type, index);
  if (type === 'bool') {
    const base = `bool ${index}（mTBitIn${index}）→ FC05 · 线圈 ${address}（HR[${4 + Math.floor(index / 16)}] bit ${index % 16}）`;
    if (isStartRoute && configuredHandshakeBits().has(index)) {
      return `${base} · 与启动握手控制位冲突`;
    }
    return base;
  }
  if (type === 'int') {
    const base = `int ${index}（mTIntIn${index}）→ FC10 · HR ${address}–${address + 1}（有符号 32 位整数，低字在前）`;
    if (isStartRoute && index === 0) {
      return `${base} · IntIn0 为工程 ID，启动路由不可占用`;
    }
    return base;
  }
  return `float ${index}（mTFloatIn${index}）→ FC10 · HR ${address}–${address + 1}（32 位浮点，低字在前）`;
}

/** @param {string} type */
function defaultIndexForType(type) {
  const used = new Set(routeItems.filter((item) => item.type === type).map((item) => Number(item.index)));
  if (type === 'int') {
    const start = config && Number.isInteger(config.route_index) ? config.route_index : 3;
    for (let idx = start; idx <= 15; idx += 1) {
      if (!used.has(idx)) return idx;
    }
    for (let idx = 1; idx <= 15; idx += 1) {
      if (!used.has(idx)) return idx;
    }
    return 1;
  }
  if (type === 'float') {
    for (let idx = 0; idx <= 31; idx += 1) {
      if (!used.has(idx)) return idx;
    }
    return 0;
  }
  const reserved = configuredHandshakeBits();
  for (let idx = 1; idx <= 255; idx += 1) {
    if (!used.has(idx) && !reserved.has(idx)) return idx;
  }
  return 1;
}

function syncRouteItemsDisabled() {
  const locked = Boolean(staleConnectionMessage || unknownOutcome);
  const disabled = locked || busy !== null;
  addRouteButton.disabled = disabled || routeItems.length >= 32;
  for (const el of routeItemsList.querySelectorAll('input, select')) {
    if (el instanceof HTMLInputElement || el instanceof HTMLSelectElement) el.disabled = disabled;
  }
  for (const btn of routeItemsList.querySelectorAll('.route-remove-button')) {
    if (btn instanceof HTMLButtonElement) btn.disabled = disabled || routeItems.length <= 1;
  }
}

function renderRouteItems() {
  const locked = Boolean(staleConnectionMessage || unknownOutcome);
  const disabled = locked || busy !== null;
  routeItemsList.replaceChildren();
  addRouteButton.disabled = disabled || routeItems.length >= 32;

  routeItems.forEach((item, idx) => {
    const card = document.createElement('div');
    card.className = 'route-item';

    const row = document.createElement('div');
    row.className = 'route-item-row';

    // Type selector
    const typeField = document.createElement('div');
    typeField.className = 'field';
    const typeLabel = document.createElement('label');
    const typeId = `route-type-${item.id}`;
    typeLabel.htmlFor = typeId;
    typeLabel.textContent = idx === 0 ? '类型（主路由）' : `类型 #${idx + 1}`;
    const typeSelect = document.createElement('select');
    typeSelect.id = typeId;
    typeSelect.disabled = disabled;
    for (const [val, text] of [['int', 'int'], ['bool', 'bool'], ['float', 'float']]) {
      const opt = document.createElement('option');
      opt.value = val;
      opt.textContent = text;
      if (item.type === val) opt.selected = true;
      typeSelect.append(opt);
    }
    typeField.append(typeLabel, typeSelect);

    // Logical IO channel index input (e.g. int 1, bool 1, float 0)
    const meta = ioMetaForType(item.type);
    const addrField = document.createElement('div');
    addrField.className = 'field';
    const addrLabel = document.createElement('label');
    const addrId = `route-idx-${item.id}`;
    addrLabel.htmlFor = addrId;
    addrLabel.textContent = meta.label;
    const addrInput = document.createElement('input');
    addrInput.id = addrId;
    addrInput.type = 'number';
    addrInput.min = '0';
    addrInput.max = String(meta.max);
    addrInput.step = '1';
    addrInput.required = true;
    addrInput.autocomplete = 'off';
    addrInput.value = item.index === '' ? '' : String(item.index);
    addrInput.disabled = disabled;
    addrField.append(addrLabel, addrInput);

    // Value input or bool select
    const valField = document.createElement('div');
    valField.className = 'field';
    const valLabel = document.createElement('label');
    const valId = `route-val-${item.id}`;
    valLabel.htmlFor = valId;
    valLabel.textContent = '路由值';
    /** @type {HTMLInputElement|HTMLSelectElement} */
    let valControl;
    if (item.type === 'bool') {
      valControl = document.createElement('select');
      valControl.id = valId;
      valControl.disabled = disabled;
      for (const [val, text] of [['true', 'True (1)'], ['false', 'False (0)']]) {
        const opt = document.createElement('option');
        opt.value = val;
        opt.textContent = text;
        if (String(Boolean(item.value)) === val) opt.selected = true;
        valControl.append(opt);
      }
      valControl.addEventListener('change', () => {
        item.value = valControl.value === 'true';
        showRouteError('');
      });
    } else {
      valControl = document.createElement('input');
      valControl.id = valId;
      valControl.type = 'number';
      valControl.step = item.type === 'int' ? '1' : 'any';
      valControl.required = true;
      valControl.autocomplete = 'off';
      valControl.placeholder = item.type === 'int' ? '输入整数' : '输入浮点数';
      valControl.value = item.value === '' ? '' : String(item.value);
      valControl.disabled = disabled;
      valControl.addEventListener('input', () => {
        item.value = valControl.value;
        showRouteError('');
      });
    }
    valField.append(valLabel, valControl);

    // Remove button
    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.className = 'route-remove-button';
    removeBtn.textContent = '×';
    removeBtn.title = '移除该路由项';
    removeBtn.disabled = disabled || routeItems.length <= 1;
    removeBtn.addEventListener('click', () => {
      if (routeItems.length <= 1) return;
      routeItems = routeItems.filter((entry) => entry.id !== item.id);
      showRouteError('');
      renderRouteItems();
    });

    const hint = document.createElement('span');
    hint.className = 'route-item-hint';
    hint.textContent = describeWriteIndex(item.type, Number(item.index), { isStartRoute: true });

    typeSelect.addEventListener('change', () => {
      const nextType = typeSelect.value;
      item.type = nextType;
      item.primary = false;
      item.index = defaultIndexForType(nextType);
      item.value = nextType === 'bool' ? true : '';
      showRouteError('');
      renderRouteItems();
    });

    addrInput.addEventListener('input', () => {
      item.primary = false;
      item.index = addrInput.value === '' ? '' : addrInput.valueAsNumber;
      hint.textContent = describeWriteIndex(item.type, addrInput.valueAsNumber, { isStartRoute: true });
      showRouteError('');
    });

    row.append(typeField, addrField, valField, removeBtn);
    card.append(row, hint);
    routeItemsList.append(card);
  });
}

/**
 * @param {string} type
 * @param {number|string} rawIndex
 * @param {string|boolean} rawValue
 * @param {string|boolean} boolValue
 */
function parseWritePayloadFromValues(type, rawIndex, rawValue, boolValue) {
  const meta = ioMetaForType(type);
  if (!/^\d+$/.test(String(rawIndex).trim())) {
    return { error: `请输入 0–${meta.max} 的 ${type} 编号（${meta.prefix}0–${meta.max}）。` };
  }
  const index = Number(rawIndex);
  if (!Number.isInteger(index) || index < 0 || index > meta.max) {
    return { error: `${type} 编号（${meta.prefix}）必须在 0–${meta.max} 之间。` };
  }
  if (type === 'bool') {
    return { item: { type: 'bool', index, value: Boolean(boolValue) } };
  }
  const text = String(rawValue ?? '').trim();
  if (type === 'int') {
    if (!/^-?\d+$/.test(text)) {
      return { error: 'int 值必须是 −2147483648 到 2147483647 之间的整数。' };
    }
    const parsed = Number(text);
    if (!Number.isInteger(parsed) || parsed < -2147483648 || parsed > 2147483647) {
      return { error: 'int 值必须是 −2147483648 到 2147483647 之间的整数。' };
    }
    return { item: { type: 'int', index, value: parsed } };
  }
  if (text === '' || !Number.isFinite(Number(text)) || Math.abs(Number(text)) > 3.4028234663852886e38) {
    return { error: 'float 值必须是有限的 32 位浮点数。' };
  }
  return { item: { type: 'float', index, value: Number(text) } };
}

/** @param {string} message */
function showManualWriteMessage(message, state = '') {
  const field = element('manual-write-message');
  field.textContent = message;
  field.dataset.state = state;
  field.hidden = !message;
}

function updateManualWriteUI() {
  const type = manualWriteType.value;
  const isBool = type === 'bool';
  const meta = ioMetaForType(type);
  manualWriteAddressLabel.textContent = `${meta.label}（0–${meta.max}）`;
  manualWriteAddress.max = String(meta.max);
  manualWriteValue.hidden = isBool;
  manualWriteBool.hidden = !isBool;
  if (!isBool) {
    manualWriteValue.step = type === 'int' ? '1' : 'any';
    manualWriteValue.placeholder = type === 'int' ? '输入整数，如 3' : '输入浮点数，如 1.25';
  }
  manualWriteAddressHelp.textContent = describeWriteIndex(type, manualWriteAddress.valueAsNumber);
}

function renderManualWriteHistory() {
  const wrap = element('manual-write-history');
  const body = element('manual-write-rows');
  body.replaceChildren();
  wrap.hidden = manualWriteHistory.length === 0;
  for (const rowData of manualWriteHistory) {
    const tr = body.insertRow();
    tr.insertCell().textContent = rowData.time;
    tr.insertCell().textContent = rowData.function;
    tr.insertCell().textContent = rowData.addrText;
    tr.insertCell().textContent = rowData.valueText;
    tr.insertCell().textContent = rowData.wordsText;
    tr.insertCell().textContent = rowData.ok ? '已收到' : `失败：${rowData.error}`;
  }
}

function settingsDraft() {
  return {
    unit_id: connectionFields.unit_id.valueAsNumber,
    plan_id: connectionFields.plan_id.valueAsNumber,
    route_index: connectionFields.route_index.valueAsNumber,
    exclusive_control_word: exclusiveWord.checked,
    inputs: bitDraft(ioFields.inputs),
    outputs: bitDraft(ioFields.outputs),
  };
}

function connectionDraft() {
  return {
    host: connectionFields.host.value.trim(),
    port: connectionFields.port.valueAsNumber,
    ...settingsDraft(),
  };
}

/** @param {Record<string,HTMLInputElement>} fields @returns {Record<string,number|null>} */
function bitDraft(fields) {
  return Object.fromEntries(Object.entries(fields).map(([key, input]) =>
    [key, input.value === '' ? null : input.valueAsNumber]));
}

/** @param {Record<string,unknown>} draft @param {Record<string,unknown>} selected */
function sameSettings(draft, selected) {
  return Object.entries(draft).every(([key, value]) => selected?.[key] === value);
}

function isRobotSettingsChanged() {
  if (!config || config.mode !== 'robot' || config.can_configure !== true) return false;
  const { inputs, outputs, ...settings } = settingsDraft();
  return !(
    sameSettings(settings, config) &&
    sameSettings(inputs, config.inputs) &&
    sameSettings(outputs, config.outputs)
  );
}

function updateControls() {
  const canConfigure = config?.can_configure === true;
  const configured = config?.mode === 'robot';
  const connected = config?.session_connected === true;
  const settingsChanged = isRobotSettingsChanged();
  const locked = Boolean(staleConnectionMessage || unknownOutcome);
  const available = connected && feedbackCurrent && config?.exclusive_control_word === true &&
    config.start_allowed === true && !settingsChanged && !locked;
  const canEdit = config?.can_reconfigure ?? !(configured && config?.blocked_reason);
  const editingTcp = canConfigure && !connected && busy === null && canEdit && !locked;
  const editingSettings = canConfigure && busy === null && canEdit && !locked;

  for (const input of tcpInputs) input.disabled = !editingTcp;
  connectButton.disabled = !editingTcp;
  connectButton.textContent = busy === 'connect' ? '正在连接…' : (connected ? '已连接' : '连接机器人');

  for (const input of settingsInputs) input.disabled = !editingSettings;
  saveSettingsButton.hidden = !connected;
  saveSettingsButton.disabled = !connected || !editingSettings || !settingsChanged;
  saveSettingsButton.textContent = busy === 'settings' ? '正在应用…' : '应用参数';

  confirmation.disabled = !available || busy !== null;
  startButton.disabled = confirmation.disabled || !confirmation.checked;

  const canManualWrite = connected && config?.manual_write_allowed === true && !locked && busy === null;
  manualWriteType.disabled = !canManualWrite;
  manualWriteAddress.disabled = !canManualWrite;
  manualWriteValue.disabled = !canManualWrite;
  manualWriteBool.disabled = !canManualWrite;
  manualWriteButton.disabled = !canManualWrite;
  manualWriteButton.textContent = busy === 'write' ? '正在写入…' : '发送写入';
  syncRouteItemsDisabled();
  updateManualWriteUI();
  refreshButton.disabled = !configured || (!connected && canConfigure) ||
    busy !== null || Boolean(staleConnectionMessage);
  disconnectButton.hidden = !connected;
  disconnectButton.disabled = !connected || busy !== null || Boolean(staleConnectionMessage);
  if (config) {
    element('mode-tag').dataset.mode = connected ? 'robot' : 'disconnected';
    element('mode-text').textContent = connected ? '已连接' : (configured ? '已断开' : '待连接');
  }
  element('start-button-text').textContent = busy === 'start' ? '正在启动…' : '启动机器人';

  const block = staleConnectionMessage ||
    (unknownOutcome && '启动结果未确认。核对当前状态后再恢复操作。') ||
    (connected && settingsChanged && '运行参数已修改，请点击「应用参数」使其生效（不会断开 TCP）。') ||
    config?.blocked_reason ||
    (connected && !feedbackCurrent && '当前反馈未知，请先成功读取状态。') ||
    (!connected && (canConfigure ? '请先连接机器人。' : '请先刷新状态建立连接。')) || '';
  showBlockedReason(block);
  schedulePoll(activeTab === 'robot' && config?.supports_status_poll === true && connected &&
    !staleConnectionMessage && !busy && !document.hidden && autoRefresh.checked);
}

/** @param {boolean} enabled */
function schedulePoll(enabled) {
  if (!enabled) {
    if (pollTimer !== null) clearTimeout(pollTimer);
    pollTimer = null;
  } else if (pollTimer === null && pollRequest === null) {
    pollTimer = setTimeout(() => {
      pollTimer = null;
      if (document.hidden) return;
      pollRequest = readStatus(true).finally(() => {
        pollRequest = null;
        updateControls();
      });
    }, 1000);
  }
}

/** @param {string} message */
function showBlockedReason(message) {
  const reason = element('blocked-reason');
  reason.textContent = message;
  reason.hidden = !message;
}

/** @param {string} message */
function showRouteError(message) {
  const error = element('route-error');
  error.textContent = message;
  error.hidden = !message;
}

/** @param {string} message */
function showConnectionMessage(message, state = '') {
  const field = element('connection-message');
  field.textContent = message;
  field.dataset.state = state;
  field.hidden = !message;
}

/** @param {string} message */
function showSettingsMessage(message, state = '') {
  const field = element('settings-message');
  field.textContent = message;
  field.dataset.state = state;
  field.hidden = !message;
}

function showRouteRegisterPreview() {
  const index = connectionFields.route_index.valueAsNumber;
  const register = 20 + 2 * index;
  element('route-preview').textContent = Number.isInteger(index) && index >= 2 && index <= 15
    ? `按 v2.0.0 地址表，工程 ID（IntIn0）固定写 HR 20–21，路由 mTIntIn${index} 写 HR ${register}–${register + 1}。`
    : '请输入 2–15 范围内的路由变量编号。';
}

/** @type {Record<string,string>} */
const inputLabels = { clear_error: '清错', motor_on: '电机使能', validate: '确认方案',
  allow_move: '允许运动', start: '启动' };

function showControlPreview() {
  const preview = element('control-inputs-preview');
  const groups = new Map();
  for (const [name, bit] of Object.entries(bitDraft(ioFields.inputs))) {
    if (bit === null || !Number.isInteger(bit) || bit < 0 || bit > 255) continue;
    const address = 4 + Math.floor(bit / 16);
    if (!groups.has(address)) groups.set(address, []);
    groups.get(address).push(`${inputLabels[name]} bit ${bit % 16}`);
  }
  const lines = Array.from(groups).sort(([a], [b]) => a - b)
    .map(([address, signals]) => `HR[${address}]（${signals.join('、')}）`);
  preview.textContent = lines.length ? `FC10 整字写入 ${lines.join('、')}。` : '请填写控制输入位号。';
}

/** @param {ArmFeedback|null|undefined} status @param {number|null} [sampledAt] */
function showStatus(status, sampledAt) {
  lastFeedback = status ?? null;
  feedbackCurrent = Boolean(status);
  const received = typeof sampledAt === 'number' && Number.isFinite(sampledAt) ? new Date(sampledAt * 1000) : new Date();
  lastFeedbackTime = status ? received.toLocaleTimeString('zh-CN', {hour12: false}) : '';
  renderFeedback();
  statusMessage.dataset.state = status ? 'current' : 'unknown';
  if (status) statusMessage.textContent = `读取于 ${lastFeedbackTime}`;
}

/** @param {string} reason */
function markFeedbackUnknown(reason) {
  feedbackCurrent = false;
  confirmation.checked = false;
  renderFeedback();
  statusMessage.dataset.state = 'stale';
  const last = lastFeedback ? `上次成功读取于 ${lastFeedbackTime}。` : '尚无有效读数。';
  statusMessage.textContent = `当前反馈未知。 ${reason} ${last}`;
}

function renderFeedback() {
  const status = lastFeedback;
  const historical = status !== null && !feedbackCurrent;
  for (const [name, values] of Object.entries(statusFields)) {
    const value = status?.[/** @type {keyof typeof statusFields} */ (name)];
    const [label, state] = typeof value === 'boolean' ? values[value ? 0 : 1] : ['未知', 'unknown'];
    const field = element(`status-${name}`);
    field.textContent = historical ? `上次${label}` : label;
    field.dataset.state = historical ? 'stale' : state;
    const bit = config?.outputs?.[name];
    if (typeof value === 'boolean' && typeof bit === 'number' && Number.isInteger(bit)) {
      const address = 202 + Math.floor(bit / 16);
      const word = status?.registers?.[address];
      const source = document.createElement('small');
      source.className = 'signal-source';
      source.textContent = `BitOut${bit} · HR[${address}] bit ${bit % 16}`;
      if (word !== undefined && Number.isInteger(word)) source.textContent += ` = ${(word >>> (bit % 16)) & 1}`;
      field.append(source);
    }
  }

  const planField = element('status-plan_id');
  planField.textContent = status && Number.isInteger(status.plan_id)
    ? `${historical ? '上次 ' : ''}${status.plan_id}` : (status ? '未读取' : '未知');
  planField.dataset.state = historical ? 'stale' : (status ? 'neutral' : 'unknown');

  const words = Object.entries(status?.registers ?? {});
  element('register-details').hidden = words.length === 0;
  const summary = element('register-details').querySelector('summary');
  if (summary) summary.textContent = historical
    ? `上次成功读取的原始反馈 · ${lastFeedbackTime}` : '本次读取的原始反馈';
  element('register-values').textContent = words.map(([address, word]) =>
    `FC03 · HR[${address}]  ${hexWord(word)}`).join('\n');

}

/** @param {number} word */
function hexWord(word) {
  return `0x${word.toString(16).toUpperCase().padStart(4, '0')}`;
}

/** @param {RegisterWrite[]} [writes] */
function showRegisterWrites(writes) {
  const body = element('register-write-rows');
  body.replaceChildren();
  element('register-write-log').hidden = !Array.isArray(writes);
  if (!Array.isArray(writes)) return;
  if (writes.length === 0) {
    const cell = body.insertRow().insertCell();
    cell.colSpan = 4;
    cell.textContent = '本次启动未下发寄存器写请求。';
    return;
  }
  for (const write of writes) {
    const row = body.insertRow();
    row.insertCell().textContent = String(write.elapsed_ms);
    if (write.function === 'FC05') {
      const target = write.io_name ? `${write.io_name}（线圈 ${write.address}）` : `FC05 线圈 ${write.address}`;
      row.insertCell().textContent = target;
      row.insertCell().textContent = write.value ? 'True (0xFF00)' : 'False (0x0000)';
    } else {
      const end = write.address + write.words.length - 1;
      const regText = end === write.address ? `HR ${write.address}` : `HR ${write.address}–${end}`;
      row.insertCell().textContent = write.io_name ? `${write.io_name}（${regText}）` : regText;
      row.insertCell().textContent = write.words.map(hexWord).join(' ');
    }
    row.insertCell().textContent = write.acknowledged ? '已收到' : '未确认';
  }
}

/**
 * @param {string} message
 * @param {string} outcome
 * @param {Step[]} [steps]
 * @param {RegisterWrite[]} [registerWrites]
 */
function showResult(message, outcome, steps = [], registerWrites) {
  showRegisterWrites(registerWrites);
  const result = element('result-message');
  result.dataset.state = outcome;
  result.textContent = message;

  const list = element('result-steps');
  list.replaceChildren();
  for (const step of steps) {
    const item = document.createElement('li');
    const label = document.createElement('span');
    const state = document.createElement('span');
    label.textContent = step.label;
    state.className = 'step-state';
    state.dataset.state = step.state;
    state.textContent = stepLabels[step.state] ?? '状态未知';
    item.append(label, state);
    list.append(item);
  }
  list.hidden = steps.length === 0;
}

/**
 * @template {string} Path
 * @param {Path} path
 * @param {RequestInit} [options]
 * @returns {Promise<DeviceResponse<Path>>}
 */
async function requestJSON(path, options) {
  const response = await fetch(path, { cache: 'no-store', ...options });
  const payload = await response.json();
  if (!payload || typeof payload !== 'object') {
    throw new Error('服务返回了无效响应。');
  }
  return payload;
}

/** @param {string} message */
function invalidateConnection(message, clearHistory = true) {
  showRegisterWrites();
  staleConnectionMessage = message;
  // An unconfirmed target must not inherit a different robot's history.
  if (clearHistory) showStatus(null);
  markFeedbackUnknown(message);
  showConnectionMessage(message, 'error');
}

/** @param {Reply} response */
function matchesCurrentConnection(response) {
  if (!config) return false;
  if (!Number.isInteger(response.connection_id) || response.connection_id === config.connection_id) {
    if (typeof response.session_connected === 'boolean') {
      config.session_connected = response.session_connected;
      if (!response.session_connected) {
        markFeedbackUnknown(response.message || '连接已断开。');
      }
    }
    return true;
  }

  invalidateConnection('当前连接已在其他页面切换，请重新加载页面。');
  return false;
}

/** @param {RobotConfig} nextConfig */
function applyConfig(nextConfig, { preserveFeedback = false } = {}) {
  if (nextConfig.supports_register_io !== true) {
    throw new Error('当前端口运行的是旧版工作台服务。请打开新版保持寄存器工作台的网址。');
  }
  if (!['disconnected', 'robot'].includes(nextConfig.mode) || !Number.isInteger(nextConfig.connection_id)) {
    throw new Error('运行配置无效。');
  }

  config = nextConfig;
  element('auto-refresh-option').hidden = config.supports_status_poll !== true;
  const connected = config.mode === 'robot';
  const canConfigure = config.can_configure === true;
  staleConnectionMessage = '';
  confirmation.checked = false;
  if (!preserveFeedback) {
    showStatus(null);
    statusMessage.textContent = config.session_connected || !canConfigure
      ? '请点击刷新状态'
      : '请先连接机器人';
    showRouteError('');
    showResult('发起启动后，这里会显示执行步骤和结果。', 'idle');
  }
  if (Number.isInteger(config.route_index) && routeItems.length > 0 && routeItems[0].primary && routeItems[0].type === 'int') {
    routeItems[0].index = config.route_index;
  }
  renderRouteItems();

  element('mode-description').textContent = connected
    ? (config.start_allowed ? '启动操作将向当前机器人发送请求。' : '当前仅提供状态读取。')
    : '连接机器人后，可填写路由值并启动。';
  element('endpoint').textContent = config.endpoint || '—';
  element('plan-id').textContent = connected ? String(config.plan_id) : '—';
  element('route-address').textContent = connected && Number.isInteger(config.route_address)
    ? `${config.route_address}–${config.route_address + 1}`
    : '—';
  const routeIndex = element('route-index');
  routeIndex.hidden = !connected || !Number.isInteger(config.route_index);
  routeIndex.textContent = routeIndex.hidden ? '' : `mTIntIn${config.route_index}`;
  element('confirmation').hidden = !connected;
  const registers = config.control_addresses;
  const addressText = Array.isArray(registers) && registers.length ? ` ${registers.join('、')} ` : '';
  element('confirmation-text').textContent =
    `我已核对现场，确认写入控制字 HR${addressText}并启动方案 ${config.plan_id}。`;
  element('connection-card').hidden = !canConfigure;
  element('settings-card').hidden = !canConfigure;

  if (canConfigure) {
    for (const [key, input] of Object.entries(connectionFields)) input.value = String(config[key]);
    exclusiveWord.checked = config.exclusive_control_word === true;
    showRouteRegisterPreview();
    for (const [direction, fields] of Object.entries(ioFields)) {
      for (const [key, input] of Object.entries(fields)) input.value = String(config[direction === 'inputs' ? 'inputs' : 'outputs'][key] ?? '');
    }
    showControlPreview();
  }

  updateControls();
}

/** @param {ReturnType<typeof connectionDraft>} data */
async function submitConnection(data) {
  if (!config) return;
  busy = 'connect';
  confirmation.checked = false;
  showSettingsMessage('');
  showConnectionMessage('正在建立 TCP 连接，建连后等待 3 秒再读取状态…');
  updateControls();

  try {
    await pollRequest;
    if (staleConnectionMessage) return;
    showStatus(null);
    const payload = { ...data, connection_id: config.connection_id };
    const response = await requestJSON('/api/connection', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (response.ok !== true) {
      if (matchesCurrentConnection(response)) {
        const reason = response.message || '无法连接机器人。';
        markFeedbackUnknown(reason);
        showConnectionMessage(reason, 'error');
      }
      return;
    }

    applyConfig(response.config);
    showStatus(response.status, response.sampled_at);
    element('io-options').open = false;
    showConnectionMessage(`已建立 TCP 连接 ${config.host}:${config.port}（如需更换 IP 或端口请先断开连接）。`, 'connected');
  } catch {
    invalidateConnection('未收到连接结果，请重新加载页面核对当前目标。', true);
  } finally {
    busy = null;
    updateControls();
  }
}

/** @param {typeof showInvalidSetting} showError */
function validateRobotSettings(showError) {
  const invalidNumber = settingsNumbers.find((key) => !connectionFields[key].validity.valid);
  if (invalidNumber) {
    const input = connectionFields[invalidNumber];
    const label = input.labels?.[0]?.textContent || input.id;
    showError(input, `${label}必须是 ${input.min}–${input.max} 范围内的整数。`);
    return false;
  }

  for (const [direction, fields] of Object.entries(ioFields)) {
    const label = direction === 'inputs' ? '控制输入（mTBitIn）' : '状态反馈（mTBitOut）';
    const used = new Set();
    for (const input of Object.values(fields)) {
      if (!input.required && input.value === '' && !input.validity.badInput) continue;
      if (!input.validity.valid) {
        showError(input, `${label}位号必须是 0–255 的整数。`, 'io-options');
        return false;
      }
      const bit = input.valueAsNumber;
      if (used.has(bit)) {
        showError(input, `${label}位号不能重复。`, 'io-options');
        return false;
      }
      used.add(bit);
    }
  }
  return true;
}

/** @param {Event} event */
function connectRobot(event) {
  event.preventDefault();
  if (connectButton.disabled || busy !== null) return;

  const draft = connectionDraft();
  const octets = draft.host.split('.');
  if (octets.length !== 4 || octets.some((part) => !/^(?:0|[1-9]\d{0,2})$/.test(part) || Number(part) > 255)) {
    showInvalidSetting(connectionFields.host, '请输入有效的机器人 IPv4 地址。');
    return;
  }
  if (!connectionFields.port.validity.valid) {
    showInvalidSetting(connectionFields.port, '端口必须是 1–65535 范围内的整数。');
    return;
  }
  if (!validateRobotSettings(showInvalidSettingsField)) return;

  void submitConnection(draft);
}

/** @param {ReturnType<typeof settingsDraft>} data */
async function submitSettings(data) {
  if (!config) return;
  busy = 'settings';
  confirmation.checked = false;
  showSettingsMessage('正在应用运行参数…');
  updateControls();

  try {
    await pollRequest;
    if (staleConnectionMessage) return;
    const response = await requestJSON('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...data, connection_id: config.connection_id }),
    });
    if (response.ok !== true) {
      if (matchesCurrentConnection(response)) {
        const reason = response.message || '应用参数失败。';
        showSettingsMessage(reason, 'error');
      }
      return;
    }

    applyConfig(response.config, { preserveFeedback: true });
    if (response.status) {
      showStatus(response.status, response.sampled_at);
    }
    showSettingsMessage('参数已更新（TCP 连接保持不断）。', 'connected');
  } catch {
    invalidateConnection('未收到参数更新结果，请重新加载页面核对。', false);
  } finally {
    busy = null;
    updateControls();
  }
}

/** @param {Event} [event] */
function saveRobotSettings(event) {
  if (event) event.preventDefault();
  if (!config?.session_connected || busy !== null || !isRobotSettingsChanged()) return;
  if (!validateRobotSettings(showInvalidSettingsField)) return;
  void submitSettings(settingsDraft());
}

/** @param {HTMLInputElement} input @param {string} message @param {'io-options'} [disclosure] */
function showInvalidSetting(input, message, disclosure) {
  if (disclosure) element(disclosure).open = true;
  showConnectionMessage(message, 'error');
  input.setAttribute('aria-invalid', 'true');
  input.focus();
}

/** @param {HTMLInputElement} input @param {string} message @param {'io-options'} [disclosure] */
function showInvalidSettingsField(input, message, disclosure) {
  if (disclosure) element(disclosure).open = true;
  showSettingsMessage(message, 'error');
  input.setAttribute('aria-invalid', 'true');
  input.focus();
}

async function refreshStatus() {
  if (!config) return;
  if (refreshButton.disabled) return;
  busy = 'status';
  statusMessage.textContent = config.session_connected
    ? '正在读取机器人状态…'
    : '正在连接机器人，建连后等待 3 秒再读取…';
  updateControls();

  try {
    await pollRequest;
    if (!staleConnectionMessage && (config.session_connected || !config.can_configure)) {
      await readStatus(false);
    }
  } finally {
    busy = null;
    updateControls();
  }
}

/** @param {boolean} automatic */
async function readStatus(automatic) {
  if (!config) return;
  const id = config.connection_id;
  /** @type {`/api/status${string}`} */
  const path = automatic
    ? `/api/status?poll=1&include_plan_id=1&connection_id=${id}`
    : '/api/status';
  try {
    const response = await requestJSON(path);
    if (!matchesCurrentConnection(response)) return;
    if (automatic && response.ok && response.skipped) return;
    if (response.ok !== true || !response.status || config.session_connected !== true) {
      markFeedbackUnknown(response.message || (config.session_connected ? '读取状态失败。' : '连接已断开。'));
      return;
    }

    showStatus(response.status, response.sampled_at);
  } catch (error) {
    markFeedbackUnknown(`工作台未能取得刷新结果。 ${(error instanceof Error ? error.message : String(error))}`);
  }
}

async function disconnectRobot() {
  if (disconnectButton.disabled) return;
  busy = 'disconnect';
  updateControls();

  try {
    await pollRequest;
    if (staleConnectionMessage || !config?.session_connected) return;
    const response = await requestJSON('/api/disconnect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ connection_id: config.connection_id }),
    });
    if (response.ok === true) {
      config = response.config;
      showRegisterWrites();
      showConnectionMessage('');
      markFeedbackUnknown('连接已断开。');
    } else if (matchesCurrentConnection(response)) {
      statusMessage.textContent = response.message || '断开失败。';
    }
  } catch {
    invalidateConnection('未收到断开结果，请重新加载页面核对当前连接。', false);
  } finally {
    busy = null;
    updateControls();
  }
}

/** @param {Event} event */
async function startRobot(event) {
  event.preventDefault();
  if (startButton.disabled || busy !== null) return;

  const parsedRoutes = [];
  for (let idx = 0; idx < routeItems.length; idx += 1) {
    const item = routeItems[idx];
    const parsed = parseWritePayloadFromValues(item.type, item.index, item.value, item.value);
    if (!parsed.item) {
      showRouteError(`第 ${idx + 1} 条路由值无效：${parsed.error}`);
      return;
    }
    parsedRoutes.push(parsed.item);
  }

  showRouteError('');
  busy = 'start';
  showResult('正在发送路由值并执行启动流程…', 'idle');
  updateControls();

  try {
    await pollRequest;
    if (staleConnectionMessage || !config?.session_connected || !feedbackCurrent || !confirmation.checked) {
      showResult('当前反馈未确认，未发送启动请求。', 'rejected');
      return;
    }
    const response = await requestJSON('/api/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        routes: parsedRoutes,
        confirmed: confirmation.checked,
        connection_id: config.connection_id,
      }),
    });
    if (typeof response.ok !== 'boolean') throw new Error('启动结果格式无效。');
    if (!matchesCurrentConnection(response)) {
      showResult(response.message || staleConnectionMessage, 'rejected');
      return;
    }

    const outcome = response.outcome || (response.ok ? 'started' : 'rejected');
    const steps = Array.isArray(response.steps) ? response.steps : [];
    showResult(response.message || '已收到启动操作结果。', outcome, steps, response.register_writes);
    if (response.status && config.session_connected && outcome !== 'unknown') {
      showStatus(response.status, response.sampled_at);
    }

    if (outcome === 'unknown') {
      unknownOutcome = true;
      markFeedbackUnknown(response.message || '启动结果未确认。');
    }
  } catch {
    unknownOutcome = true;
    showResult('未收到启动结果，机器人可能已收到请求。', 'unknown');
    markFeedbackUnknown('未收到启动结果。');
  } finally {
    confirmation.checked = false;
    busy = null;
    updateControls();
  }
}

/** @param {Event} event */
async function submitManualWrite(event) {
  event.preventDefault();
  if (manualWriteButton.disabled || busy !== null) return;

  const type = manualWriteType.value;
  const parsed = parseWritePayloadFromValues(
    type,
    manualWriteAddress.value,
    manualWriteValue.value,
    manualWriteBool.value === 'true',
  );
  if (!parsed.item) {
    showManualWriteMessage(parsed.error, 'error');
    return;
  }

  busy = 'write';
  showManualWriteMessage('正在发送写入请求…');
  updateControls();

  try {
    await pollRequest;
    if (staleConnectionMessage || !config?.session_connected) {
      showManualWriteMessage('连接未就绪，未发送写入请求。', 'error');
      return;
    }
    const response = await requestJSON('/api/write', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ...parsed.item,
        connection_id: config.connection_id,
      }),
    });
    if (!matchesCurrentConnection(response)) {
      showManualWriteMessage(response.message || staleConnectionMessage, 'error');
      return;
    }
    const nowText = new Date().toLocaleTimeString('zh-CN', { hour12: false });
    const meta = ioMetaForType(type);
    const mappedAddress = ioIndexToAddress(type, parsed.item.index);
    const addrText = type === 'bool'
      ? `${meta.prefix}${parsed.item.index}（线圈 ${mappedAddress}）`
      : `${meta.prefix}${parsed.item.index}（HR ${mappedAddress}–${mappedAddress + 1}）`;
    const valueText = `${type}: ${type === 'bool' ? (parsed.item.value ? 'True' : 'False') : parsed.item.value}`;
    if (response.ok !== true) {
      const reason = response.message || '写入失败。';
      showManualWriteMessage(reason, 'error');
      manualWriteHistory.unshift({
        time: nowText,
        function: type === 'bool' ? 'FC05' : 'FC10',
        addrText,
        valueText,
        wordsText: '—',
        ok: false,
        error: reason,
      });
      if (manualWriteHistory.length > 10) manualWriteHistory.pop();
      renderManualWriteHistory();
      return;
    }

    const writeInfo = response.write;
    const wordsText = writeInfo?.function === 'FC05'
      ? (writeInfo.value ? '0xFF00' : '0x0000')
      : (Array.isArray(writeInfo?.words) ? writeInfo.words.map(hexWord).join(' ') : '—');
    manualWriteHistory.unshift({
      time: nowText,
      function: writeInfo?.function || (type === 'bool' ? 'FC05' : 'FC10'),
      addrText,
      valueText,
      wordsText,
      ok: true,
      error: '',
    });
    if (manualWriteHistory.length > 10) manualWriteHistory.pop();
    renderManualWriteHistory();
    showManualWriteMessage(response.message || '写入成功。', 'connected');
    if (response.status && config.session_connected) {
      showStatus(response.status, response.sampled_at);
    }
  } catch (error) {
    showManualWriteMessage(`未收到写入响应：${(error instanceof Error ? error.message : String(error))}`, 'error');
  } finally {
    busy = null;
    updateControls();
  }
}

async function initialize() {
  try {
    const loadedConfig = await requestJSON('/api/config');
    applyConfig(loadedConfig);
  } catch (error) {
    element('mode-tag').dataset.mode = 'error';
    element('mode-text').textContent = '配置不可用';
    element('mode-description').textContent = '请确认本地服务已运行，再重新打开页面。';
    showBlockedReason((error instanceof Error ? error.message : String(error)) || '无法读取启动配置。');
  }
}

element('connection-form').addEventListener('submit', connectRobot);
element('settings-form').addEventListener('submit', saveRobotSettings);
for (const input of tcpInputs) {
  input.addEventListener('input', () => {
    for (const field of tcpInputs) field.removeAttribute('aria-invalid');
    exclusiveWord.checked = false;
    confirmation.checked = false;
    showConnectionMessage('');
    updateControls();
  });
}
for (const input of settingsInputs) {
  input.addEventListener('input', () => {
    for (const field of settingsInputs) field.removeAttribute('aria-invalid');
    if (input === connectionFields.unit_id || Object.values(ioFields.inputs).includes(input)) {
      exclusiveWord.checked = false;
    }
    confirmation.checked = false;
    showSettingsMessage('');
    showRouteRegisterPreview();
    showControlPreview();
    updateControls();
  });
  input.addEventListener('change', () => {
    if (config?.session_connected && busy === null && isRobotSettingsChanged()) {
      saveRobotSettings();
    }
  });
}
element('start-form').addEventListener('submit', startRobot);
addRouteButton.addEventListener('click', () => {
  if (routeItems.length >= 32) return;
  const id = nextRouteRowId++;
  const nextType = 'int';
  routeItems.push({
    id,
    primary: false,
    type: nextType,
    index: defaultIndexForType(nextType),
    value: '',
  });
  showRouteError('');
  renderRouteItems();
});
element('manual-write-form').addEventListener('submit', submitManualWrite);
manualWriteType.addEventListener('change', () => {
  const type = manualWriteType.value;
  if (type === 'int') manualWriteAddress.value = String(config?.route_index ?? 3);
  else if (type === 'bool') manualWriteAddress.value = '1';
  else manualWriteAddress.value = '0';
  manualWriteValue.value = '';
  showManualWriteMessage('');
  updateManualWriteUI();
});
manualWriteAddress.addEventListener('input', () => {
  showManualWriteMessage('');
  updateManualWriteUI();
});
manualWriteValue.addEventListener('input', () => showManualWriteMessage(''));
manualWriteBool.addEventListener('change', () => showManualWriteMessage(''));
refreshButton.addEventListener('click', refreshStatus);
autoRefresh.addEventListener('change', updateControls);
document.addEventListener('visibilitychange', () => {
  updateControls();
  updateAgvControls();
});
disconnectButton.addEventListener('click', disconnectRobot);
confirmation.addEventListener('change', updateControls);

// ==================== Tabs & AGV (Flexiv AMR SDK) ====================

const tabRobot = element('tab-robot');
const tabAgv = element('tab-agv');
const panelRobot = element('panel-robot');
const panelAgv = element('panel-agv');

/** @param {'robot'|'agv'} tab */
function setActiveTab(tab) {
  activeTab = tab === 'agv' ? 'agv' : 'robot';
  tabRobot.setAttribute('aria-selected', String(activeTab === 'robot'));
  tabAgv.setAttribute('aria-selected', String(activeTab === 'agv'));
  panelRobot.hidden = activeTab !== 'robot';
  panelAgv.hidden = activeTab !== 'agv';
  updateControls();
  updateAgvControls();
}

tabRobot.addEventListener('click', () => setActiveTab('robot'));
tabAgv.addEventListener('click', () => setActiveTab('agv'));

const agvConnectButton = element('agv-connect-button');
const agvSaveStationsButton = element('agv-save-stations-button');
const agvRefreshButton = element('agv-refresh-button');
const agvDisconnectButton = element('agv-disconnect-button');
const agvAutoRefresh = element('agv-auto-refresh');
const agvStatusMessage = element('agv-status-message');
const agvSourceInput = element('agv-source-station');
const agvTargetInput = element('agv-target-stations');
const agvMaxSpeedInput = element('agv-max-speed');
const agvAngleInput = element('agv-angle');
const agvMethodSelect = element('agv-method');
const agvConfirmed = element('agv-confirmed');
const agvNavButton = element('agv-nav-button');
const agvControlButtons = Array.from(document.querySelectorAll('[data-agv-action]'))
  .filter((button) => button instanceof HTMLButtonElement);

const agvConnectionFields = {
  host: element('agv-ip'),
  status_port: element('agv-status-port'),
  control_port: element('agv-control-port'),
  navigation_port: element('agv-navigation-port'),
  config_port: element('agv-config-port'),
  operation_port: element('agv-operation-port'),
  connect_timeout_ms: element('agv-connect-timeout'),
  send_timeout_ms: element('agv-send-timeout'),
  recv_timeout_ms: element('agv-recv-timeout'),
};
const agvStationsInput = element('agv-stations');
/** @type {(keyof typeof agvConnectionFields)[]} */
const agvPortAndTimeoutKeys = [
  'status_port',
  'control_port',
  'navigation_port',
  'config_port',
  'operation_port',
  'connect_timeout_ms',
  'send_timeout_ms',
  'recv_timeout_ms',
];
const agvTcpInputs = Object.values(agvConnectionFields);

/** @type {AgvConfig|null} */
let agvConfig = null;
/** @type {string|null} */
let agvBusy = null;
let agvStaleMessage = '';
/** @type {AgvFeedback|null} */
let agvLastFeedback = null;
let agvLastFeedbackTime = '';
let agvFeedbackCurrent = false;
/** @type {number|null} */
let agvPollTimer = null;
/** @type {Promise<void>|null} */
let agvPollRequest = null;
/** @type {string[]} */
let agvRecentStations = [];

/** @param {string} raw */
function parseStationText(raw) {
  return raw
    .split(/[\s,，;；]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

/** @param {string[]} list */
function uniqueStations(list) {
  const seen = new Set();
  const out = [];
  for (const item of list) {
    if (!seen.has(item)) {
      seen.add(item);
      out.push(item);
    }
  }
  return out;
}

function agvStationsDraft() {
  return uniqueStations(parseStationText(agvStationsInput.value));
}

function agvConnectionDraft() {
  return {
    host: agvConnectionFields.host.value.trim(),
    status_port: agvConnectionFields.status_port.valueAsNumber,
    control_port: agvConnectionFields.control_port.valueAsNumber,
    navigation_port: agvConnectionFields.navigation_port.valueAsNumber,
    config_port: agvConnectionFields.config_port.valueAsNumber,
    operation_port: agvConnectionFields.operation_port.valueAsNumber,
    connect_timeout_ms: agvConnectionFields.connect_timeout_ms.valueAsNumber,
    send_timeout_ms: agvConnectionFields.send_timeout_ms.valueAsNumber,
    recv_timeout_ms: agvConnectionFields.recv_timeout_ms.valueAsNumber,
    stations: agvStationsDraft(),
  };
}

/** @param {string[]} a @param {string[]} b */
function sameStringArray(a, b) {
  return Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => v === b[i]);
}

function isAgvStationsChanged() {
  if (!agvConfig || agvConfig.mode !== 'agv' || agvConfig.can_configure !== true) return false;
  return !sameStringArray(agvStationsDraft(), agvConfig.stations ?? []);
}

/** @param {string} message */
function showAgvBlockedReason(message) {
  const field = element('agv-blocked-reason');
  field.textContent = message;
  field.hidden = !message;
}

/** @param {string} message */
function showAgvConnectionMessage(message, state = '') {
  const field = element('agv-connection-message');
  field.textContent = message;
  field.dataset.state = state;
  field.hidden = !message;
}

/** @param {string} message */
function showAgvSettingsMessage(message, state = '') {
  const field = element('agv-settings-message');
  field.textContent = message;
  field.dataset.state = state;
  field.hidden = !message;
}

/** @param {string} message */
function showAgvTargetError(message) {
  const field = element('agv-target-error');
  field.textContent = message;
  field.hidden = !message;
  if (message) {
    agvTargetInput.setAttribute('aria-invalid', 'true');
  } else {
    agvTargetInput.removeAttribute('aria-invalid');
  }
}

function renderAgvStationChips() {
  const wrap = element('agv-station-chips-wrap');
  const container = element('agv-station-chips');
  const configured = Array.isArray(agvConfig?.stations) ? agvConfig.stations : [];
  const live = [];
  if (agvLastFeedback?.pose?.current_station) live.push(agvLastFeedback.pose.current_station);
  if (agvLastFeedback?.pose?.last_station) live.push(agvLastFeedback.pose.last_station);
  const all = uniqueStations([...configured, ...agvRecentStations, ...live]);
  container.replaceChildren();
  wrap.hidden = all.length === 0;
  const disabled = agvTargetInput.disabled;
  for (const station of all) {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'station-chip';
    chip.textContent = station;
    chip.disabled = disabled;
    chip.addEventListener('click', () => {
      agvTargetInput.value = station;
      showAgvTargetError('');
      agvTargetInput.focus();
    });
    container.append(chip);
  }
}

function updateAgvControls() {
  const sdkOk = agvConfig?.sdk_available === true;
  const canConfigure = agvConfig?.can_configure === true;
  const configured = agvConfig?.mode === 'agv';
  const connected = agvConfig?.session_connected === true;
  const stationsChanged = isAgvStationsChanged();
  const locked = Boolean(agvStaleMessage);
  const editingTcp = canConfigure && sdkOk && !connected && agvBusy === null && !locked;
  const editingSettings = canConfigure && sdkOk && agvBusy === null && !locked;

  for (const input of agvTcpInputs) input.disabled = !editingTcp;
  agvConnectButton.disabled = !editingTcp;
  agvConnectButton.textContent = agvBusy === 'connect' ? '正在连接…' : (connected ? '已连接' : '连接 AGV');

  agvStationsInput.disabled = !editingSettings;
  agvSaveStationsButton.hidden = !connected;
  agvSaveStationsButton.disabled = !connected || !editingSettings || !stationsChanged;
  agvSaveStationsButton.textContent = agvBusy === 'settings' ? '正在保存…' : '保存站点';

  const emergencyActive = agvFeedbackCurrent && agvLastFeedback?.emergency?.active === true;
  const navAvailable = sdkOk && connected && !locked;
  const navInputsDisabled = !navAvailable || agvBusy !== null;
  agvSourceInput.disabled = navInputsDisabled;
  agvTargetInput.disabled = navInputsDisabled;
  agvMaxSpeedInput.disabled = navInputsDisabled;
  agvAngleInput.disabled = navInputsDisabled;
  agvMethodSelect.disabled = navInputsDisabled;
  agvConfirmed.disabled = navInputsDisabled || emergencyActive;
  agvNavButton.disabled = navInputsDisabled || emergencyActive || !agvConfirmed.checked;
  for (const btn of agvControlButtons) {
    btn.disabled = !navAvailable || agvBusy !== null;
  }

  agvRefreshButton.disabled = !sdkOk || !configured || (!connected && canConfigure) ||
    agvBusy !== null || locked;
  agvDisconnectButton.hidden = !connected;
  agvDisconnectButton.disabled = !connected || agvBusy !== null || locked;

  if (agvConfig) {
    element('agv-mode-tag').dataset.mode = !sdkOk ? 'error' : (connected ? 'robot' : 'disconnected');
    element('agv-mode-text').textContent = !sdkOk
      ? 'SDK 未安装'
      : (connected ? '已连接' : (configured ? '已断开' : '待连接'));
  }
  element('agv-nav-button-text').textContent = agvBusy === 'navigate' ? '正在下发…' : '调用站点';

  const block = agvStaleMessage ||
    (!sdkOk && (agvConfig?.blocked_reason || '未安装 flexiv_amr SDK。')) ||
    (emergencyActive && 'AGV 急停已触发，解除急停前禁止下发站点导航。') ||
    (!connected && (canConfigure ? '请先连接 AGV。' : '请先刷新状态建立 AGV 连接。')) ||
    '';
  showAgvBlockedReason(block);
  renderAgvStationChips();

  scheduleAgvPoll(
    activeTab === 'agv' &&
    sdkOk &&
    agvConfig?.supports_status_poll === true &&
    connected &&
    !agvStaleMessage &&
    agvBusy === null &&
    !document.hidden &&
    agvAutoRefresh.checked
  );
}

/** @param {boolean} enabled */
function scheduleAgvPoll(enabled) {
  if (!enabled) {
    if (agvPollTimer !== null) clearTimeout(agvPollTimer);
    agvPollTimer = null;
  } else if (agvPollTimer === null && agvPollRequest === null) {
    agvPollTimer = setTimeout(() => {
      agvPollTimer = null;
      if (document.hidden || activeTab !== 'agv') return;
      agvPollRequest = readAgvStatus(true).finally(() => {
        agvPollRequest = null;
        updateAgvControls();
      });
    }, 1000);
  }
}

/** @param {string} id @param {string} mainText @param {string} state */
function setAgvMetric(id, mainText, state, detailText = '') {
  const field = element(id);
  field.textContent = mainText;
  field.dataset.state = state;
  if (detailText) {
    const small = document.createElement('small');
    small.className = 'signal-source';
    small.textContent = detailText;
    field.append(small);
  }
}

function renderAgvFeedback() {
  const status = agvLastFeedback;
  const historical = status !== null && !agvFeedbackCurrent;
  const prefix = historical ? '上次 ' : '';

  if (!status) {
    for (const id of [
      'agv-status-battery',
      'agv-status-pose',
      'agv-status-station',
      'agv-status-navigation',
      'agv-status-task',
      'agv-status-emergency',
      'agv-status-block',
      'agv-status-speed',
      'agv-status-location',
      'agv-status-info',
    ]) {
      setAgvMetric(id, '未知', 'unknown');
    }
    element('agv-map').textContent = '—';
    element('agv-current-station').textContent = '—';
    element('agv-raw-details').hidden = true;
    return;
  }

  const battery = status.battery ?? {};
  const pct = battery.battery_percent !== undefined && Number.isFinite(battery.battery_percent) ? battery.battery_percent : 0;
  const chargeText = battery.charging
    ? (battery.auto_charge ? '自动充电中' : (battery.manual_charge ? '手动充电中' : '充电中'))
    : '未充电';
  const batState = historical ? 'stale' : (battery.charging ? 'positive' : (pct < 20 ? 'negative' : (pct < 40 ? 'attention' : 'positive')));
  setAgvMetric(
    'agv-status-battery',
    `${prefix}${pct.toFixed(1)}% · ${chargeText}`,
    batState,
    `${Number(battery.voltage ?? 0).toFixed(2)} V · ${Number(battery.current ?? 0).toFixed(2)} A · ${Number(battery.battery_temp ?? 0).toFixed(1)} °C`,
  );

  const pose = status.pose ?? {};
  const confPct = pose.confidence !== undefined && Number.isFinite(pose.confidence) ? `${(pose.confidence * 100).toFixed(1)}%` : '—';
  setAgvMetric(
    'agv-status-pose',
    `${prefix}(${Number(pose.x ?? 0).toFixed(3)}, ${Number(pose.y ?? 0).toFixed(3)}) m`,
    historical ? 'stale' : 'neutral',
    `航向 ${Number(pose.angle_deg ?? 0).toFixed(1)}° (${Number(pose.angle ?? 0).toFixed(3)} rad) · 置信度 ${confPct}`,
  );

  const currentStation = pose.current_station || '无（非站点处）';
  const lastStation = pose.last_station || '—';
  setAgvMetric(
    'agv-status-station',
    `${prefix}${currentStation}`,
    historical ? 'stale' : (pose.current_station ? 'positive' : 'neutral'),
    `上一站点：${lastStation}`,
  );

  const nav = status.navigation ?? {};
  const navCode = nav.task_status;
  const navState = historical ? 'stale'
    : (navCode === 2 ? 'positive' : (navCode === 3 ? 'attention' : (navCode === 5 ? 'negative' : 'neutral')));
  const unfinishedCount = Array.isArray(nav.unfinished_path) ? nav.unfinished_path.length : 0;
  const finishedCount = Array.isArray(nav.finished_path) ? nav.finished_path.length : 0;
  setAgvMetric(
    'agv-status-navigation',
    `${prefix}${nav.task_status_text || '未知'}`,
    navState,
    `目标：${nav.target_id || '—'} · 已过 ${finishedCount} / 待过 ${unfinishedCount}`,
  );

  const task = status.task ?? {};
  const taskPct = Number(task.percentage ?? 0);
  const taskDist = Number(task.distance ?? 0);
  setAgvMetric(
    'agv-status-task',
    `${prefix}${taskPct.toFixed(1)}%`,
    historical ? 'stale' : 'neutral',
    `距离 ${taskDist.toFixed(2)} m · 最近点 ${task.closest_target || '—'}`,
  );

  const emc = status.emergency ?? {};
  const emcTags = [];
  if (emc.emergency) emcTags.push('物理急停');
  if (emc.driver_emc) emcTags.push('驱动急停');
  if (emc.soft_emc) emcTags.push('软急停');
  setAgvMetric(
    'agv-status-emergency',
    `${prefix}${emc.active ? emcTags.join(' / ') : '正常'}`,
    historical ? 'stale' : (emc.active ? 'negative' : 'positive'),
    `继电器上电：${emc.electric ? '是' : '否'}`,
  );

  const blk = status.block ?? {};
  const blkLabel = blk.blocked ? '已受阻' : (blk.slowed ? '避障减速' : '畅通');
  const blkState = historical ? 'stale' : (blk.blocked ? 'negative' : (blk.slowed ? 'attention' : 'positive'));
  const blkDetail = blk.blocked
    ? `原因：${blk.block_reason_text || '未知'} (传感器 ${blk.block_id})`
    : '无障碍物阻挡';
  setAgvMetric('agv-status-block', `${prefix}${blkLabel}`, blkState, blkDetail);

  const speed = status.speed ?? {};
  setAgvMetric(
    'agv-status-speed',
    `${prefix}${speed.is_stop ? '静止' : '行驶中'}`,
    historical ? 'stale' : (speed.is_stop ? 'neutral' : 'positive'),
    `vx ${Number(speed.vx ?? 0).toFixed(2)} · vy ${Number(speed.vy ?? 0).toFixed(2)} m/s · w ${Number(speed.w ?? 0).toFixed(2)} rad/s`,
  );

  setAgvMetric(
    'agv-status-location',
    `${prefix}${status.location_status_text || '未知'}`,
    historical ? 'stale' : (status.location_status === 1 || status.location_status === 3 ? 'positive' : 'attention'),
    `定位方式码：${pose.localization_method ?? '—'}`,
  );

  const info = status.info ?? {};
  const nameLine = [info.amr_name || info.amr_id || '未命名', info.amr_model_name].filter(Boolean).join(' · ');
  setAgvMetric(
    'agv-status-info',
    `${prefix}${nameLine || '—'}`,
    historical ? 'stale' : 'neutral',
    `地图：${info.current_map || '—'} · 版本：${info.robokit_version || '—'}`,
  );

  element('agv-map').textContent = info.current_map || '—';
  element('agv-current-station').textContent = pose.current_station || '—';

  element('agv-raw-details').hidden = false;
  const summary = element('agv-raw-details').querySelector('summary');
  if (summary) summary.textContent = historical
    ? `上次成功读取的原始状态（JSON） · ${agvLastFeedbackTime}`
    : '本次读取的原始状态（JSON）';
  element('agv-raw-json').textContent = JSON.stringify(status, null, 2);
}

/** @param {AgvFeedback|null|undefined} status @param {number|null} [sampledAt] */
function showAgvStatus(status, sampledAt) {
  agvLastFeedback = status ?? null;
  agvFeedbackCurrent = Boolean(status);
  const received = typeof sampledAt === 'number' && Number.isFinite(sampledAt) ? new Date(sampledAt * 1000) : new Date();
  agvLastFeedbackTime = status ? received.toLocaleTimeString('zh-CN', { hour12: false }) : '';
  renderAgvFeedback();
  agvStatusMessage.dataset.state = status ? 'current' : 'unknown';
  if (status) agvStatusMessage.textContent = `读取于 ${agvLastFeedbackTime}`;
  renderAgvStationChips();
}

/** @param {string} reason */
function markAgvFeedbackUnknown(reason) {
  agvFeedbackCurrent = false;
  agvConfirmed.checked = false;
  renderAgvFeedback();
  agvStatusMessage.dataset.state = 'stale';
  const last = agvLastFeedback ? `上次成功读取于 ${agvLastFeedbackTime}。` : '尚无有效读数。';
  agvStatusMessage.textContent = `当前 AGV 状态未知。 ${reason} ${last}`;
}

/** @param {string} message @param {string} state @param {Navigation|null} [meta] */
function showAgvResult(message, state, meta = null) {
  const field = element('agv-result-message');
  field.dataset.state = state;
  field.textContent = message;

  const list = element('agv-result-meta');
  list.replaceChildren();
  if (!meta) {
    list.hidden = true;
    return;
  }
  /** @type {[string, string, boolean][]} */
  const rows = [
    ['导航模式', meta.api_label || '—', false],
    ['执行路径', `${meta.source_id || '—'} → ${(meta.target_ids || []).join(' → ')}`, false],
    ['任务 ID', (meta.task_ids || []).join(', ') || '—', true],
  ];
  if (Array.isArray(meta.warnings) && meta.warnings.length > 0) {
    rows.push(['现场提示', meta.warnings.join('；'), true]);
  }
  for (const [label, value, full] of rows) {
    const item = document.createElement('div');
    if (full) item.className = 'meta-full';
    const dt = document.createElement('dt');
    const dd = document.createElement('dd');
    dt.textContent = label;
    dd.textContent = value;
    item.append(dt, dd);
    list.append(item);
  }
  list.hidden = false;
}

/** @param {string} message */
function invalidateAgvConnection(message, clearHistory = true) {
  agvStaleMessage = message;
  if (clearHistory) showAgvStatus(null);
  markAgvFeedbackUnknown(message);
  showAgvConnectionMessage(message, 'error');
}

/** @param {Reply} response */
function matchesCurrentAgvConnection(response) {
  if (!agvConfig) return false;
  if (!Number.isInteger(response.connection_id) || response.connection_id === agvConfig.connection_id) {
    if (typeof response.session_connected === 'boolean') {
      agvConfig.session_connected = response.session_connected;
      if (!response.session_connected) {
        markAgvFeedbackUnknown(response.message || 'AGV 连接已断开。');
      }
    }
    return true;
  }
  invalidateAgvConnection('当前 AGV 连接已在其他页面切换，请重新加载页面。');
  return false;
}

/** @param {AgvConfig} nextConfig */
function applyAgvConfig(nextConfig, { preserveFeedback = false } = {}) {
  if (!['disconnected', 'agv'].includes(nextConfig.mode) || !Number.isInteger(nextConfig.connection_id)) {
    throw new Error('AGV 运行配置无效。');
  }
  agvConfig = nextConfig;
  const configured = agvConfig.mode === 'agv';
  const canConfigure = agvConfig.can_configure === true;
  agvStaleMessage = '';
  if (!preserveFeedback) {
    agvConfirmed.checked = false;
    showAgvStatus(null);
    agvStatusMessage.textContent = agvConfig.session_connected || !canConfigure
      ? '请点击刷新状态'
      : '请先连接 AGV';
    showAgvTargetError('');
    showAgvResult('发送站点调用或导航控制后，这里会显示执行结果。', 'idle');
  }

  element('agv-endpoint').textContent = agvConfig.endpoint || '—';
  element('agv-confirmation').hidden = !configured;
  element('agv-connection-card').hidden = !canConfigure;
  element('agv-stations-panel').hidden = !canConfigure;

  if (canConfigure) {
    agvConnectionFields.host.value = agvConfig.host || '';
    for (const key of agvPortAndTimeoutKeys) {
      agvConnectionFields[key].value = String(agvConfig[key]);
    }
    agvStationsInput.value = Array.isArray(agvConfig.stations)
      ? agvConfig.stations.join(', ')
      : '';
  }

  updateAgvControls();
}

/** @param {ReturnType<typeof agvConnectionDraft>} data */
async function submitAgvConnection(data) {
  if (!agvConfig) return;
  agvBusy = 'connect';
  agvConfirmed.checked = false;
  showAgvSettingsMessage('');
  showAgvConnectionMessage('正在建立 AGV TCP 连接并读取位置、电量等状态…');
  updateAgvControls();

  try {
    await agvPollRequest;
    if (agvStaleMessage) return;
    showAgvStatus(null);
    const response = await requestJSON('/api/agv/connection', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...data, connection_id: agvConfig.connection_id }),
    });
    if (response.ok !== true) {
      if (matchesCurrentAgvConnection(response)) {
        const reason = response.message || '无法连接 AGV。';
        markAgvFeedbackUnknown(reason);
        showAgvConnectionMessage(reason, 'error');
      }
      return;
    }

    applyAgvConfig(response.config);
    showAgvStatus(response.status, response.sampled_at);
    element('agv-connection-options').open = false;
    showAgvConnectionMessage(`已建立 AGV 连接 ${agvConfig.endpoint}（如需更换 IP 或端口请先断开连接）。`, 'connected');
  } catch {
    invalidateAgvConnection('未收到 AGV 连接结果，请重新加载页面核对。', true);
  } finally {
    agvBusy = null;
    updateAgvControls();
  }
}

/** @param {Event} [event] */
async function saveAgvStations(event) {
  if (event) event.preventDefault();
  if (!agvConfig?.session_connected || agvBusy !== null || !isAgvStationsChanged()) return;

  agvBusy = 'settings';
  showAgvSettingsMessage('正在保存常用站点…');
  updateAgvControls();
  try {
    await agvPollRequest;
    if (agvStaleMessage) return;
    const response = await requestJSON('/api/agv/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        stations: agvStationsDraft(),
        connection_id: agvConfig.connection_id,
      }),
    });
    if (response.ok !== true) {
      if (matchesCurrentAgvConnection(response)) {
        showAgvSettingsMessage(response.message || '保存站点失败。', 'error');
      }
      return;
    }
    applyAgvConfig(response.config, { preserveFeedback: true });
    showAgvSettingsMessage('常用站点已更新（AGV 连接保持不断）。', 'connected');
  } catch {
    invalidateAgvConnection('未收到站点保存结果，请重新加载页面核对。', false);
  } finally {
    agvBusy = null;
    updateAgvControls();
  }
}

/** @param {Event} event */
function connectAgv(event) {
  event.preventDefault();
  if (agvConnectButton.disabled || agvBusy !== null) return;

  const draft = agvConnectionDraft();
  const octets = draft.host.split('.');
  if (octets.length !== 4 || octets.some((part) => !/^(?:0|[1-9]\d{0,2})$/.test(part) || Number(part) > 255)) {
    showAgvInvalidSetting(agvConnectionFields.host, '请输入有效的 AGV IPv4 地址。');
    return;
  }
  for (const key of agvPortAndTimeoutKeys) {
    const input = agvConnectionFields[key];
    if (!input.validity.valid) {
      const label = input.labels?.[0]?.textContent || input.id;
      showAgvInvalidSetting(input, `${label}必须是 ${input.min}–${input.max} 范围内的整数。`, 'agv-connection-options');
      return;
    }
  }
  void submitAgvConnection(draft);
}

/** @param {HTMLInputElement} input @param {string} message @param {'agv-connection-options'} [disclosure] */
function showAgvInvalidSetting(input, message, disclosure) {
  if (disclosure) element(disclosure).open = true;
  showAgvConnectionMessage(message, 'error');
  input.setAttribute('aria-invalid', 'true');
  input.focus();
}

async function refreshAgvStatus() {
  if (!agvConfig) return;
  if (agvRefreshButton.disabled) return;
  agvBusy = 'status';
  agvStatusMessage.textContent = agvConfig.session_connected
    ? '正在读取测试车辆状态…'
    : '正在连接测试车辆并读取状态…';
  updateAgvControls();

  try {
    await agvPollRequest;
    if (!agvStaleMessage && (agvConfig.session_connected || !agvConfig.can_configure)) {
      await readAgvStatus(false);
    }
  } finally {
    agvBusy = null;
    updateAgvControls();
  }
}

/** @param {boolean} automatic */
async function readAgvStatus(automatic) {
  if (!agvConfig) return;
  const id = agvConfig.connection_id;
  /** @type {`/api/agv/status${string}`} */
  const path = automatic
    ? `/api/agv/status?poll=1&connection_id=${id}`
    : '/api/agv/status';
  try {
    const response = await requestJSON(path);
    if (!matchesCurrentAgvConnection(response)) return;
    if (automatic && response.ok && response.skipped) return;
    if (response.ok !== true || !response.status || agvConfig.session_connected !== true) {
      markAgvFeedbackUnknown(response.message || (agvConfig.session_connected ? '读取 AGV 状态失败。' : 'AGV 连接已断开。'));
      return;
    }
    showAgvStatus(response.status, response.sampled_at);
  } catch (error) {
    markAgvFeedbackUnknown(`工作台未能取得 AGV 刷新结果。 ${(error instanceof Error ? error.message : String(error))}`);
  }
}

async function disconnectAgv() {
  if (agvDisconnectButton.disabled) return;
  agvBusy = 'disconnect';
  updateAgvControls();

  try {
    await agvPollRequest;
    if (agvStaleMessage || !agvConfig?.session_connected) return;
    const response = await requestJSON('/api/agv/disconnect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ connection_id: agvConfig.connection_id }),
    });
    if (response.ok === true) {
      agvConfig = response.config;
      showAgvConnectionMessage('');
      markAgvFeedbackUnknown('AGV 连接已断开。');
    } else if (matchesCurrentAgvConnection(response)) {
      agvStatusMessage.textContent = response.message || 'AGV 断开失败。';
    }
  } catch {
    invalidateAgvConnection('未收到 AGV 断开结果，请重新加载页面核对。', false);
  } finally {
    agvBusy = null;
    updateAgvControls();
  }
}

/** @param {Event} event */
async function navigateAgv(event) {
  event.preventDefault();
  if (!agvConfig || agvNavButton.disabled || agvBusy !== null) return;

  const targetIds = parseStationText(agvTargetInput.value);
  if (targetIds.length === 0) {
    showAgvTargetError('请填写至少一个目标站点 ID（例如 LM2）。');
    agvTargetInput.focus();
    return;
  }
  if (targetIds.length > 16) {
    showAgvTargetError('单次路径最多支持 16 个目标站点。');
    agvTargetInput.focus();
    return;
  }

  /** @type {{connection_id:number, confirmed:boolean, target_ids:string[],
   * source_id?:string, max_speed?:number, angle?:number, method?:string}} */
  const payload = {
    connection_id: agvConfig.connection_id,
    confirmed: agvConfirmed.checked,
    target_ids: targetIds,
  };
  const sourceId = agvSourceInput.value.trim();
  if (sourceId) payload.source_id = sourceId;
  if (agvMaxSpeedInput.value !== '' || agvMaxSpeedInput.validity.badInput) {
    if (!agvMaxSpeedInput.validity.valid) {
      element('agv-nav-options').open = true;
      showAgvTargetError('最大线速度必须在 0.05–3.0 m/s 之间。');
      agvMaxSpeedInput.focus();
      return;
    }
    payload.max_speed = agvMaxSpeedInput.valueAsNumber;
  }
  if (agvAngleInput.value !== '' || agvAngleInput.validity.badInput) {
    if (!agvAngleInput.validity.valid) {
      element('agv-nav-options').open = true;
      showAgvTargetError('目标朝向角必须在 −6.28 至 6.28 rad 之间。');
      agvAngleInput.focus();
      return;
    }
    payload.angle = agvAngleInput.valueAsNumber;
  }
  if (agvMethodSelect.value) {
    payload.method = agvMethodSelect.value;
  }

  showAgvTargetError('');
  agvBusy = 'navigate';
  showAgvResult('正在检查 AGV 安全状态并下发站点导航指令…', 'idle');
  updateAgvControls();

  try {
    await agvPollRequest;
    if (agvStaleMessage || !agvConfig.session_connected || !agvConfirmed.checked) {
      showAgvResult('当前状态未确认，未发送导航指令。', 'rejected');
      return;
    }
    const response = await requestJSON('/api/agv/navigate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!matchesCurrentAgvConnection(response)) {
      showAgvResult(response.message || agvStaleMessage, 'rejected');
      return;
    }
    if (response.ok !== true) {
      showAgvResult(response.message || '站点导航指令被拒绝。', 'rejected');
      return;
    }

    agvRecentStations = uniqueStations([...targetIds, ...agvRecentStations]).slice(0, 12);
    showAgvResult(response.message || '已下发站点导航指令。', 'started', response);
    if (response.status && agvConfig.session_connected) {
      showAgvStatus(response.status, response.sampled_at);
    }
  } catch {
    showAgvResult('未收到 AGV 导航结果，请核对车辆实际状态。', 'unknown');
    markAgvFeedbackUnknown('未收到 AGV 导航结果。');
  } finally {
    agvConfirmed.checked = false;
    agvBusy = null;
    updateAgvControls();
  }
}

/** @param {string|undefined} action */
async function sendAgvControl(action) {
  if (!action || agvBusy !== null || !agvConfig?.session_connected) return;
  agvBusy = 'control';
  updateAgvControls();

  try {
    await agvPollRequest;
    if (agvStaleMessage || !agvConfig?.session_connected) return;
    const response = await requestJSON('/api/agv/control', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ connection_id: agvConfig.connection_id, action }),
    });
    if (!matchesCurrentAgvConnection(response)) {
      showAgvResult(response.message || agvStaleMessage, 'rejected');
      return;
    }
    showAgvResult(
      response.message || (response.ok ? '指令已执行。' : '指令执行失败。'),
      response.ok ? 'started' : 'rejected',
    );
    if (response.status && agvConfig.session_connected) {
      showAgvStatus(response.status, response.sampled_at);
    }
  } catch {
    showAgvResult('未收到 AGV 控制响应，请核对车辆状态。', 'unknown');
    markAgvFeedbackUnknown('未收到 AGV 控制响应。');
  } finally {
    agvBusy = null;
    updateAgvControls();
  }
}

async function initializeAgv() {
  try {
    const loadedConfig = await requestJSON('/api/agv/config');
    applyAgvConfig(loadedConfig);
    if (loadedConfig.mode === 'agv' && config?.mode === 'disconnected') {
      setActiveTab('agv');
    }
  } catch (error) {
    element('agv-mode-tag').dataset.mode = 'error';
    element('agv-mode-text').textContent = '配置不可用';
    showAgvBlockedReason((error instanceof Error ? error.message : String(error)) || '无法读取 AGV 配置。');
  }
}

element('agv-connection-form').addEventListener('submit', connectAgv);
element('agv-settings-form').addEventListener('submit', saveAgvStations);
for (const input of agvTcpInputs) {
  input.addEventListener('input', () => {
    for (const field of agvTcpInputs) field.removeAttribute('aria-invalid');
    agvConfirmed.checked = false;
    showAgvConnectionMessage('');
    updateAgvControls();
  });
}
agvStationsInput.addEventListener('input', () => {
  showAgvSettingsMessage('');
  updateAgvControls();
});
agvStationsInput.addEventListener('change', () => {
  if (agvConfig?.session_connected && agvBusy === null && isAgvStationsChanged()) {
    void saveAgvStations();
  }
});
element('agv-nav-form').addEventListener('submit', navigateAgv);
agvRefreshButton.addEventListener('click', refreshAgvStatus);
agvDisconnectButton.addEventListener('click', disconnectAgv);
agvAutoRefresh.addEventListener('change', updateAgvControls);
agvConfirmed.addEventListener('change', updateAgvControls);
agvTargetInput.addEventListener('input', () => showAgvTargetError(''));
for (const btn of agvControlButtons) {
  btn.addEventListener('click', () => void sendAgvControl(btn.dataset.agvAction));
}

initialize().finally(() => initializeAgv());
