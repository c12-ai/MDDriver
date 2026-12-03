const byId = (id) => document.getElementById(id);
const program = byId('program-id');
const plate = byId('plate-id');
const station = byId('station-id');
const programConfirm = byId('program-confirm');
const navigationConfirm = byId('navigation-confirm');
const devices = {
  robot: { path: '/api', config: null, sample: null, fresh: false, error: '' },
  agv: { path: '/api/agv', config: null, sample: null, fresh: false, error: '' },
};
const robot = devices.robot;
const agv = devices.agv;
let programs = [];
let plates = [];
let catalogLoaded = false;
let pending = false;
let serverTask = null;
let taskReportAvailable = true;
let queue = null;
let queueAvailable = true;
let queueRenderKey = '';
let refreshing;
let timer;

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

async function readDevice(device) {
  try {
    const { code, data } = await request(`${device.path}/config`);
    if (code !== 200) throw new Error(data.message || `配置读取失败（HTTP ${code}）`);
    if (data.connection_id !== device.config?.connection_id) {
      device.sample = null;
      device.fresh = false;
      device.error = '';
      programConfirm.checked = false;
      navigationConfirm.checked = false;
    }
    device.config = data;
    if (!data.session_connected) {
      device.fresh = false;
      return;
    }
    const query = new URLSearchParams({ poll: 1, connection_id: data.connection_id });
    if (device === robot) query.set('include_plan_id', '1');
    const feedback = await request(`${device.path}/status?${query}`);
    if (feedback.data.session_connected === false) device.config.session_connected = false;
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
    device.error = error.message || '反馈读取失败';
  }
}

function refresh() {
  if (refreshing) return refreshing;
  clearTimeout(timer);
  const jobs = [...Object.values(devices).map(readDevice), readTask(), readQueue()];
  if (!catalogLoaded) jobs.push(readCatalog());
  refreshing = Promise.all(jobs).finally(() => {
    refreshing = null;
    render();
    if (!document.hidden) timer = setTimeout(refresh, 1500);
  });
  return refreshing;
}

function setOptions(select, label, entries) {
  const values = JSON.stringify(entries);
  if (select.dataset.values === values) return;
  const previous = select.value;
  select.replaceChildren(new Option(label, ''), ...entries.map(([value, name]) => new Option(name, value)));
  if (entries.some(([value]) => String(value) === previous)) select.value = previous;
  select.dataset.values = values;
}

function describeRobot(status) {
  if (!status.safety_ok) return '急停未解除';
  if (status.fault) return '机械臂故障';
  if (status.paused) return `程序 ${status.plan_id} 已暂停`;
  if (status.running) return `程序 ${status.plan_id} 正在运行`;
  return status.remote ? '机械臂已停止' : '请切换到远程模式';
}

function describeAgv(status) {
  const { current_station: site } = status.pose;
  if (status.emergency.active) return 'AGV 急停已激活';
  return `${site || '站点未知'} · ${status.navigation.task_status_text} · ${status.speed.is_stop ? '已停止' : '移动中'}`;
}

