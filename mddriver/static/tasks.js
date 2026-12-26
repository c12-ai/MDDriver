/** @import {DeviceName, ArmStatus, VehicleStatus, ControlAction, Device, Devices, EndpointAction, Events, Home, Plate, Preview, Program, ProgramBody, Push, Queue, QueueTask, ServerTask, Snapshot} from "../../types/tasks" */
/** @import {TaskControl} from "../../types/controls" */
/** @template {string} Id @param {Id} id */
function byId(id) {
  const node = document.getElementById(id);
  if (!node) throw new Error(`页面缺少控件 ${id}`);
  return /** @type {TaskControl<Id>} */ (node);
}
const program = byId('program-id');
const plate = byId('plate-id');
const power = byId('power-action');
const int3 = byId('program-int3');
const forceCalibration = byId('program-force-calibration');
const VISION_PROGRAMS = [11, 12];
const programConfirm = byId('program-confirm');
const robotSpeed = byId('robot-speed');
const robotControlPath = '/api/robot/control';
const robotControlButtons = {
  pause: byId('robot-pause'),
  resume: byId('robot-resume'),
  stop: byId('robot-stop'),
  clear_errors: byId('robot-clear-errors'),
  set_speed: byId('robot-set-speed'),
};
/** @type {Devices} */
const devices = {
  robot: { path: '/api', config: null, sample: null, fresh: false, error: '' },
  agv: { path: '/api/agv', config: null, sample: null, fresh: false, error: '' },
};
const robot = devices.robot;
const agv = devices.agv;
/** @type {Program[]} */
let programs = [];
/** @type {Plate[]} */
let plates = [];
/** @type {Home|null} */
let homeTask = null;
let catalogLoaded = false;
let pending = false;
/** @type {ServerTask|null} */
let serverTask = null;
let taskReportAvailable = true;
/** @type {Queue|null} */
let queue = null;
let queueAvailable = true;
let queueRenderKey = '';
/** @type {{state:Preview|null, error:string}} */
const preview = { state: null, error: '' };
/** @type {Promise<void[]>|null|undefined} */
let refreshing;
/** @type {number|undefined} */
let timer;
/** @type {EventSource|null} */
let eventSource = null;
let sseConnected = false;
let lastEvent = 0;
// SSE comments are invisible to EventSource. Probe via polling if the stream goes silent.
setInterval(() => {
  if (document.hidden) return;
  if (sseConnected && Date.now() - lastEvent > 30000) {
    closeEvents();
    refresh();
  }
  connectEvents();
}, 10000);

/** @param {string} path @param {object} [body] */
async function request(path, body) {
  const options = body === undefined ? { signal: AbortSignal.timeout(10000) } : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  return { code: response.status, data: await response.json() };
}

async function readCatalog() {
  try {
    const [actions, samples] = await Promise.all([request('/api/programs'), request('/api/plates')]);
    if (actions.code !== 200 || samples.code !== 200) throw new Error('程序或测试盘列表读取失败。');
    programs = actions.data.programs;
    plates = samples.data.plates;
    homeTask = actions.data.home || null;
    catalogLoaded = true;
    byId('catalog-error').hidden = true;
  } catch {
    byId('catalog-error').textContent = '无法读取程序和测试盘列表，请刷新状态。';
    byId('catalog-error').hidden = false;
  }
}

async function readTask() {
  if (!taskReportAvailable) return;
  try {
    const { code, data } = await request('/api/tasks/current');
    if (code === 200) serverTask = data.task;
    if (code === 404) taskReportAvailable = false;
  } catch {
    // Device interlocks still apply when the task report is temporarily unavailable.
  }
}

async function readQueue() {
  if (!queueAvailable) return;
  try {
    const { code, data } = await request('/api/tasks');
    if (code === 200) queue = data;
    if (code === 404) queueAvailable = false;
  } catch {
    // Keep displaying the last queue snapshot until the API responds again.
  }
}

async function readPreview() {
  try {
    const { code, data } = await request('/api/preview/state');
    if (code !== 200) throw new Error();
    preview.state = data;
    preview.error = '';
  } catch {
    preview.error = '无法读取预览状态';
  }
}

