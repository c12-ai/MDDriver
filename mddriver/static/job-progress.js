(() => {
  const panel = document.getElementById('job-status');
  if (!panel) return;
  const groups = [
    [15, '电机', [7, 8, 9]],
    [17, '背板', [10, 11]],
    [16, '导轨', [12, 13, 14]],
  ];
  const tag = (name, text, style = '') => {
    const node = document.createElement(name);
    node.textContent = text;
    node.className = style;
    return node;
  };

  function describe(job, part, values) {
    if (!job?.io || !job.io.every((n, i) => n === values[i])) return part + '信号待确认。';
    if (job.phase === 'unknown' || job.phase === 'waiting' ||
        (job.phase === 'stale' && job.action_index !== 3)) return part + ' · ' + job.note;
    if (job.phase === 'completed') return part + '已完成，全部螺钉合格。';
    if (job.phase === 'paused') return part + '已暂停' + (job.point ? '，第 ' + job.point + ' 颗。' : '。');
    if (job.phase === 'attention') return part + ' · ' + job.note + '。';
    if (job.point == null) return job.action + '。';
    const screw = '第 ' + job.point + ' 颗';
    const prefix = job.part_state === 3 ? part + '已装好，' : part + '，';
    const action = [
      '正在取' + screw + '螺钉', '已取到' + screw + '螺钉',
      '正在打' + screw, screw + '拧紧动作结束',
    ][job.action_index];
    return prefix + action + '。';
  }

  function render(data) {
    const {sample, job_progress: job, read_only: readOnly} = data;
    if (!data.enabled) {
      panel.replaceChildren(tag('p', '任务进度采集未开启。'));
      return;
    }
    const warning = !sample || sample.fault || sample.paused || !sample.safety_ok;
    const state = !data.connected ? (readOnly ? '机械臂未连接，正在重连' : '机械臂未连接，请在手动任务台连接')
      : !sample ? '等待稳定的 IO 反馈'
      : sample.fault ? '机械臂故障' : sample.paused ? '机械臂已暂停'
      : sample.running ? '正在运行程序 ' + sample.plan_id : '机械臂未运行';
    const heading = tag('div', '', 'io-heading' + (warning ? ' io-warning' : ''));
    const details = [state];
    if (sample && !sample.safety_ok) details.push('安全信号未就绪');
    if (sample && !sample.remote) details.push('非远程模式');
    heading.append(tag('strong', details.join(' · ')));
    if (sample) {
      const stamp = new Date(sample.sampled_at * 1000);
      heading.append(tag('time', '采集时间 ' + stamp.toLocaleTimeString('zh-CN', {hour12: false})));
    }
    const rows = [heading];
    for (const [id, part, indices] of groups) {
      const active = job?.program_id === id;
      const values = sample ? indices.map(n => sample.outputs['IntOut' + n]) : job?.io;
      const raw = values ? '[' + values.join(', ') + ']' : '—';
      const text = active ? describe(job, part, values)
        : part + (sample?.fault ? ' · 状态待确认' : sample ? '未运行。' : ' · 等待采集');
      const row = tag('div', '', 'io-row ' + (active ? 'io-active' : 'io-inactive'));
      row.append(tag('span', 'IntOut' + indices.join(', ')), tag('b', raw), tag('span', text));
      rows.push(row);
    }
    if (job) {
      const calibration = {initializing: '初始化', calibrating: '标定中', completed: '已标定',
        skipped: '本轮未标定', unknown: '未确认'}[job.calibration];
      const driver = job.driver;
      const result = driver?.latest;
      const torque = n => n == null ? '—' : n.toFixed(3) + ' N·m';
      const row = tag('div', '', 'io-row');
      row.append(tag('span', '力控 · ' + calibration),
        tag('b', '电批 · ' + (driver?.status || '无数据')),
        tag('span', result ? '最近一次 · 第 ' + result.point + ' 颗 · ' + (result.ok ? 'OK' : 'NG') +
          ' · ' + result.result + ' · 实测 ' + torque(result.torque) + ' / 目标 ' + torque(result.target)
          : '目标 ' + torque(job.target_torque) + ' · ' + (driver?.note || '暂无本轮拧紧结果')));
      rows.push(row);
    }
    panel.replaceChildren(...rows);
  }

  async function refresh() {
    try {
      const response = await fetch('/api/job-progress?monitor=true', {cache: 'no-store', signal: AbortSignal.timeout(3000)});
      if (!response.ok) throw new Error();
      const data = await response.json();
      render(data);
      if (!data.enabled) return;
    } catch {
      panel.hidden = false;
      panel.replaceChildren(tag('p', '进度采集中断，正在重新连接…'));
    }
    setTimeout(refresh, 1000);
  }
  refresh();
})();