function renderDevice(name, device, describe, warning) {
  const { config, sample, fresh, error } = device;
  const state = byId(`${name}-state`);
  const note = byId(`${name}-note`);
  const connect = byId(`${name}-connect`);
  byId(`${name}-endpoint`).textContent = config?.endpoint || '尚未配置地址';
  connect.hidden = config?.session_connected === true;
  connect.disabled = pending || !config?.host || (name === 'agv' && !config.sdk_available);
  state.dataset.state = fresh ? (warning(sample.status) ? 'warning' : 'ready') : 'unknown';
  state.textContent = fresh ? describe(sample.status) : (error || config?.session_connected ? '当前状态未知' : '未连接');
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
    if (!robot.fresh) {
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
  } else if (!agv.fresh) {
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

function renderBlocker(id, message) {
  const hint = byId(id);
  if (hint.textContent !== message) hint.textContent = message;
  hint.hidden = !message;
}

function taskText(task) {
  const params = task.parameters;
  if (task.kind === 'navigate') return `AGV → ${params.target_ids.join(' → ')}`;
  const item = programs.find(({ program_id }) => program_id === params.program_id);
  const label = item ? `${params.program_id} · ${item.name}` : `程序 ${params.program_id}`;
  return params.int2 === null ? label : `${label} · ${params.int2} 号盘`;
}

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

function moveTask(previousOrder, index, offset) {
  const order = [...previousOrder];
  const [task] = order.splice(index, 1);
  order.splice(index + offset, 0, task);
  submit('/api/tasks/reorder', { task_ids: order, expected_order: previousOrder }, '正在调整等待顺序…');
}

function renderQueue() {
  byId('task-queue').hidden = queue === null;
  if (!queue) return;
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

function render() {
  renderDevice('robot', robot, describeRobot, (status) => !status.safety_ok || status.fault || status.running || status.paused || !status.remote);
  renderDevice('agv', agv, describeAgv, (status) => status.emergency.active || !status.speed.is_stop || [1, 2, 3, 5].includes(status.navigation.task_status));
  setOptions(program, '选择程序', programs.map(({ program_id, name }) => [program_id, `${program_id} · ${name}`]));
  setOptions(station, '选择目标站点', (agv.config?.stations || []).map((name) => [name, name]));
  const selected = programs.find(({ program_id }) => program_id === Number(program.value));
  const requiresPlate = selected?.requires_plate === true;
  const allowedPlates = plates.filter((item) => !selected?.capability || item[selected.capability] === true);
  setOptions(plate, '选择测试盘', allowedPlates.map(({ int2, name }) => [int2, `${int2} · ${name || '名称未登记'}`]));
  byId('plate-field').hidden = !requiresPlate;
  plate.required = requiresPlate;
  program.disabled = pending || !catalogLoaded;
  plate.disabled = pending || !requiresPlate;
  station.disabled = pending || !agv.config?.stations?.length;
  byId('program-station').textContent = selected
    ? (selected.station ? `需要 ${selected.station}。跨站时先导航，到站后自动启用二次定位。` : '此程序可在当前站点执行。')
    : '选择程序后显示所需站点。';
  const atTarget = agv.fresh && station.value && agv.sample.status.pose.current_station === station.value;
  byId('navigation-note').textContent = !queue && atTarget ? 'AGV 已在目标站点。' : '调度时由服务确认机械臂 IDLE。';
  const waiting = serverTask?.http_status === null;
  const taskLabel = serverTask?.path === '/api/agv/navigate' ? 'AGV 导航' : '执行程序';
  const alreadyShown = serverTask && byId('request-message').textContent.includes(serverTask.message);
  const taskHint = serverTask && (waiting || !alreadyShown) ? `${taskLabel} · ${serverTask.message}` : '';
  byId('server-task').dataset.state = serverTask?.http_status >= 400 ? 'error' : '';
  renderBlocker('server-task', taskHint);
  const deviceBlocker = pending ? '正在处理请求' : (queue ? '' : (waiting ? serverTask.message : controlBlockers()));
  const programBlocker = deviceBlocker || (!selected ? '请选择程序' : (requiresPlate && !plate.value ? '请选择测试盘' : ''));
  const navigationBlocker = deviceBlocker || (!station.value ? '请选择目标站点' : '');
  renderBlocker('program-blocker', programBlocker);
  renderBlocker('navigation-blocker', navigationBlocker);
  programConfirm.disabled = Boolean(programBlocker);
  navigationConfirm.disabled = Boolean(navigationBlocker || (!queue && atTarget));
  if (programConfirm.disabled) programConfirm.checked = false;
  if (navigationConfirm.disabled) navigationConfirm.checked = false;
  byId('program-submit').disabled = !programConfirm.checked;
  byId('navigation-submit').disabled = !navigationConfirm.checked;
  byId('program-submit').textContent = queue ? '程序加入队列' : '下发程序';
  byId('navigation-submit').textContent = queue ? '导航加入队列' : '下发导航';
  renderQueue();
}

function showResult(message, state, details) {
  const result = byId('request-message');
  result.textContent = message;
  result.dataset.state = state;
  byId('request-data').textContent = JSON.stringify(details, null, 2);
  byId('request-details').hidden = false;
}

async function submit(path, body, label) {
  if (pending) return;
  pending = true;
  const details = { method: 'POST', path, request: body };
  showResult(label, 'pending', details);
  render();
  try {
    const { code, data } = await request(path, body);
    const queueOperation = path.startsWith('/api/tasks');
    const success = code >= 200 && code < 300;
    const status = data.outcome === 'started' ? '程序已启动'
      : data.outcome === 'dispatched' ? '导航已下发'
      : data.outcome === 'unknown' ? '执行结果未知'
      : code === 202 ? '入队成功'
      : success ? (queueOperation ? '队列已更新' : '连接成功') : `请求失败（HTTP ${code}）`;
    const detail = data.message ? ` · ${data.message}` : '';
    showResult(status + detail, success ? 'connected' : 'error', { ...details, code, response: data });
  } catch (error) {
    showResult('响应未确认。请核对设备状态后再操作。', 'error', { ...details, error: error.message });
  } finally {
    pending = false;
    Object.values(devices).forEach((device) => { device.fresh = false; });
    await refresh();
  }
}

byId('program-form').addEventListener('submit', (event) => {
  event.preventDefault();
  if (byId('program-submit').disabled) return;
  const body = { program_id: Number(program.value), confirmed: true };
  if (!plate.disabled) body.int2 = Number(plate.value);
  if (queue) {
    submit('/api/tasks', { ...body, kind: 'program' }, '正在加入任务队列…');
    return;
  }
  body.connection_id = robot.config.connection_id;
  submit('/api/programs/start', body, '等待服务完成联锁检查、按需导航和程序启动…');
});
byId('navigation-form').addEventListener('submit', (event) => {
  event.preventDefault();
  if (byId('navigation-submit').disabled) return;
  const body = { target_ids: [station.value], confirmed: true };
  if (queue) {
    submit('/api/tasks', { ...body, kind: 'navigate' }, '正在加入任务队列…');
    return;
  }
  body.connection_id = agv.config.connection_id;
  submit('/api/agv/navigate', body, '等待服务确认 IDLE 并下发导航…');
});
byId('queue-toggle').addEventListener('click', () => {
  if (queue) submit(queue.paused ? '/api/tasks/resume' : '/api/tasks/pause', {}, '正在更新调度状态…');
});
for (const [name, device] of Object.entries(devices)) {
  byId(`${name}-connect`).addEventListener('click', () => {
    const { host, connection_id } = device.config;
    submit(`${device.path}/connection`, { host, connection_id }, '正在建立设备连接…');
  });
}
for (const [input, confirmation] of [[program, programConfirm], [plate, programConfirm], [station, navigationConfirm]]) {
  input.addEventListener('change', () => { confirmation.checked = false; render(); });
}
for (const confirmation of [programConfirm, navigationConfirm]) confirmation.addEventListener('change', render);
byId('refresh-feedback').addEventListener('click', refresh);
document.addEventListener('visibilitychange', () => {
  clearTimeout(timer);
  if (!document.hidden) refresh();
});
refresh();