/** @param {Device} device */
async function readDevice(device) {
  try {
    const { code, data } = await request(`${device.path}/config`);
    if (code !== 200) throw new Error(data.message || `配置读取失败（HTTP ${code}）`);
    if (data.connection_id !== device.config?.connection_id) {
      device.sample = null;
      device.fresh = false;
      device.error = '';
      programConfirm.checked = false;
    }
    device.config = data;
    if (!data.session_connected) {
      device.fresh = false;
      return;
    }
    const query = new URLSearchParams({ poll: '1', connection_id: String(data.connection_id) });
    if (device === robot) query.set('include_plan_id', '1');
    const feedback = await request(`${device.path}/status?${query}`);
    if (feedback.data.session_connected === false && device.config) device.config.session_connected = false;
    if (feedback.code !== 200) throw new Error(feedback.data.message || `反馈读取失败（HTTP ${feedback.code}）`);
    if (!feedback.data.status) {
      device.fresh = false;
      device.error = '反馈暂不可用';
      return;
    }
    device.sample = feedback.data;
    device.fresh = true;
    device.error = '';
  } catch (error) {
    device.fresh = false;
    device.error = (error instanceof Error && error.message) || '反馈读取失败';
  }
}

function refresh() {
  if (refreshing) return refreshing;
  clearTimeout(timer);
  const jobs = [...Object.values(devices).map(readDevice), readTask(), readQueue(), readPreview()];
  if (!catalogLoaded) jobs.push(readCatalog());
  refreshing = Promise.all(jobs).finally(() => {
    refreshing = null;
    render();
    if (!document.hidden && !sseConnected) timer = setTimeout(refresh, 1500);
  });
  return refreshing;
}

// Live updates: one server-sent event stream replaces the polling. Polling resumes when it drops.
/** @template S @param {Device<S>} device @param {Push<S>} push */
function applyDevicePush(device, push) {
  if (push.config.connection_id !== device.config?.connection_id) {
    device.sample = null;
    programConfirm.checked = false;
  }
  device.config = push.config;
  device.sample = push.sample;
  device.fresh = Boolean(push.config.session_connected && push.sample?.status && !push.error);
  device.error = push.error || '';
}

/** @param {Snapshot} data */
function applySnapshot(data) {
  applyDevicePush(robot, data.robot);
  applyDevicePush(agv, data.agv);
  queue = data.queue;
  queueAvailable = data.queue !== null;
  taskReportAvailable = data.task_report !== null;
  serverTask = data.task_report ? data.task_report.task : null;
  preview.state = data.preview;
  preview.error = '';
}

function connectEvents() {
  if (eventSource || typeof EventSource === 'undefined') return;
  const source = new EventSource('/api/v1/events?heartbeat=1');
  eventSource = source;
  /** @template {keyof Events} K @param {K} name @param {(data:Events[K])=>void} handler */
  const listen = (name, handler) => source.addEventListener(name, (event) => {
    lastEvent = Date.now();
    handler(JSON.parse(event.data));
    render();
  });
  source.addEventListener('heartbeat', () => { lastEvent = Date.now(); });
  source.addEventListener('open', () => {
    lastEvent = Date.now();
    sseConnected = true;
    clearTimeout(timer);
  });
  listen('snapshot', (data) => {
    applySnapshot(data);
    if (!catalogLoaded) readCatalog().then(render);
  });
  listen('queue', (data) => { queue = data; queueAvailable = true; });
  listen('task_report', (data) => { serverTask = data.task; });
  listen('preview', (data) => { preview.state = data; preview.error = ''; });
  listen('robot', (data) => applyDevicePush(robot, data));
  listen('agv', (data) => applyDevicePush(agv, data));
  source.addEventListener('error', () => {
    sseConnected = false;
    if (source.readyState === EventSource.CLOSED) eventSource = null;
    if (!document.hidden && !refreshing) {
      clearTimeout(timer);
      timer = setTimeout(refresh, 1500);
    }
  });
}

function closeEvents() {
  eventSource?.close();
  eventSource = null;
  sseConnected = false;
}

/** @param {HTMLSelectElement} select @param {string} label @param {[number|string,string][]} entries */
function setOptions(select, label, entries) {
  const values = JSON.stringify(entries);
  if (select.dataset.values === values) return;
  const previous = select.value;
  select.replaceChildren(new Option(label, ''), ...entries.map(([value, name]) => new Option(name, String(value))));
  if (entries.some(([value]) => String(value) === previous)) select.value = previous;
  select.dataset.values = values;
}

/** @param {ArmStatus} status */
function describeRobot(status) {
  if (!status.safety_ok) return '急停未解除';
  if (status.fault) return '机械臂故障';
  if (status.paused) return `程序 ${status.plan_id} 已暂停`;
  if (status.running) return `程序 ${status.plan_id} 正在运行`;
  return status.remote ? '机械臂已停止' : '请切换到远程模式';
}

/** @param {VehicleStatus} status */
function describeAgv(status) {
  const { current_station: site } = status.pose;
  if (status.emergency.active) return 'AGV 急停已激活';
  return `${site || '站点未知'} · ${status.navigation.task_status_text} · ${status.speed.is_stop ? '已停止' : '移动中'}`;
}

