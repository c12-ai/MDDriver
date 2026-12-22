// MDDriver task page. The E350 is a Modbus TCP peer. Only the owner of an
// accepted action renews its lease. Neither polling nor reconnect replays it.
const $ = (id) => document.getElementById('e350-' + id);
const set = (id, value) => { $(id).textContent = value ?? '—'; };
const nm = (value) => (value / 1000).toFixed(3);
const hex = (v) => v == null ? null : '0x' + v.toString(16).toUpperCase().padStart(4, '0');
let info, state, owner, loaded, confirmation, timer, lastMetrics = 0;
let busy = false, generation = 0, fresh = false;
const motion = ['tighten', 'loosen', 'switch'];

async function api(path, body, timeout = 2000) {
  const response = await fetch('/e350/api/' + path, {
    method: body ? 'POST' : 'GET',
    headers: { 'X-E350-Action': '1', 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(timeout),
  });
  const result = await response.json();
  if (!response.ok) throw Error(result.error || result.message || '请核对电批设置和当前状态');
  return result;
}

function report(message = '') {
  $('error').hidden = !message;
  set('error', message);
}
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
  const { config, limits } = info;
  for (const key of ['host', 'port', 'unit']) $(key).value = config[key];
  $('manual').checked = Boolean(limits);
  $('min').value = limits ? nm(limits.minimum) : '';
  $('max').value = limits ? nm(limits.maximum) : '';
  $('max-rpm').value = limits?.rpm ?? '';
  $('grant').hidden = !info.can_authorize;
  showBounds();
  set('save-result', '');
}
$('reset').onclick = resetSettings;
$('manual').onchange = showBounds;

function controls() {
  const live = info?.live && fresh;
  const ready = live && state?.ready && !state.busy && !state.uncertain && !busy && info.idle;
  $('fields').disabled = !info?.can_configure || busy || Boolean(state?.busy || state?.uncertain);
  $('inspect').disabled = !live || !state || busy || state.busy;
  $('halt').disabled = !info?.live;
  $('switch').hidden = !info?.live || state?.mode !== 0;
  $('switch').disabled = !ready || state.mode !== 0;
  for (const id of ['tighten', 'loosen', 'target', 'speed']) $(id).disabled = !ready || state.mode !== 1;
}
function readings(sample) {
  const result = sample?.task;
  set('torque', result?.torque.toFixed(3));
  set('angle', result?.angle.toFixed(1));
  set('elapsed', result?.elapsed);
  set('result', result?.result);
  set('rpm', sample?.rpm);
  set('fault', hex(sample?.fault));
  if (sample?.errors?.length || !result) {
    badge('反馈未确认', 'error');
    set('feedback', sample?.errors?.join(' · ') || '等待驱动器反馈');
    return;
  }
  badge('在线', 'online');
  const running = sample.outputs == null ? '状态未知' : sample.outputs & 1 ? '运转中' : '已停止';
  set('feedback', '最近一次拧紧 · 任务 ' + result.number + '　' + running + '　' +
    (info.recording || '等待采集') + '　采样于 ' + new Date(sample.sampled * 1000).toLocaleTimeString());
}
function renderSettings(next) {
  const changed = next.revision !== info?.revision;
  info = next;
  if (changed) {
    state = owner = loaded = null;
    lastMetrics = 0;
    $('target').value = $('speed').value = '';
    resetSettings();
    if (!info.configured) $('editor').open = true;
    $('history').hidden = !info.configured;
    set('endpoint', info.configured
      ? info.config.host + ':' + info.config.port + ' · ' + info.config.unit + ' 号站'
      : '尚未配置 Modbus TCP 地址');
    for (const id of ['torque', 'angle', 'elapsed', 'result', 'rpm', 'fault']) set(id);
    set('feedback', '');
    set('state', '');
    set('reverse', '');
    badge(info.configured ? '等待采样' : '未配置');
  }
  if (!info.can_configure) {
    set('access', '当前电脑仅能查看反馈。请在已授权的操作电脑上设置和控制电批。');
  } else if (!info.live) {
    set('access', info.can_authorize ? '只读监控。可在连接设置中核对限值并启用真机控制。'
      : '只读监控。真机权限由服务端配置。');
  } else {
    const l = info.limits;
    set('access', nm(l.minimum) + '–' + nm(l.maximum) + ' N·m · 1–' + l.rpm + ' rpm。' +
      (info.idle ? '读取驱动器后 60 秒内操作。' : '请先在任务队列暂停调度，等待当前任务结束。'));
  }
}
function renderControl(s) {
  state = s;
  fresh = true;
  if (!s.busy || s.revision !== owner) owner = null;
  const l = s.limits;
  $('target').min = nm(l.minimum);
  $('target').max = nm(l.maximum);
  $('speed').max = l.rpm;
  if (s.ready && loaded !== s.revision) {
    $('target').value = nm(s.torque);
    $('speed').value = s.speed;
    loaded = s.revision;
  }
  const mode = s.mode === 1 ? '通信控制 · ' : s.mode === 0 ? 'I/O 控制 · ' : '';
  set('state', mode + s.status + ' · ' + s.note);
  set('reverse', s.reverse == null ? '' : '拧松配方 · ' + s.reverse + ' rpm · ' +
    s.reverse_angle + '° · ' + nm(s.reverse_limit) + ' N·m');
  if (s.busy) {
    badge('操作中');
    set('rpm', s.rpm);
    set('feedback', '调试期间暂停后台采样，上方保留最近一次拧紧结果。');
    lastMetrics = 0;
  }
  if (!s.ready && !s.busy && s.status === '已读取') {
    set('state', '读取已超过 60 秒，请重新读取驱动器。');
  }
  if (s.uncertain) {
    badge('停止未确认', 'error');
    report(s.note);
  }
  controls();
}

