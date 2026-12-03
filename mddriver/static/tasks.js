const byId = (id) => document.getElementById(id);
const program = byId('program-id');
const plate = byId('plate-id');
const power = byId('power-action');
const programConfirm = byId('program-confirm');
const devices = {
  robot: { path: '/api', config: null, sample: null, fresh: false, error: '' },
  agv: { path: '/api/agv', config: null, sample: null, fresh: false, error: '' },
};
const robot = devices.robot;
const agv = devices.agv;
let programs = [];
let plates = [];
let homeTask = null;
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
  if (task.kind === 'home') return `回 Home · ${params.target_ids.join(' → ')}`;
  if (task.kind === 'navigate') return `AGV → ${params.target_ids.join(' → ')}`;
  const item = programs.find(({ program_id }) => program_id === params.program_id);
  const label = item ? `${params.program_id} · ${item.name}` : `程序 ${params.program_id}`;
  const option = item?.int2_options?.find(([value]) => value === params.int2);
  if (option) return `${label} · ${option[1]}`;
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

function render() {
  renderDevice('robot', robot, describeRobot, (status) => !status.safety_ok || status.fault || status.running || status.paused || !status.remote);
  renderDevice('agv', agv, describeAgv, (status) => status.emergency.active || !status.speed.is_stop || [1, 2, 3, 5].includes(status.navigation.task_status));
  const options = programs.map(({ program_id, name }) => [program_id, `${program_id} · ${name}`]);
  if (homeTask) options.push([homeTask.kind, homeTask.name]);
  setOptions(program, '选择任务', options);
  const returningHome = program.value === homeTask?.kind;
  const selected = programs.find(({ program_id }) => program_id === Number(program.value));
  const requiresPlate = selected?.requires_plate === true;
  const powerOptions = selected?.int2_options || [];
  const defaultPower = powerOptions.find(([value]) => value === selected.int2_default);
  setOptions(power, defaultPower ? `默认 · ${defaultPower[1]}` : '选择电源操作', powerOptions);
  byId('power-field').hidden = powerOptions.length === 0;
  const allowedPlates = plates.filter((item) => !selected?.capability || item[selected.capability] === true);
  setOptions(plate, '选择测试盘', allowedPlates.map(({ int2, name }) => [int2, `${int2} · ${name || '名称未登记'}`]));
  byId('plate-field').hidden = !requiresPlate;
  plate.required = requiresPlate;
  program.disabled = pending || !catalogLoaded;
  plate.disabled = pending || !requiresPlate;
  power.disabled = pending || powerOptions.length === 0;
  byId('program-station').textContent = returningHome
    ? `Home 工位 ${homeTask.station}，移动前由服务确认机械臂 IDLE。`
    : selected
    ? (selected.station ? `需要 ${selected.station}。跨站时先导航，到站后自动启用二次定位。` : '此程序可在当前站点执行。')
    : '选择任务后显示所需工位。';
  byId('program-confirm-text').textContent = returningHome
    ? '我已确认现场允许返回 Home' : '我已确认现场允许执行此程序';
  const waiting = serverTask?.http_status === null;
  const taskLabel = serverTask?.path === '/api/agv/navigate' ? 'AGV 导航' : '执行程序';
  const alreadyShown = serverTask && byId('request-message').textContent.includes(serverTask.message);
  const taskHint = serverTask && (waiting || !alreadyShown) ? `${taskLabel} · ${serverTask.message}` : '';
  byId('server-task').dataset.state = serverTask?.http_status >= 400 ? 'error' : '';
  renderBlocker('server-task', taskHint);
  const deviceBlocker = pending ? '正在处理请求' : (queue ? '' : (waiting ? serverTask.message : controlBlockers()));
  const selectionBlocker = returningHome ? (queue ? '' : '正在读取任务队列')
    : !selected ? '请选择任务' : (requiresPlate && !plate.value ? '请选择测试盘' : '');
  const programBlocker = deviceBlocker || selectionBlocker;
  renderBlocker('program-blocker', programBlocker);
  programConfirm.disabled = Boolean(programBlocker);
  if (programConfirm.disabled) programConfirm.checked = false;
  byId('program-submit').disabled = !programConfirm.checked;
  byId('program-submit').textContent = queue ? '任务加入队列' : '下发程序';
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
    if (success && path === '/api/tasks/recover') {
      queue = data;
      serverTask = null;
      programConfirm.checked = false;
    }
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
  if (program.value === homeTask?.kind) {
    submit('/api/tasks', { kind: homeTask.kind, confirmed: true }, '正在加入回 Home 任务…');
    return;
  }
  const body = { program_id: Number(program.value), confirmed: true };
  if (!plate.disabled) body.int2 = Number(plate.value);
  if (!power.disabled && power.value !== '') body.int2 = Number(power.value);
  if (queue) {
    submit('/api/tasks', { ...body, kind: 'program' }, '正在加入任务队列…');
    return;
  }
  body.connection_id = robot.config.connection_id;
  submit('/api/programs/start', body, '等待服务完成联锁检查、按需导航和程序启动…');
});
byId('queue-toggle').addEventListener('click', () => {
  if (queue) submit(queue.paused ? '/api/tasks/resume' : '/api/tasks/pause', {}, '正在更新调度状态…');
});
byId('queue-recover').addEventListener('click', () => {
  if (byId('queue-recover').disabled) return;
  const expectedOrder = queue.pending.map(({ id }) => id);
  const confirmed = window.confirm(
    `将取消 ${expectedOrder.length} 条等待任务。请确认机械臂和 AGV 已停稳，并已核对控制输入和盘的位置。恢复后需要重新下发任务。`
  );
  if (confirmed) submit('/api/tasks/recover', {
    confirmed, expected_order: expectedOrder,
    connection_id: robot.config.connection_id, agv_connection_id: agv.config.connection_id,
  }, '正在核对设备反馈并恢复控制…');
});
for (const [name, device] of Object.entries(devices)) {
  byId(`${name}-connect`).addEventListener('click', () => {
    const { host, connection_id } = device.config;
    submit(`${device.path}/connection`, { host, connection_id }, '正在建立设备连接…');
  });
}
for (const input of [program, plate, power]) {
  input.addEventListener('change', () => { programConfirm.checked = false; render(); });
}
programConfirm.addEventListener('change', render);
byId('refresh-feedback').addEventListener('click', refresh);
document.addEventListener('visibilitychange', () => {
  clearTimeout(timer);
  if (!document.hidden) refresh();
});
refresh();