/** @param {DeviceName} name @param {Device<unknown>} device */
function renderEndpoint(name, device) {
  const { config, error, fresh } = device;
  const form = byId(`${name}-endpoint-form`);
  const connected = Boolean(config?.session_connected);
  const editable = config?.can_configure && config.can_reconfigure !== false;
  const arm = robot.fresh ? robot.sample?.status : null;
  const vehicle = agv.fresh ? agv.sample?.status : null;
  const busy = queue?.active || serverTask?.http_status === null || arm?.running || arm?.paused ||
    (vehicle && (!vehicle.speed.is_stop || ![0, 4, 5, 6].includes(vehicle.navigation.task_status)));
  const locked = pending || !config || Boolean(busy);
  const session = byId(`${name}-session`);
  session.dataset.state = error ? 'error' : fresh ? 'online' : 'offline';
  session.textContent = error ? '反馈异常' : !config ? '读取中' : connected ? '已连接' : '未连接';
  const reset = config && form.dataset.revision !== String(config.connection_id);
  for (const input of form.querySelectorAll('input')) {
    if (reset && config) input.value = String(config[input.name] ?? '');
    input.disabled = locked || connected || !editable;
  }
  if (reset && config) {
    form.dataset.revision = String(config.connection_id);
    byId(`${name}-result`).textContent = '';
    const more = form.querySelector('details');
    if (!config.host && more) more.open = true;
  }
  const connect = byId(`${name}-connect`);
  connect.hidden = connected;
  connect.disabled = locked || !editable || (name === 'agv' && !config?.sdk_available);
  for (const action of /** @type {const} */ (['disconnect', 'reconnect'])) {
    const button = byId(`${name}-${action}`);
    button.hidden = !connected;
    button.disabled = locked || (action === 'reconnect' && !editable);
  }
  byId(`${name}-save`).disabled = locked || !connected || !fresh || !config?.can_save_endpoint;
  byId(`${name}-hint`).textContent = busy ? '任务执行或设备运动中，连接设置已锁定。'
    : !config ? '' : !editable ? '当前设备禁止更改连接，请核对设备状态。'
    : !config.can_save_endpoint ? '未指定启动配置文件，仅可临时连接。'
    : connected ? '修改地址前请先断开。保存后重启仍使用当前地址。'
    : '连接验证通过后可保存配置。';
}

/** @param {DeviceName} name @param {Device} device @param {EndpointAction} action */
async function manageEndpoint(name, device, action) {
  if (pending || !device.config) return;
  const form = byId(`${name}-endpoint-form`);
  const result = byId(`${name}-result`);
  /** @type {Record<string, string|boolean|number>} */
  const body = { connection_id: device.config.connection_id };
  if (action === 'connect') {
    for (const input of form.querySelectorAll('input')) {
      body[input.name] = input.name === 'host' ? input.value.trim() : input.valueAsNumber;
    }
  } else if (action === 'reconnect') {
    body.host = device.config.host;
    body.reconnect = true;
  }
  const route = { connect: 'connection', reconnect: 'connection', disconnect: 'disconnect', save: 'connection/save' };
  const done = { connect: '连接已验证', reconnect: '已重新建立连接', disconnect: '已断开连接', save: '已保存到启动配置，重启后生效' };
  pending = true;
  result.dataset.state = 'pending';
  result.textContent = action === 'save' ? '正在保存配置…' : '正在处理连接…';
  render();
  let message = '';
  let success = false;
  try {
    const { code, data } = await request(`${device.path}/${route[action]}`, body);
    success = code === 200 && data.ok;
    message = success ? done[action] : data.message || `请求失败（HTTP ${code}）`;
  } catch {
    message = '未收到响应，请刷新状态并核对当前连接。';
  } finally {
    if (refreshing) await refreshing;
    await refresh();
    pending = false;
    render();
    result.dataset.state = success ? 'online' : 'error';
    result.textContent = message;
  }
}

/**
 * @template S
 * @param {DeviceName} name
 * @param {Device<S>} device
 * @param {(status:S)=>string} describe
 * @param {(status:S)=>boolean} warning
 */
function renderDevice(name, device, describe, warning) {
  const { config, sample, fresh, error } = device;
  const state = byId(`${name}-state`);
  const note = byId(`${name}-note`);
  renderEndpoint(name, device);
  byId(`${name}-endpoint`).textContent = config?.endpoint || '尚未配置地址';
  state.dataset.state = fresh && sample ? (warning(sample.status) ? 'warning' : 'ready') : 'unknown';
  state.textContent = fresh && sample ? describe(sample.status) : (error || config?.session_connected ? '当前状态未知' : '未连接');
  if (!fresh && sample?.sampled_at) {
    const timestamp = new Date(sample.sampled_at * 1000).toLocaleTimeString();
    note.textContent = `${error ? `${error}。` : ''}上次 ${timestamp} · ${describe(sample.status)}`;
  } else {
    note.textContent = error || config?.blocked_reason || '';
  }
}