function schedule(delay) {
  clearTimeout(timer);
  timer = setTimeout(poll, delay);
}
async function poll() {
  if (busy || document.hidden) return;
  const id = ++generation;
  try {
    if (owner) {
      const s = await api('manual', { action: 'pulse', revision: owner }, 1500);
      if (id === generation) renderControl(s);
      return;
    }
    const next = await api('status');
    if (id !== generation) return;
    renderSettings(next);
    fresh = true;
    if (info.live) renderControl(info.control);
    if (info.configured && !state?.busy && !state?.uncertain && Date.now() - lastMetrics >= 1900) {
      lastMetrics = Date.now();
      const sample = await api('metrics', undefined, 6500);
      if (id === generation && sample.revision === info.revision) readings(sample);
    }
  } catch (e) {
    if (id !== generation) return;
    fresh = false;
    const lost = owner || state?.busy;
    owner = null;
    readings(null);
    set('feedback', e.message);
    if (lost) report('动作反馈中断，请立即现场核对并使用独立急停。');
  } finally {
    if (id === generation) {
      controls();
      schedule(state?.busy ? 300 : info?.live ? 850 : 2200);
    }
  }
}
async function send(path, body) {
  const id = ++generation;
  clearTimeout(timer);
  busy = true;
  if (body.action === 'stop') owner = null;
  controls();
  report();
  try {
    const result = await api(path, body, path === 'connection' ? 10000 : 3000);
    if (id !== generation) return;
    if (path === 'connection') {
      renderSettings(result);
      if (result.live) renderControl(result.control);
      set('save-result', '已验证并保存，重启后继续使用。');
      $('save-result').dataset.state = 'online';
    } else {
      if (motion.includes(body.action) && result.busy && !document.hidden) owner = result.revision;
      renderControl(result);
    }
  } catch (e) {
    if (id !== generation) return;
    fresh = false;
    owner = null;
    if (path === 'connection') {
      set('save-result', e.message);
      $('save-result').dataset.state = 'error';
    } else {
      report(e.message + '。请核对驱动器反馈，勿重复启动。');
    }
  } finally {
    if (id === generation) {
      busy = false;
      controls();
      schedule(0);
    }
  }
}
function confirmAction(path, body, summary) {
  confirmation = {path, body};
  const setup = path === 'connection';
  set('question', setup ? '确认电批设置' : '确认真机操作');
  set('summary', summary);
  set('warning', setup
    ? '请核对站号和工具限值，确认外部设备不会自动重发写指令。保存只会试读寄存器，不启动电批。'
    : '请确认危险区域无人，其他控制端已隔离，配方正确且独立急停可用。');
  set('execute', setup ? '确认保存' : '确认执行');
  $('confirmBox').showModal();
}
$('settings').onsubmit = (event) => {
  event.preventDefault();
  const body = {revision: info.revision, host: $('host').value.trim(), port: Number($('port').value), unit: Number($('unit').value)};
  const changed = ['host', 'port', 'unit'].some(key => body[key] !== info.config[key]);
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
$('parameters').onsubmit = event => event.preventDefault();
$('inspect').onclick = () => send('manual', {action: 'inspect', revision: state.revision});
$('halt').onclick = () => send('manual', {action: 'stop'});
for (const action of motion) {
  $(action).onclick = () => {
    if (action === 'tighten' && !$('parameters').reportValidity()) return;
    const body = {action, revision: state.revision};
    let detail = '切换驱动器控制来源为 RS485/232';
    if (action === 'tighten') {
      body.torque = Math.round(Number($('target').value) * 1000);
      body.speed = Number($('speed').value);
      detail = '写入变化的参数并拧紧 · ' + nm(body.torque) + ' N·m · ' + body.speed + ' rpm';
    } else if (action === 'loosen') detail = $('reverse').textContent;
    confirmAction('manual', body, state.limits.device + ' · ' + state.limits.unit + ' 号站 · ' + detail);
  };
}
$('cancel').onclick = () => $('confirmBox').close();
$('execute').onclick = () => {
  $('confirmBox').close();
  const {path, body} = confirmation;
  if (body.revision !== (body.action ? state?.revision : info.revision) || (body.action && $(body.action).disabled)) {
    report('状态已变化，请重新读取后再操作。');
    return;
  }
  send(path, body);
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
document.getElementById('refresh-feedback').addEventListener('click', () => schedule(0));
poll();
