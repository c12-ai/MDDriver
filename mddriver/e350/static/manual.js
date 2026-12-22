"use strict";
// This page runs only a synthetic profile. It has no Modbus or service-control API.
const $ = (id) => document.getElementById(id);
const set = (id, value) => {
  $(id).textContent = value;
};
const ctx = $("plot").getContext("2d");
let current, running = false, frame;
const key = "e350-simulation-v1";
const saved = JSON.parse(localStorage.getItem(key) || "{}");
const parameters = saved.parameters || {};
$("unit").value = saved.unit || 1;
function store() {
  localStorage.setItem(
    key,
    JSON.stringify({ unit: $("unit").value, parameters }),
  );
}
function message(text = "", ok = false) {
  $("error").hidden = !text;
  $("error").classList.toggle("success", ok);
  set("error", text);
}
function eventRow(title, details) {
  const row = document.createElement("p");
  for (const [tag, value] of [
    ["time", new Date().toTimeString().slice(0, 8)],
    ["b", title],
    ["span", details],
  ]) {
    const el = document.createElement(tag);
    el.textContent = value;
    row.append(el);
  }
  const list = $("events");
  if (!list.querySelector("time")) list.replaceChildren();
  list.prepend(row);
  if (list.children.length > 30) list.lastChild.remove();
}
function motion(busy, status, cls) {
  running = busy;
  for (const id of ["unit", "speed", "target", "tighten", "loosen"])
    $(id).disabled = busy;
  $("halt").disabled = !busy;
  $("state").className = "badge " + cls;
  set("state", status);
}
function smooth(u) {
  u = Math.max(0, Math.min(1, u));
  return u * u * (3 - 2 * u);
}
function profile(direction, unit, target, speed) {
  const forward = direction === "tighten";
  const duration = forward ? Math.round(2000 + 220000 / (speed + 100)) : 2150;
  const points = [];
  let angle = 0,
    previous = 0;
  for (let i = 0; i <= 200; i++) {
    const p = i / 200;
    const rpm = forward
      ? speed * smooth(p / 0.09) * (1 - smooth((p - 0.49) / 0.44))
      : -180 * smooth(p / 0.23) * (1 - smooth((p - 0.72) / 0.28));
    const ripple = 0.006 * Math.sin(128 * p) + 0.004 * Math.cos(51 * p);
    const load = forward
      ? 0.1 * smooth(p / 0.1) +
        0.07 * p +
        0.83 * smooth((p - 0.54) / 0.39) +
        0.028 * Math.exp(-Math.pow((p - 0.917) * 32, 2))
      : 0.66 * smooth(p / 0.105) -
        0.6 * smooth((p - 0.115) / 0.18) -
        0.06 * smooth((p - 0.79) / 0.21);
    const torque = target * Math.max(0, load + ripple * Math.sin(p * Math.PI));
    angle += (((rpm + previous) / 2) * 6 * duration) / 200000;
    previous = rpm;
    points.push({
      rpm: Math.round(rpm),
      angle,
      torque,
      elapsed: Math.round(duration * p),
    });
  }
  return { direction, unit, target, speed, points, duration, index: 0 };
}
function draw() {
  if (!current) return;
  const { points, target, duration, index } = current;
  const w = ctx.canvas.clientWidth,
    h = ctx.canvas.clientHeight,
    dpr = window.devicePixelRatio || 1;
  if (!w || !h) return;
  if (
    ctx.canvas.width !== Math.round(w * dpr) ||
    ctx.canvas.height !== Math.round(h * dpr)
  ) {
    ctx.canvas.width = Math.round(w * dpr);
    ctx.canvas.height = Math.round(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const left = 48,
    right = w - 20,
    bottom = h - 24,
    top = 14;
  const x = (i) => left + ((right - left) * i) / 200;
  const y = (t) => bottom - ((bottom - top) * t) / (1.25 * target);
  ctx.font = "11px system-ui";
  ctx.textBaseline = "middle";
  for (let i = 0; i <= 5; i++) {
    const yy = y((target * i) / 4);
    ctx.textAlign = "right";
    ctx.fillStyle = "#60738c";
    ctx.fillText(((target * i) / 4).toFixed(3), left - 7, yy);
    ctx.strokeStyle = "#e6edf5";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(left, yy);
    ctx.lineTo(right, yy);
    ctx.stroke();
  }
  ctx.textAlign = "center";
  for (let i = 0; i <= 4; i++)
    ctx.fillText(
      ((duration * i) / 4000).toFixed(2) + " s",
      x(50 * i),
      bottom + 14,
    );
  ctx.beginPath();
  ctx.moveTo(left, y(target));
  ctx.lineTo(right, y(target));
  ctx.setLineDash([5, 5]);
  ctx.strokeStyle = "#c67e1e";
  ctx.lineWidth = 1.5;
  ctx.stroke();
  ctx.setLineDash([]);
  const line = new Path2D();
  line.moveTo(left, bottom);
  for (let i = 0; i <= index; i++) line.lineTo(x(i), y(points[i].torque));
  const gradient = ctx.createLinearGradient(0, top, 0, bottom);
  gradient.addColorStop(0, "#367efa4d");
  gradient.addColorStop(1, "#367efa05");
  ctx.strokeStyle = "#2167db";
  ctx.lineWidth = 2.5;
  ctx.lineJoin = "round";
  ctx.stroke(line);
  line.lineTo(x(index), bottom);
  line.closePath();
  ctx.fillStyle = gradient;
  ctx.fill(line);
  ctx.beginPath();
  ctx.arc(x(index), y(points[index].torque), 4, 0, Math.PI * 2);
  ctx.fillStyle = "#2167db";
  ctx.fill();
}
function display() {
  const sample = current.points[current.index];
  set("torque", sample.torque.toFixed(3));
  set("angle", sample.angle.toFixed(1));
  set("rpm", running ? sample.rpm : 0);
  set("elapsed", sample.elapsed);
  set("goal", "目标扭矩 " + current.target.toFixed(3) + " N·m");
  draw();
}
function example() {
  if (running || !$("parameters").checkValidity()) return;
  current = profile(
    "tighten",
    +$("unit").value,
    +$("target").value,
    +$("speed").value,
  );
  current.index = 200;
  set("caption", "示例曲线");
  motion(false, "就绪", "active");
  display();
}
function selectUnit() {
  const entry = parameters[$("unit").value] || { target: 0.6, speed: 300 };
  $("target").value = entry.target.toFixed(3);
  $("speed").value = entry.speed;
  example();
}
function remember() {
  if (running || !$("parameters").checkValidity()) return;
  parameters[$("unit").value] = {
    target: +$("target").value,
    speed: +$("speed").value,
  };
  store();
  example();
}
$("unit").onchange = () => {
  if ($("unit").validity.valid) {
    selectUnit();
    store();
  }
};
$("target").onchange = $("speed").onchange = remember;
$("parameters").onsubmit = (e) => e.preventDefault();
function finish(interrupted) {
  if (!running) return;
  cancelAnimationFrame(frame);
  const { unit, direction, index, points } = current;
  const forward = direction === "tighten",
    sample = points[index];
  const title = interrupted ? "已停止" : forward ? "拧紧完成" : "拧松完成";
  motion(false, title, interrupted ? "inactive" : "active");
  set("caption", interrupted ? "动作已中断" : "本次曲线");
  display();
  eventRow(
    title,
    unit +
      " 号站 · " +
      sample.torque.toFixed(3) +
      " N·m · " +
      sample.angle.toFixed(1) +
      "° · " +
      sample.elapsed +
      " ms",
  );
}
function tick(now) {
  if (!running) return;
  current.index = Math.min(
    200,
    Math.max(0, Math.floor(((now - current.started) * 200) / current.duration)),
  );
  if (current.index === 200) return finish(false);
  display();
  frame = requestAnimationFrame(tick);
}
function start(direction) {
  if (running || !$("parameters").reportValidity()) return;
  remember();
  message();
  const forward = direction === "tighten";
  current = profile(
    direction,
    +$("unit").value,
    +$("target").value,
    +$("speed").value,
  );
  current.started = performance.now();
  motion(true, forward ? "拧紧中" : "拧松中", "");
  set("caption", forward ? "正转 · 模拟" : "反转 · 模拟");
  eventRow(
    forward ? "开始拧紧" : "开始拧松",
    current.unit +
      " 号站 · " +
      (forward
        ? current.target.toFixed(3) + " N·m · " + current.speed + " rpm"
        : "反转 180 rpm"),
  );
  tick(current.started);
}
$("tighten").onclick = () => start("tighten");
$("loosen").onclick = () => start("loosen");
$("halt").onclick = () => finish(true);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && running) finish(true);
});
window.addEventListener("pagehide", () => finish(true));
new ResizeObserver(draw).observe($("plot"));
selectUnit();