function controlBlockers() {
  const reasons = [];
  if (!robot.config?.session_connected) {
    reasons.push('请先连接机械臂');
  } else {
    if (!robot.config.start_allowed) reasons.push(robot.config.blocked_reason || '机械臂启动控制未启用');
    if (!robot.fresh || !robot.sample) {
      reasons.push('机械臂当前反馈未知');
    } else {
      const arm = robot.sample.status;
      if (!arm.remote || !arm.safety_ok || arm.fault || arm.running || arm.paused) {
        reasons.push(describeRobot(arm));
      }
    }
  }
  if (!agv.config?.session_connected) {
    reasons.push('请先连接 AGV');
  } else if (!agv.fresh || !agv.sample) {
    reasons.push('AGV 当前反馈未知');
  } else {
    const vehicle = agv.sample.status;
    if (vehicle.emergency.active) reasons.push('AGV 急停已激活');
    if (!vehicle.speed.is_stop || ![0, 4, 5, 6].includes(vehicle.navigation.task_status)) {
      reasons.push('等待 AGV 停稳并结束导航');
    }
    if (![1, 3].includes(vehicle.location_status)) reasons.push('AGV 定位未确认');
  }
  return reasons.join('。');
}

/** @param {string} id @param {string} message */
function renderBlocker(id, message) {
  const hint = byId(id);
  if (hint.textContent !== message) hint.textContent = message;
  hint.hidden = !message;
}

function renderRobotControls() {
  const { config, sample, fresh } = robot;
  const status = sample?.status;
  const blocked = pending ? '正在处理请求'
    : !config?.session_connected ? '请先连接机械臂'
    : !fresh || !status ? '等待机械臂实时反馈'
    : !status.remote || !status.safety_ok ? describeRobot(status)
    : '';
  robotSpeed.disabled = Boolean(blocked || status?.fault);
  const vehicle = agv.fresh ? agv.sample?.status : null;
  const canResumeAtStation = vehicle && vehicle.speed.is_stop && !vehicle.emergency.active
    && [0, 4, 5, 6].includes(vehicle.navigation.task_status) && [1, 3].includes(vehicle.location_status);
  /** @type {Record<string,string>} */
  const reasons = {
    pause: !Number.isInteger(config?.inputs?.pause) ? '未绑定暂停输入'
      : status?.paused || !status?.running ? '程序运行中可暂停'
      : status.fault ? '请先处理机械臂故障' : '',
    resume: !status?.paused ? '暂停后可继续当前程序'
      : status.fault || !status.motor ? '继续前须排除故障并确认电机使能'
      : !config?.start_allowed ? config?.blocked_reason || '机械臂控制不可用'
      : !canResumeAtStation ? '继续前须确认 AGV 已连接、停稳且定位有效' : '',
    stop: !Number.isInteger(config?.inputs?.stop) ? '未绑定停止输入'
      : !status?.running && !status?.paused ? '当前没有运行或暂停中的程序' : '',
    clear_errors: !Number.isInteger(config?.inputs?.clear_error) ? '未绑定清错输入'
      : status?.running || status?.paused ? '程序停止后可清除错误' : '',
    set_speed: status?.fault ? '请先处理机械臂故障'
      : !robotSpeed.validity.valid ? '请输入 1–100 的整数百分比' : '',
  };
  for (const [action, button] of Object.entries(robotControlButtons)) {
    const reason = blocked || reasons[action];
    button.disabled = Boolean(reason);
    button.title = reason;
  }
  const missing = ['stop', 'pause'].filter(key => !Number.isInteger(config?.inputs?.[key]));
  const mappingHint = config?.session_connected && missing.length
    ? missing.map(key => reasons[key]).join('，') + '。请核对 Elements 远程模式映射。' : '';
  renderBlocker('robot-control-hint', [blocked || (status?.paused ? reasons.resume : ''), mappingHint].filter(Boolean).join(' '));
}

/** @param {QueueTask} task */
function taskText(task) {
  const text = baseTaskText(task);
  return task.parameters?.force_calibration ? `${text} · 力控标定` : text;
}

