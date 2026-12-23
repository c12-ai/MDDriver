'use strict';
const byId = (id) => document.getElementById(id);
const setText = (el, text) => { const next = String(text ?? ''); if (el.textContent !== next) el.textContent = next; };
const program = byId('program-id'), plate = byId('plate-id'), power = byId('power-action'), int3 = byId('program-int3');
const forceCalibration = byId('program-force-calibration'), programConfirm = byId('program-confirm'), robotSpeed = byId('robot-speed');
const VISION_PROGRAMS = [11, 12], robotControlPath = '/api/robot/control';
const robotControlButtons = {
  pause: byId('robot-pause'), resume: byId('robot-resume'), stop: byId('robot-stop'),
  clear_errors: byId('robot-clear-errors'), set_speed: byId('robot-set-speed'),
};
const devices = {
  robot: { path: '/api', config: null, sample: null, fresh: false, error: '' },
  agv: { path: '/api/agv', config: null, sample: null, fresh: false, error: '' },
};
const { robot, agv } = devices;

let programs = [], plates = [], homeTask = null, catalogLoaded = false, pending = false;
let serverTask = null, taskReportAvailable = true, queue = null, queueAvailable = true, queueRenderKey = '';
const preview = { state: null, error: '' };
let refreshing, timer, eventSource = null, sseConnected = false, lastEvent = 0;

setInterval(() => {
  if (document.hidden) return;
  if (sseConnected && Date.now() - lastEvent > 30000) { closeEvents(); refresh(); }
  connectEvents();
}, 10000);