/** @param {QueueTask} task */
function baseTaskText(task) {
  const {kind, parameters: params} = task;
  if (kind === 'vision') {
    const item = programs.find(({ program_id }) => program_id === params.program_id);
    const mode = item?.int3_options?.find(([value]) => value === params.int3);
    const plateText = params.int2 === null ? '' : ` · ${params.int2} 号盘`;
    return `视觉检测 · ${params.program_id} · ${item?.name ?? '程序'}${mode ? ` · ${mode[1]}` : ''}${plateText}`;
  }
  if (kind === 'home') return `回 Home · ${params.target_ids.join(' → ')}`;
  if (kind === 'navigate') return `AGV → ${params.target_ids.join(' → ')}`;
  const item = programs.find(({ program_id }) => program_id === params.program_id);
  const label = item ? `${params.program_id} · ${item.name}` : `程序 ${params.program_id}`;
  const option = item?.int2_options?.find(([value]) => value === params.int2);
  if (option) return `${label} · ${option[1]}`;
  return params.int2 === null ? label : `${label} · ${params.int2} 号盘`;
}

/** @param {string} label @param {string} description @param {boolean} disabled @param {()=>void} action */
function queueButton(label, description, disabled, action) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'button refresh-button';
  button.textContent = label;
  button.setAttribute('aria-label', description);
  button.disabled = disabled;
  button.addEventListener('click', action);
  return button;
}

/** @param {string[]} previousOrder @param {number} index @param {number} offset */
function moveTask(previousOrder, index, offset) {
  const order = [...previousOrder];
  const [task] = order.splice(index, 1);
  order.splice(index + offset, 0, task);
  submit('/api/tasks/reorder', { task_ids: order, expected_order: previousOrder }, '正在调整等待顺序…');
}

function renderControlLock() {
  const config = robot.config;
  const panel = byId('control-lock');
  panel.hidden = !config?.control_locked;
  if (panel.hidden || !config || !queue) return;
  const failure = config.startup_failure;
  const inputs = config.inputs;
  const outputs = config.outputs;
  const last = failure?.last;
  byId('lock-title').textContent = failure
    ? `程序 ${failure.program_id} · 未确认「${failure.stage}」 · 诊断号 ${failure.trace}`
    : '机器人控制结果未确认，后续启动已锁定';
  let signals = '';
  let check = '';
  if (failure) {
    const ack = failure.start_acknowledged;
    const receipt = ack === null ? '未发出启动写入' : ack ? '启动写入已应答' : '启动写入应答未知';
    signals = `${receipt} · 启动流程耗时 ${failure.elapsed_ms} ms`;
    if (last) {
      signals += `。最后反馈为工程 ID ${last.plan_id ?? '未知'}，请求 BitOut${outputs.request}=${Number(last.request)}，`
        + `运行 BitOut${outputs.running}=${Number(last.running)}，远程 BitOut${outputs.remote}=${Number(last.remote)}。`;
    } else signals += '。未取得有效反馈。';
    if (failure.before_id === failure.program_id) {
      check = `启动前工程 ID 已是 ${failure.program_id}，相同的回读值无法证明本次确认生效。`;
    }
    check += `请在 Elements 核对确认程序 BitIn${inputs.validate}、允许运动 BitIn${inputs.allow_move} 和启动程序 BitIn${inputs.start}。`;
  }
  renderBlocker('lock-signals', signals);
  renderBlocker('lock-check', check);
  const count = queue.pending.length;
  const impact = count ? `取消 ${count} 条等待任务并` : '';
  byId('lock-recovery').textContent = `请勿重复下发。「恢复调度」无法解锁。现场确认设备停稳、输入无误后，「清空任务并恢复」会${impact}解除控制锁、恢复调度。使用电批前请重新核对握手是否就绪。`;
}

function renderQueue() {
  byId('task-queue').hidden = queue === null;
  if (!queue) return;
  renderControlLock();
  byId('queue-recover').disabled = pending || Boolean(queue.active) || serverTask?.http_status === null
    || !robot.config || !agv.config;
  const key = JSON.stringify([queue, programs, pending]);
  if (key === queueRenderKey) return;
  queueRenderKey = key;

  const toggle = byId('queue-toggle');
  toggle.textContent = queue.paused ? '恢复调度' : '暂停调度';
  toggle.disabled = pending;
  const state = byId('queue-state');
  state.textContent = queue.paused ? `${queue.pause_reason || '调度已暂停'} · ${queue.pending.length} 条等待`
    : (queue.active ? `正在调度 · ${queue.pending.length} 条等待` : (queue.pending.length ? `${queue.pending.length} 条等待` : '队列空闲'));
  state.dataset.state = queue.paused ? 'error' : '';
  renderBlocker('queue-current', queue.active ? `${taskText(queue.active)} · ${queue.active.message}` : '');
  const order = queue.pending.map(({ id }) => id);
  const waiting = queue.pending.map((task, index) => {
    const row = document.createElement('li');
    const line = document.createElement('div');
    line.className = 'queue-row';
    const name = document.createElement('span');
    const title = taskText(task);
    name.textContent = title;
    const actions = document.createElement('div');
    actions.className = 'queue-actions';
    actions.append(
      queueButton('上移', `上移 ${title}`, pending || index === 0, () => moveTask(order, index, -1)),
      queueButton('下移', `下移 ${title}`, pending || index + 1 === order.length, () => moveTask(order, index, 1)),
      queueButton('取消', `取消 ${title}`, pending, () => submit('/api/tasks/cancel', { task_id: task.id }, '正在取消等待任务…')),
    );
    line.append(name, actions);
    row.append(line);
    return row;
  });
  byId('queue-pending').replaceChildren(...waiting);
  byId('queue-history').hidden = queue.history.length === 0;
  byId('queue-finished').replaceChildren(...queue.history.map((task) => {
    const row = document.createElement('li');
    const label = { completed: '已完成', cancelled: '已取消', failed: '失败', unknown: '待核对' }[task.state];
    row.textContent = `${taskText(task)} · ${label} · ${task.message}`;
    return row;
  }));
}

function renderPreview() {
  const { state } = preview;
  const toggle = byId('preview-toggle');
  const text = byId('preview-state');
  const open = byId('preview-open');
  if (!state) {
    text.dataset.state = 'unknown';
    text.textContent = preview.error || '读取状态中';
    toggle.disabled = true;
    open.hidden = true;
    return;
  }
  text.dataset.state = state.enabled ? 'ready' : '';
  text.textContent = !state.cameras_available ? '未配置相机服务'
    : state.enabled ? `已开启 · ${state.viewers} 路观看 · 在线相机 ${state.cameras_online} 台` : '已关闭 · 不占用带宽';
  toggle.textContent = state.enabled ? '关闭预览' : '开启预览';
  toggle.disabled = pending || !state.cameras_available;
  open.hidden = !state.enabled;
}

function render() {
  renderPreview();
  renderDevice('robot', robot, describeRobot, (status) => !status.safety_ok || status.fault || status.running || status.paused || !status.remote);
  renderRobotControls();
  renderDevice('agv', agv, describeAgv, (status) => status.emergency.active || !status.speed.is_stop || [1, 2, 3, 5].includes(status.navigation.task_status));
  /** @type {[string|number,string][]} */
  const options = programs.map(({ program_id, name }) => [program_id, `${program_id} · ${name}`]);
  if (homeTask) options.push([homeTask.kind, homeTask.name]);
  setOptions(program, '选择任务', options);
  const returningHome = homeTask !== null && program.value === homeTask.kind;
  const selected = programs.find(({ program_id }) => program_id === Number(program.value));
  const requiresPlate = selected?.requires_plate === true;
  const powerOptions = selected?.int2_options || [];
  const defaultPower = powerOptions.find(([value]) => value === selected?.int2_default);
  setOptions(power, defaultPower ? `默认 · ${defaultPower[1]}` : '选择电源操作', powerOptions);
  byId('power-field').hidden = powerOptions.length === 0;
  const int3Options = selected?.int3_options || [];
  const defaultInt3 = int3Options.find(([value]) => value === selected?.int3_default);
  setOptions(int3, defaultInt3 ? `默认 · ${defaultInt3[1]}` : '选择检测类型', int3Options);
  byId('int3-field').hidden = int3Options.length === 0;
  int3.disabled = pending || int3Options.length === 0;
  const needsStation = !returningHome && Boolean(selected?.station);
  byId('calibration-field').hidden = !needsStation;
  forceCalibration.disabled = pending || !needsStation;
  if (!needsStation) forceCalibration.checked = false;
  const allowedPlates = plates.filter((item) => !selected?.capability || item[selected.capability] === true);
  setOptions(plate, '选择测试盘', allowedPlates.map(({ int2, name }) => [int2, `${int2} · ${name || '名称未登记'}`]));
  byId('plate-field').hidden = !requiresPlate;
  plate.required = requiresPlate;
  program.disabled = pending || !catalogLoaded;
  plate.disabled = pending || !requiresPlate;
  power.disabled = pending || powerOptions.length === 0;
  byId('program-station').textContent = returningHome
    && homeTask ? `Home 工位 ${homeTask.station}，移动前由服务确认机械臂 IDLE。`
    : selected
    ? (selected.station ? `需要 ${selected.station}。跨站时先导航，到站后自动启用二次定位。` : '此程序可在当前站点执行。')
    : '选择任务后显示所需工位。';
  byId('program-confirm-text').textContent = returningHome
    ? '我已确认现场允许返回 Home' : '我已确认现场允许执行此程序';
  const waiting = serverTask?.http_status === null;
  const taskLabel = serverTask?.path === '/api/agv/navigate' ? 'AGV 导航' : '执行程序';
  const alreadyShown = serverTask && byId('request-message').textContent.includes(serverTask.message);
  const taskHint = serverTask && (waiting || !alreadyShown) ? `${taskLabel} · ${serverTask.message}` : '';
  byId('server-task').dataset.state = (serverTask?.http_status ?? 0) >= 400 ? 'error' : '';
  renderBlocker('server-task', taskHint);
  const deviceBlocker = pending ? '正在处理请求' : (queue ? '' : (waiting && serverTask ? serverTask.message : controlBlockers()));
  const visionTask = !returningHome && VISION_PROGRAMS.includes(Number(program.value));
  const selectionBlocker = returningHome ? (queue ? '' : '正在读取任务队列')
    : !selected ? '请选择任务' : (requiresPlate && !plate.value ? '请选择测试盘'
    : int3Options.length && !defaultInt3 && !int3.value ? '请选择检测类型'
    : visionTask && !queue ? '视觉任务需要启用任务队列'
    : visionTask && preview.state && !preview.state.cameras_available ? '未配置相机服务，无法执行视觉任务' : '');
  const programBlocker = deviceBlocker || selectionBlocker;
  renderBlocker('program-blocker', programBlocker);
  programConfirm.disabled = Boolean(programBlocker);
  if (programConfirm.disabled) programConfirm.checked = false;
  byId('program-submit').disabled = !programConfirm.checked;
  byId('program-submit').textContent = queue ? '任务加入队列' : '下发程序';
  renderQueue();
}