async function request(path, body) {
  const res = await fetch(path, body === undefined ? { signal: AbortSignal.timeout(10000) }
    : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  return { code: res.status, data: await res.json() };
}

async function readCatalog() {
  try {
    const [actions, samples] = await Promise.all([request('/api/programs'), request('/api/plates')]);
    if (actions.code !== 200 || samples.code !== 200) throw new Error();
    programs = actions.data.programs; plates = samples.data.plates; homeTask = actions.data.home || null;
    catalogLoaded = true; byId('catalog-error').hidden = true;
  } catch { setText(byId('catalog-error'), '无法读取程序和测试盘列表，请刷新状态。'); byId('catalog-error').hidden = false; }
}
async function readTask() {
  if (!taskReportAvailable) return;
  try { const { code, data } = await request('/api/tasks/current'); if (code === 200) serverTask = data.task; if (code === 404) taskReportAvailable = false; } catch { /* ignore */ }
}
async function readQueue() {
  if (!queueAvailable) return;
  try { const { code, data } = await request('/api/tasks'); if (code === 200) queue = data; if (code === 404) queueAvailable = false; } catch { /* ignore */ }
}
async function readPreview() {
  try { const { code, data } = await request('/api/preview/state'); if (code !== 200) throw new Error(); preview.state = data; preview.error = ''; }
  catch { preview.error = '无法读取预览状态'; }
}

async function readDevice(device) {
  try {
    const { code, data } = await request(`${device.path}/config`);
    if (code !== 200) throw new Error(data.message || `配置读取失败（HTTP ${code}）`);
    if (data.connection_id !== device.config?.connection_id) { device.sample = null; device.fresh = false; device.error = ''; programConfirm.checked = false; }
    device.config = data;
    if (!data.session_connected) { device.fresh = false; return; }
    const query = new URLSearchParams({ poll: 1, connection_id: data.connection_id });
    if (device === robot) query.set('include_plan_id', '1');
    const fb = await request(`${device.path}/status?${query}`);
    if (fb.data.session_connected === false) device.config.session_connected = false;
    if (fb.code !== 200) throw new Error(fb.data.message || `反馈读取失败（HTTP ${fb.code}）`);
    if (!fb.data.status) { device.fresh = false; device.error = '反馈暂不可用'; return; }
    device.sample = fb.data; device.fresh = true; device.error = '';
  } catch (err) { device.fresh = false; device.error = err.message || '反馈读取失败'; }
}

function refresh() {
  if (refreshing) return refreshing;
  clearTimeout(timer);
  const jobs = [readDevice(robot), readDevice(agv), readTask(), readQueue(), readPreview()];
  if (!catalogLoaded) jobs.push(readCatalog());
  refreshing = Promise.all(jobs).finally(() => {
    refreshing = null; render();
    if (!document.hidden && !sseConnected) timer = setTimeout(refresh, 1500);
  });
  return refreshing;
}

function applyDevicePush(device, push) {
  if (push.config.connection_id !== device.config?.connection_id) { device.sample = null; programConfirm.checked = false; }
  device.config = push.config; device.sample = push.sample;
  device.fresh = Boolean(push.config.session_connected && push.sample?.status && !push.error);
  device.error = push.error || '';
}

function connectEvents() {
  if (eventSource || typeof EventSource === 'undefined') return;
  const source = new EventSource('/api/v1/events?heartbeat=1');
  eventSource = source;
  const listen = (name, fn) => source.addEventListener(name, (e) => { lastEvent = Date.now(); fn(JSON.parse(e.data)); render(); });
  source.addEventListener('heartbeat', () => { lastEvent = Date.now(); });
  source.addEventListener('open', () => { lastEvent = Date.now(); sseConnected = true; clearTimeout(timer); });
  listen('snapshot', (d) => {
    applyDevicePush(robot, d.robot); applyDevicePush(agv, d.agv);
    queue = d.queue; queueAvailable = d.queue !== null; taskReportAvailable = d.task_report !== null;
    serverTask = d.task_report ? d.task_report.task : null; preview.state = d.preview; preview.error = '';
    if (!catalogLoaded) readCatalog().then(render);
  });
  listen('queue', (d) => { queue = d; queueAvailable = true; });
  listen('task_report', (d) => { serverTask = d.task; });
  listen('preview', (d) => { preview.state = d; preview.error = ''; });
  listen('robot', (d) => applyDevicePush(robot, d));
  listen('agv', (d) => applyDevicePush(agv, d));
  source.addEventListener('error', () => {
    sseConnected = false;
    if (source.readyState === EventSource.CLOSED) eventSource = null;
    if (!document.hidden && !refreshing) { clearTimeout(timer); timer = setTimeout(refresh, 1500); }
  });
}
const closeEvents = () => { eventSource?.close(); eventSource = null; sseConnected = false; };

function setOptions(select, label, entries) {
  const values = JSON.stringify(entries);
  if (select.dataset.values === values) return;
  const prev = select.value;
  select.replaceChildren(new Option(label, ''), ...entries.map(([v, n]) => new Option(n, v)));
  if (entries.some(([v]) => String(v) === prev)) select.value = prev;
  select.dataset.values = values;
}

const describeRobot = (s) => (!s.safety_ok ? '急停未解除' : s.fault ? '机械臂故障' : s.paused ? `程序 ${s.plan_id} 已暂停` : s.running ? `程序 ${s.plan_id} 正在运行` : s.remote ? '机械臂已停止（远程就绪）' : '请切换到远程模式');
const describeAgv = (s) => (s.emergency.active ? 'AGV 急停已激活' : `${s.pose.current_station || '站点未知'} · ${s.navigation.task_status_text} · ${s.speed.is_stop ? '已停止' : '移动中'}`);
const renderBlocker = (id, msg) => { const h = byId(id); setText(h, msg); h.hidden = !msg; };

function renderEndpoint(name, device) {
  const { config, error, fresh } = device, form = byId(`${name}-endpoint-form`), details = byId(`${name}-endpoint-details`);
  const connected = Boolean(config?.session_connected), editable = config?.can_configure && config.can_reconfigure !== false;
  const arm = robot.fresh && robot.sample.status, v = agv.fresh && agv.sample.status;
  const busy = queue?.active || serverTask?.http_status === null || arm?.running || arm?.paused || (v && (!v.speed.is_stop || ![0, 4, 5, 6].includes(v.navigation.task_status)));
  const locked = pending || !config || Boolean(busy), session = byId(`${name}-session`);
  session.dataset.state = error ? 'error' : fresh ? 'online' : 'offline';
  setText(session, error ? '反馈异常' : !config ? '读取中' : connected ? '已连接' : '未连接');

  const reset = config && form.dataset.revision !== String(config.connection_id);
  for (const input of form.querySelectorAll('input')) { if (reset) input.value = config[input.name] ?? ''; input.disabled = locked || connected || !editable; }
  if (reset) { form.dataset.revision = String(config.connection_id); setText(byId(`${name}-result`), ''); details.open = !connected && Boolean(editable); }

  const connect = byId(`${name}-connect`);
  connect.hidden = connected;
  connect.disabled = locked || !editable || (name === 'agv' && !config.sdk_available);
  for (const a of ['disconnect', 'reconnect']) { const b = byId(`${name}-${a}`); b.hidden = !connected; b.disabled = locked || (a === 'reconnect' && !editable); }
  const saveBtn = byId(`${name}-save`);
  saveBtn.hidden = !connected || !config?.can_save_endpoint;
  saveBtn.disabled = locked || !connected || !fresh || !config?.can_save_endpoint;
  setText(byId(`${name}-hint`), busy ? '任务执行或设备运动中，连接设置已锁定。' : !config || !editable || connected ? '' : '连接验证通过后可保存到启动配置。');
}

async function manageEndpoint(name, device, action) {
  if (pending || !device.config) return;
  const form = byId(`${name}-endpoint-form`), result = byId(`${name}-result`), body = { connection_id: device.config.connection_id };
  if (action === 'connect') for (const i of form.querySelectorAll('input')) body[i.name] = i.name === 'host' ? i.value.trim() : i.valueAsNumber;
  else if (action === 'reconnect') { body.host = device.config.host; body.reconnect = true; }
  const route = { connect: 'connection', reconnect: 'connection', disconnect: 'disconnect', save: 'connection/save' };
  const done = { connect: '连接已验证', reconnect: '已重新建立连接', disconnect: '已断开连接', save: '已保存到启动配置' };
  pending = true; result.dataset.state = 'pending'; setText(result, action === 'save' ? '正在保存配置…' : '正在处理连接…'); render();
  let msg, ok = false;
  try {
    const { code, data } = await request(`${device.path}/${route[action]}`, body);
    ok = code === 200 && data.ok; msg = ok ? done[action] : data.message || `请求失败（HTTP ${code}）`;
  } catch { msg = '未收到响应，请刷新状态并核对当前连接。'; }
  finally { if (refreshing) await refreshing; await refresh(); pending = false; render(); result.dataset.state = ok ? 'online' : 'error'; setText(result, msg); }
}

function renderDevice(name, device, describe, warning) {
  const { config, sample, fresh, error } = device, state = byId(`${name}-state`);
  renderEndpoint(name, device);
  setText(byId(`${name}-endpoint`), config?.endpoint || '尚未配置地址');
  state.dataset.state = fresh ? (warning(sample.status) ? 'warning' : 'ready') : 'unknown';
  setText(state, fresh ? describe(sample.status) : (error || config?.session_connected ? '当前状态未知' : '未连接'));
  setText(byId(`${name}-note`), !fresh && sample?.sampled_at ? `${error ? `${error}。` : ''}上次 ${new Date(sample.sampled_at * 1000).toLocaleTimeString()} · ${describe(sample.status)}` : (error || config?.blocked_reason || ''));
}

function controlBlockers() {
  const r = [];
  if (!robot.config?.session_connected) r.push('请先连接机械臂');
  else {
    if (!robot.config.start_allowed) r.push(robot.config.blocked_reason || '机械臂启动控制未启用');
    if (!robot.fresh) r.push('机械臂当前反馈未知');
    else { const a = robot.sample.status; if (!a.remote || !a.safety_ok || a.fault || a.running || a.paused) r.push(describeRobot(a)); }
  }
  if (!agv.config?.session_connected) r.push('请先连接 AGV');
  else if (!agv.fresh) r.push('AGV 当前反馈未知');
  else {
    const v = agv.sample.status;
    if (v.emergency.active) r.push('AGV 急停已激活');
    if (!v.speed.is_stop || ![0, 4, 5, 6].includes(v.navigation.task_status)) r.push('等待 AGV 停稳并结束导航');
    if (![1, 3].includes(v.location_status)) r.push('AGV 定位未确认');
  }
  return r.join('。');
}

function renderRobotControls() {
  const { config, sample, fresh } = robot, form = byId('robot-control-form'), connected = Boolean(config?.session_connected);
  form.hidden = !connected;
  if (!connected) return;
  const s = sample?.status;
  const blocked = pending ? '正在处理请求' : !fresh ? '等待机械臂实时反馈' : !s.remote || !s.safety_ok ? describeRobot(s) : '';
  robotSpeed.disabled = Boolean(blocked || s?.fault);
  const v = agv.fresh ? agv.sample.status : null;
  const canResume = v && v.speed.is_stop && !v.emergency.active && [0, 4, 5, 6].includes(v.navigation.task_status) && [1, 3].includes(v.location_status);
  const reasons = {
    pause: !Number.isInteger(config?.inputs?.pause) ? '未绑定暂停输入' : s?.paused || !s?.running ? '程序运行中可暂停' : s.fault ? '请先处理机械臂故障' : '',
    resume: !s?.paused ? '暂停后可继续当前程序' : s.fault || !s.motor ? '继续前须排除故障并确认电机使能' : !config.start_allowed ? config.blocked_reason || '机械臂控制不可用' : !canResume ? '继续前须确认 AGV 已连接、停稳且定位有效' : '',
    stop: !Number.isInteger(config?.inputs?.stop) ? '未绑定停止输入' : !s?.running && !s?.paused ? '当前没有运行或暂停中的程序' : '',
    clear_errors: !Number.isInteger(config?.inputs?.clear_error) ? '未绑定清错输入' : s?.running || s?.paused ? '程序停止后可清除错误' : '',
    set_speed: s?.fault ? '请先处理机械臂故障' : !robotSpeed.validity.valid ? '请输入 1–100 的整数百分比' : '',
  };
  robotControlButtons.pause.hidden = Boolean(s?.paused) || !s?.running;
  robotControlButtons.resume.hidden = !s?.paused;
  robotControlButtons.stop.hidden = !s?.running && !s?.paused;
  robotControlButtons.clear_errors.hidden = !s?.fault;
  byId('robot-action-buttons').hidden = ['pause', 'resume', 'stop', 'clear_errors'].every((k) => robotControlButtons[k].hidden);
  for (const [a, btn] of Object.entries(robotControlButtons)) { const r = blocked || reasons[a]; btn.disabled = Boolean(r); btn.title = r; }
  const missing = ['stop', 'pause'].filter((k) => !Number.isInteger(config?.inputs?.[k]));
  renderBlocker('robot-control-hint', [blocked || (s?.paused ? reasons.resume : ''), missing.length ? `${missing.map((k) => reasons[k]).join('，')}。请核对 Elements 远程映射。` : ''].filter(Boolean).join(' '));
}

function taskText(task) {
  const p = task.parameters;
  let base;
  if (task.kind === 'vision') {
    const item = programs.find((x) => x.program_id === p.program_id), m = item?.int3_options?.find(([v]) => v === p.int3);
    base = `视觉检测 · ${p.program_id} · ${item?.name ?? '程序'}${m ? ` · ${m[1]}` : ''}${p.int2 == null ? '' : ` · ${p.int2} 号盘`}`;
  } else if (task.kind === 'home') base = `回 Home · ${p.target_ids.join(' → ')}`;
  else if (task.kind === 'navigate') base = `AGV → ${p.target_ids.join(' → ')}`;
  else {
    const item = programs.find((x) => x.program_id === p.program_id), label = item ? `${p.program_id} · ${item.name}` : `程序 ${p.program_id}`;
    const opt = item?.int2_options?.find(([v]) => v === p.int2);
    base = opt ? `${label} · ${opt[1]}` : (p.int2 == null ? label : `${label} · ${p.int2} 号盘`);
  }
  return p?.force_calibration ? `${base} · 力控标定` : base;
}

function queueButton(label, desc, disabled, fn) {
  const b = Object.assign(document.createElement('button'), { type: 'button', className: 'button refresh-button', textContent: label, disabled });
  b.setAttribute('aria-label', desc); b.addEventListener('click', fn); return b;
}
function moveTask(prev, idx, offset) {
  const order = [...prev], [t] = order.splice(idx, 1);
  order.splice(idx + offset, 0, t);
  submit('/api/tasks/reorder', { task_ids: order, expected_order: prev }, '正在调整等待顺序…');
}

function renderControlLock() {
  const cfg = robot.config, panel = byId('control-lock');
  panel.hidden = !cfg?.control_locked;
  if (panel.hidden) return;
  const f = cfg.startup_failure, { inputs, outputs } = cfg, last = f?.last;
  setText(byId('lock-title'), f ? `程序 ${f.program_id} · 未确认「${f.stage}」 · 诊断号 ${f.trace}` : '机器人控制结果未确认，后续启动已锁定');
  let sig = '', chk = '';
  if (f) {
    sig = `${f.start_acknowledged === null ? '未发出启动写入' : f.start_acknowledged ? '启动写入已应答' : '启动写入应答未知'} · 耗时 ${f.elapsed_ms} ms`
      + (last ? `。最后反馈：工程 ID ${last.plan_id ?? '未知'}，BitOut${outputs.request}=${Number(last.request)}，BitOut${outputs.running}=${Number(last.running)}，BitOut${outputs.remote}=${Number(last.remote)}。` : '。未取得有效反馈。');
    chk = `${f.before_id === f.program_id ? `启动前工程 ID 已是 ${f.program_id}，回读值无法单独证明本次确认生效。` : ''}请在 Elements 核对 BitIn${inputs.validate}、BitIn${inputs.allow_move} 与 BitIn${inputs.start}。`;
  }
  renderBlocker('lock-signals', sig); renderBlocker('lock-check', chk);
  const c = queue.pending.length;
  setText(byId('lock-recovery'), `请勿重复下发。现场确认停稳后，点击「清空任务并恢复」将${c ? `取消 ${c} 条等待任务并` : ''}解除控制锁。`);
}

function renderQueue() {
  byId('task-queue').hidden = queue === null;
  if (!queue) return;
  renderControlLock();
  const recoverBtn = byId('queue-recover');
  recoverBtn.hidden = !Boolean(robot.config?.control_locked || queue.paused || queue.pending.length);
  recoverBtn.disabled = pending || Boolean(queue.active) || serverTask?.http_status === null || !robot.config || !agv.config;

  const key = JSON.stringify([queue, programs, pending]);
  if (key === queueRenderKey) return;
  queueRenderKey = key;

  const toggle = byId('queue-toggle');
  setText(toggle, queue.paused ? '恢复调度' : '暂停调度');
  toggle.disabled = pending;
  const state = byId('queue-state');
  setText(state, queue.paused ? `${queue.pause_reason || '调度已暂停'} · ${queue.pending.length} 条等待`
    : queue.active ? `正在调度 · ${queue.pending.length} 条等待` : queue.pending.length ? `${queue.pending.length} 条等待` : '队列空闲');
  state.dataset.state = queue.paused ? 'warning' : queue.active ? 'online' : '';
  renderBlocker('queue-current', queue.active ? `当前执行：${taskText(queue.active)} · ${queue.active.message}` : '');

  const order = queue.pending.map(({ id }) => id);
  byId('queue-pending').replaceChildren(...queue.pending.map((task, i) => {
    const row = document.createElement('li'), line = Object.assign(document.createElement('div'), { className: 'queue-row' });
    const title = taskText(task), actions = Object.assign(document.createElement('div'), { className: 'queue-actions' });
    actions.append(
      queueButton('上移', `上移 ${title}`, pending || i === 0, () => moveTask(order, i, -1)),
      queueButton('下移', `下移 ${title}`, pending || i + 1 === order.length, () => moveTask(order, i, 1)),
      queueButton('取消', `取消 ${title}`, pending, () => submit('/api/tasks/cancel', { task_id: task.id }, '正在取消等待任务…')),
    );
    line.append(Object.assign(document.createElement('span'), { textContent: title }), actions);
    row.append(line);
    return row;
  }));

  byId('queue-history').hidden = queue.history.length === 0;
  byId('queue-finished').replaceChildren(...queue.history.map((t) => Object.assign(document.createElement('li'), {
    textContent: `${taskText(t)} · ${{ completed: '已完成', cancelled: '已取消', failed: '失败', unknown: '待核对' }[t.state]} · ${t.message}`,
  })));
}

function renderPreview() {
  const { state } = preview, toggle = byId('preview-toggle'), text = byId('preview-state'), open = byId('preview-open'), note = byId('preview-note');
  if (!state) { text.dataset.state = 'unknown'; setText(text, preview.error || '读取状态中'); toggle.disabled = open.hidden = true; return; }
  text.dataset.state = state.enabled ? 'ready' : 'unknown';
  setText(text, !state.cameras_available ? '未配置相机' : state.enabled ? `已开启 · ${state.viewers} 路观看 · 在线 ${state.cameras_online} 台` : '已关闭 · 零带宽占用');
  setText(toggle, state.enabled ? '关闭预览' : '开启预览');
  toggle.hidden = !state.cameras_available;
  toggle.disabled = pending || !state.cameras_available;
  open.hidden = !state.enabled;
  note.hidden = !state.cameras_available || state.enabled;
}

function render() {
  renderPreview();
  renderDevice('robot', robot, describeRobot, (s) => !s.safety_ok || s.fault || s.running || s.paused || !s.remote);
  renderRobotControls();
  renderDevice('agv', agv, describeAgv, (s) => s.emergency.active || !s.speed.is_stop || [1, 2, 3, 5].includes(s.navigation.task_status));

  const opts = programs.map(({ program_id, name }) => [program_id, `${program_id} · ${name}`]);
  if (homeTask) opts.push([homeTask.kind, homeTask.name]);
  setOptions(program, '选择任务', opts);

  const returningHome = program.value === homeTask?.kind, selected = programs.find((p) => p.program_id === Number(program.value));
  const requiresPlate = selected?.requires_plate === true, powerOpts = selected?.int2_options || [], int3Opts = selected?.int3_options || [];
  const defPower = powerOpts.find(([v]) => v === selected.int2_default), defInt3 = int3Opts.find(([v]) => v === selected.int3_default);
  setOptions(power, defPower ? `默认 · ${defPower[1]}` : '选择电源操作', powerOpts);
  byId('power-field').hidden = powerOpts.length === 0;
  setOptions(int3, defInt3 ? `默认 · ${defInt3[1]}` : '选择检测类型', int3Opts);
  byId('int3-field').hidden = int3Opts.length === 0;
  int3.disabled = pending || int3Opts.length === 0;

  const needsStation = !returningHome && Boolean(selected?.station);
  byId('calibration-field').hidden = !needsStation;
  forceCalibration.disabled = pending || !needsStation;
  if (!needsStation) forceCalibration.checked = false;

  setOptions(plate, '选择测试盘', plates.filter((x) => !selected?.capability || x[selected.capability] === true).map(({ int2: id, name }) => [id, `${id} · ${name || '名称未登记'}`]));
  byId('plate-field').hidden = !requiresPlate;
  plate.required = requiresPlate;
  program.disabled = pending || !catalogLoaded;
  plate.disabled = pending || !requiresPlate;
  power.disabled = pending || powerOpts.length === 0;

  setText(byId('program-station'), returningHome ? `Home 工位 ${homeTask.station}，移动前由服务确认机械臂 IDLE。`
    : selected ? (selected.station ? `目标工位 ${selected.station}（跨站自动导航并二次定位）。` : '当前工位直接执行，不触发底盘导航。') : '选择任务后自动显示所需工位与参数。');
  setText(byId('program-confirm-text'), returningHome ? '我已确认现场允许返回 Home' : '我已确认现场允许执行此程序');

  const waiting = serverTask?.http_status === null, alreadyShown = serverTask && byId('request-message').textContent.includes(serverTask.message);
  byId('server-task').dataset.state = serverTask?.http_status >= 400 ? 'error' : '';
  renderBlocker('server-task', serverTask && (waiting || !alreadyShown) ? `${serverTask.path === '/api/agv/navigate' ? 'AGV 导航' : '执行程序'} · ${serverTask.message}` : '');

  const visionTask = !returningHome && VISION_PROGRAMS.includes(Number(program.value));
  const blocker = (pending ? '正在处理请求' : (queue ? '' : (waiting ? serverTask.message : controlBlockers())))
    || (returningHome ? (queue ? '' : '正在读取任务队列') : !selected ? '请选择要下发的任务' : requiresPlate && !plate.value ? '请选择测试盘'
      : int3Opts.length && !defInt3 && !int3.value ? '请选择检测类型' : visionTask && !queue ? '视觉任务需要启用任务队列'
      : visionTask && preview.state && !preview.state.cameras_available ? '未配置相机服务，无法执行视觉任务' : '');
  renderBlocker('program-blocker', blocker);

  byId('program-confirm-wrap').hidden = programConfirm.disabled = Boolean(blocker);
  if (programConfirm.disabled) programConfirm.checked = false;
  byId('program-submit').disabled = !programConfirm.checked;
  setText(byId('program-submit'), queue ? '任务加入队列' : '下发程序');
  renderQueue();
}

function showResult(message, state, details) {
  byId('request-card').hidden = false;
  for (const id of details.path === robotControlPath ? ['request-message', 'robot-control-result'] : ['request-message']) {
    const el = byId(id); setText(el, message); el.dataset.state = state; el.hidden = false;
  }
  setText(byId('request-data'), JSON.stringify(details, null, 2));
  byId('request-details').hidden = false;
}

async function submit(path, body, label) {
  if (pending) return;
  pending = true;
  try {
    if (path === '/api/tasks') {
      const key = JSON.stringify(body), saved = JSON.parse(sessionStorage.getItem('md-pending-task') || 'null');
      const id = saved?.key === key ? saved.id : Array.from(crypto.getRandomValues(new Uint32Array(4)), (v) => v.toString(16).padStart(8, '0')).join('');
      sessionStorage.setItem('md-pending-task', JSON.stringify({ key, id }));
      body = { ...body, request_id: id };
    }
  } catch { pending = false; return showResult('无法保存请求编号，请检查浏览器会话存储。任务未提交。', 'error', { path }); }
  const details = { method: 'POST', path, request: body };
  showResult(label, 'pending', details); render();
  try {
    const { code, data } = await request(path, body);
    if (path === '/api/tasks' && code < 500) sessionStorage.removeItem('md-pending-task');
    const ok = code >= 200 && code < 300;
    const rr = { pause: '程序已暂停', resume: '当前程序已继续', stop: '程序已停止，队列已暂停调度', clear_errors: '机械臂故障反馈已清除', set_speed: `控制器已确认写入 ${data.speed}% 速度倍率` };
    if (ok && path === '/api/tasks/recover') { queue = data; serverTask = null; programConfirm.checked = false; }
    const st = data.outcome === 'started' ? '程序已启动' : data.outcome === 'dispatched' ? '导航已下发' : data.outcome === 'unknown' ? '执行结果未知'
      : code === 202 ? '入队成功' : !ok ? `请求失败（HTTP ${code}）` : path === robotControlPath ? rr[body.action]
      : path === '/api/preview/state' ? (data.enabled ? '人工预览已开启' : '人工预览已关闭') : path.startsWith('/api/tasks') ? '队列已更新' : '连接成功';
    showResult(st + (data.message ? ` · ${data.message}` : ''), ok ? 'connected' : 'error', { ...details, code, response: data });
  } catch (err) { showResult('响应未确认。请核对设备状态后再操作。', 'error', { ...details, error: err.message }); }
  finally { if (path === robotControlPath && refreshing) await refreshing; pending = false; robot.fresh = agv.fresh = false; await refresh(); }
}

function requestRobotControl(action) {
  renderRobotControls();
  const btn = robotControlButtons[action];
  if (btn.disabled) return;
  const body = { action, connection_id: robot.config.connection_id, confirmed: true };
  if (action === 'set_speed') body.speed = robotSpeed.valueAsNumber;
  const label = btn.textContent;
  if (window.confirm(action === 'stop' ? '停止当前机器人程序，并暂停后续任务调度？' : action === 'set_speed' ? `将速度倍率设置为 ${body.speed}%？` : `确认${label}？`)) {
    submit(robotControlPath, body, `正在${label}…`);
  }
}

for (const a of ['pause', 'resume', 'stop', 'clear_errors']) robotControlButtons[a].addEventListener('click', () => requestRobotControl(a));
robotSpeed.addEventListener('input', renderRobotControls);
byId('robot-control-form').addEventListener('submit', (e) => { e.preventDefault(); requestRobotControl('set_speed'); });

byId('program-form').addEventListener('submit', (e) => {
  e.preventDefault();
  if (byId('program-submit').disabled) return;
  if (program.value === homeTask?.kind) return submit('/api/tasks', { kind: homeTask.kind, confirmed: true }, '正在加入回 Home 任务…');
  const body = { program_id: Number(program.value), confirmed: true };
  if (!plate.disabled) body.int2 = Number(plate.value);
  if (!power.disabled && power.value !== '') body.int2 = Number(power.value);
  if (!int3.disabled && int3.value !== '') body.int3 = Number(int3.value);
  if (!forceCalibration.disabled && forceCalibration.checked) body.force_calibration = true;
  if (VISION_PROGRAMS.includes(body.program_id) && queue) submit('/api/tasks', { ...body, kind: 'vision' }, '正在加入视觉检测任务…');
  else if (queue) submit('/api/tasks', { ...body, kind: 'program' }, '正在加入任务队列…');
  else submit('/api/programs/start', { ...body, connection_id: robot.config.connection_id }, '等待服务完成联锁检查、按需导航和程序启动…');
});

byId('queue-toggle').addEventListener('click', () => { if (queue) submit(queue.paused ? '/api/tasks/resume' : '/api/tasks/pause', {}, '正在更新调度状态…'); });
byId('queue-recover').addEventListener('click', () => {
  if (byId('queue-recover').disabled) return;
  const order = queue.pending.map(({ id }) => id);
  if (window.confirm(`将取消 ${order.length} 条等待任务。请确认机械臂和 AGV 已停稳并核对盘位。恢复后需重新下发任务。`)) {
    submit('/api/tasks/recover', { confirmed: true, expected_order: order, connection_id: robot.config.connection_id, agv_connection_id: agv.config.connection_id }, '正在核对设备反馈并恢复控制…');
  }
});

for (const [name, device] of Object.entries(devices)) {
  const form = byId(`${name}-endpoint-form`);
  form.addEventListener('invalid', () => { form.querySelector('details').open = true; }, true);
  form.addEventListener('submit', (e) => { e.preventDefault(); if (!byId(`${name}-connect`).disabled && !device.config?.session_connected) manageEndpoint(name, device, 'connect'); });
  for (const a of ['reconnect', 'disconnect', 'save']) byId(`${name}-${a}`).addEventListener('click', () => manageEndpoint(name, device, a));
}
byId('preview-toggle').addEventListener('click', () => {
  if (preview.state && !byId('preview-toggle').disabled) submit('/api/preview/state', { enabled: !preview.state.enabled }, preview.state.enabled ? '正在关闭预览…' : '正在开启预览…');
});
for (const i of [program, plate, power, int3, forceCalibration]) i.addEventListener('change', () => { programConfirm.checked = false; render(); });
programConfirm.addEventListener('change', render);
byId('refresh-feedback').addEventListener('click', refresh);
document.addEventListener('visibilitychange', () => { clearTimeout(timer); if (document.hidden) closeEvents(); else { connectEvents(); refresh(); } });
refresh();
connectEvents();