/** @param {string} message @param {string} state @param {{path:string,[key:string]:unknown}} details */
function showResult(message, state, details) {
  const resultIds = details.path === robotControlPath ? ['request-message', 'robot-control-result'] : ['request-message'];
  for (const id of resultIds) {
    const result = byId(id);
    result.textContent = message;
    result.dataset.state = state;
    result.hidden = false;
  }
  byId('request-data').textContent = JSON.stringify(details, null, 2);
  byId('request-details').hidden = false;
}

/** @param {string} path @param {Record<string,unknown>} body @param {string} label */
async function submit(path, body, label) {
  if (pending) return;
  pending = true;
  try {
    if (path === '/api/tasks') {
      const key = JSON.stringify(body);
      const prior = sessionStorage.getItem('md-pending-task');
      const saved = prior && JSON.parse(prior);
      const id = saved?.key === key ? saved.id : Array.from(crypto.getRandomValues(new Uint32Array(4)), v => v.toString(16).padStart(8, '0')).join('');
      sessionStorage.setItem('md-pending-task', JSON.stringify({ key, id }));
      body = { ...body, request_id: id };
    }
  } catch {
    pending = false;
    showResult('无法保存请求编号，请检查浏览器会话存储。任务未提交。', 'error', { path });
    return;
  }
  const details = { method: 'POST', path, request: body };
  showResult(label, 'pending', details);
  render();
  try {
    const { code, data } = await request(path, body);
    if (path === '/api/tasks' && code < 500) sessionStorage.removeItem('md-pending-task');
    const queueOperation = path.startsWith('/api/tasks');
    const success = code >= 200 && code < 300;
    /** @type {Record<string,string>} */
    const robotResult = {
      pause: '程序已暂停',
      resume: '当前程序已继续',
      stop: '程序已停止，队列已暂停调度',
      clear_errors: '机械臂故障反馈已清除',
      set_speed: `控制器已确认写入 ${data.speed}% 速度倍率`,
    };
    if (success && path === '/api/tasks/recover') {
      queue = data;
      serverTask = null;
      programConfirm.checked = false;
    }
    const status = data.outcome === 'started' ? '程序已启动'
      : data.outcome === 'dispatched' ? '导航已下发'
      : data.outcome === 'unknown' ? '执行结果未知'
      : code === 202 ? '入队成功'
      : !success ? `请求失败（HTTP ${code}）`
      : path === robotControlPath ? robotResult[String(body.action)]
      : path === '/api/preview/state' ? (data.enabled ? '人工预览已开启' : '人工预览已关闭')
      : queueOperation ? '队列已更新' : '连接成功';
    const detail = data.message ? ` · ${data.message}` : '';
    showResult(status + detail, success ? 'connected' : 'error', { ...details, code, response: data });
  } catch (error) {
    showResult('响应未确认。请核对设备状态后再操作。', 'error', { ...details, error: error instanceof Error ? error.message : String(error) });
  } finally {
    if (path === robotControlPath && refreshing) await refreshing;
    pending = false;
    Object.values(devices).forEach((device) => { device.fresh = false; });
    await refresh();
  }
}

/** @param {ControlAction} action */
function requestRobotControl(action) {
  renderRobotControls();
  const button = robotControlButtons[action];
  if (button.disabled || !robot.config) return;
  /** @type {{action:ControlAction,connection_id:number,confirmed:boolean,speed?:number}} */
  const body = { action, connection_id: robot.config.connection_id, confirmed: true };
  if (action === 'set_speed') body.speed = robotSpeed.valueAsNumber;
  const label = button.textContent;
  const confirmation = action === 'stop' ? '停止当前机器人程序，并暂停后续任务调度？'
    : action === 'set_speed' ? `将速度倍率设置为 ${body.speed}%？` : `确认${label}？`;
  if (window.confirm(confirmation)) submit(robotControlPath, body, `正在${label}…`);
}

for (const action of /** @type {const} */ (['pause', 'resume', 'stop', 'clear_errors'])) {
  robotControlButtons[action].addEventListener('click', () => requestRobotControl(action));
}
robotSpeed.addEventListener('input', renderRobotControls);
byId('robot-control-form').addEventListener('submit', (event) => {
  event.preventDefault();
  requestRobotControl('set_speed');
});

byId('program-form').addEventListener('submit', (event) => {
  event.preventDefault();
  if (byId('program-submit').disabled) return;
  if (homeTask && program.value === homeTask.kind) {
    submit('/api/tasks', { kind: homeTask.kind, confirmed: true }, '正在加入回 Home 任务…');
    return;
  }
  /** @type {ProgramBody} */
  const body = { program_id: Number(program.value), confirmed: true };
  if (!plate.disabled) body.int2 = Number(plate.value);
  if (!power.disabled && power.value !== '') body.int2 = Number(power.value);
  if (!int3.disabled && int3.value !== '') body.int3 = Number(int3.value);
  if (!forceCalibration.disabled && forceCalibration.checked) body.force_calibration = true;
  if (VISION_PROGRAMS.includes(body.program_id) && queue) {
    submit('/api/tasks', { ...body, kind: 'vision' }, '正在加入视觉检测任务…');
    return;
  }
  if (queue) {
    submit('/api/tasks', { ...body, kind: 'program' }, '正在加入任务队列…');
    return;
  }
  if (!robot.config) return;
  body.connection_id = robot.config.connection_id;
  submit('/api/programs/start', body, '等待服务完成联锁检查、按需导航和程序启动…');
});
byId('queue-toggle').addEventListener('click', () => {
  if (queue) submit(queue.paused ? '/api/tasks/resume' : '/api/tasks/pause', {}, '正在更新调度状态…');
});
byId('queue-recover').addEventListener('click', () => {
  if (byId('queue-recover').disabled || !queue || !robot.config || !agv.config) return;
  const expectedOrder = queue.pending.map(({ id }) => id);
  const confirmed = window.confirm(
    `将取消 ${expectedOrder.length} 条等待任务。请确认机械臂和 AGV 已停稳，并已核对控制输入和盘的位置。恢复后需要重新下发任务。`
  );
  if (confirmed) submit('/api/tasks/recover', {
    confirmed, expected_order: expectedOrder,
    connection_id: robot.config.connection_id, agv_connection_id: agv.config.connection_id,
  }, '正在核对设备反馈并恢复控制…');
});
for (const name of /** @type {const} */ (['robot', 'agv'])) {
  const device = devices[name];
  const form = byId(`${name}-endpoint-form`);
  const more = form.querySelector('details');
  if (more) form.addEventListener('invalid', () => { more.open = true; }, true);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (!byId(`${name}-connect`).disabled && !device.config?.session_connected) manageEndpoint(name, device, 'connect');
  });
  for (const action of /** @type {const} */ (['reconnect', 'disconnect', 'save'])) {
    byId(`${name}-${action}`).addEventListener('click', () => manageEndpoint(name, device, action));
  }
}
byId('preview-toggle').addEventListener('click', () => {
  if (!preview.state || byId('preview-toggle').disabled) return;
  submit('/api/preview/state', { enabled: !preview.state.enabled }, preview.state.enabled ? '正在关闭预览…' : '正在开启预览…');
});
for (const input of [program, plate, power, int3]) {
  input.addEventListener('change', () => { programConfirm.checked = false; render(); });
}
forceCalibration.addEventListener('change', () => { programConfirm.checked = false; render(); });
programConfirm.addEventListener('change', render);
byId('refresh-feedback').addEventListener('click', refresh);
document.addEventListener('visibilitychange', () => {
  clearTimeout(timer);
  if (document.hidden) {
    closeEvents();
  } else {
    connectEvents();
    refresh();
  }
});
refresh();
connectEvents();
