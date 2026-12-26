"use strict";
/** @import {HistoryControl} from "../../../types/controls" */
/** @template {string} Id @param {Id} id */
function $(id) {
  const node = document.getElementById(id);
  if (!node) throw new Error(`页面缺少控件 ${id}`);
  return /** @type {HistoryControl<Id>} */ (node);
}
/**
 * @typedef {{stamp:number, unit:number, number:number, torque:number, angle:number, elapsed:number, device:string, code:number, result:string}} HistoryRow
 * @typedef {{rows:HistoryRow[], total:number, ok:number, average:number|null, size:number, page:number, stations:number[], states:Record<number, string>, can_configure:boolean, can_delete:boolean, until:number, missed:number}} HistoryPage
 * @typedef {{start:number, end:number, unit:number, until:number, expected:number, confirm:string}} HistorySelection
 */
/** @param {string} id @param {string} value */
const set = (id, value) => {
  $(id).textContent = value;
};
/** @param {number} n */
const pad = (n) => String(n).padStart(2, "0");
/** @param {Date} date */
function stamp(date, seconds = true) {
  const day = [
    date.getFullYear(),
    pad(date.getMonth() + 1),
    pad(date.getDate()),
  ].join("-");
  return (
    day +
    (seconds ? " " : "T") +
    pad(date.getHours()) +
    ":" +
    pad(date.getMinutes()) +
    (seconds
      ? ":" +
        pad(date.getSeconds()) +
        "." +
        String(date.getMilliseconds()).padStart(3, "0")
      : "")
  );
}
/** @type {HistorySelection} */
let selection;
let filters = new URLSearchParams(),
  current = 1,
  sequence = 0;
/** @type {number[]} */
let units = [];
for (let i = 1; i <= 127; i++)
  $("station").add(new Option(i + " 号站", String(i)));
function error(message = "") {
  $("error").hidden = !message;
  set("error", message);
}
/** @param {HistoryPage} data */
function show(data) {
  const { rows, total, ok, average, size, page, stations, states } = data;
  units = stations;
  $("setup").hidden = !data.can_configure;
  $("remove").hidden = !data.can_delete;
  $("remove").disabled = !total;
  selection = {start: Number(filters.get("start") || 0), end: Number(filters.get("end") || 253402300799999),
    unit: Number(filters.get("unit")), until: data.until, expected: total, confirm: "DELETE"};
  const problems = stations.filter(
    (u) => states[u] !== "采集中",
  );
  $("tracking").className = problems.length ? "problem" : "";
  set(
    "tracking",
    stations.map((u) => u + " 号站 · " + (states[u] || "等待采集")).join("　"),
  );
  set("sync", "更新于 " + new Date().toTimeString().slice(0, 8));
  set("total", total.toLocaleString());
  set("ok", ok.toLocaleString());
  set("other", (total - ok).toLocaleString());
  set("rate", total ? ((100 * ok) / total).toFixed(1) + "%" : "—");
  set("average", total && average != null ? average.toFixed(3) : "—");
  $("gap").hidden = !data.missed;
  set(
    "gap",
    "累计计数发生跳变，另有 " + data.missed + " 次缺少明细，未计入上方统计。",
  );
  $("records").replaceChildren();
  for (const item of rows) {
    const tr = document.createElement("tr");
    const headings = [
      "",
      "从站号",
      "任务号",
      "扭矩 (N·m)",
      "角度 (°)",
      "耗时 (ms)",
    ];
    [
      stamp(new Date(item.stamp)),
      item.unit,
      item.number,
      item.torque.toFixed(3),
      item.angle.toFixed(1),
      item.elapsed,
    ].forEach((value, i) => {
      const cell = tr.insertCell();
      cell.textContent = String(value);
      if (i) cell.dataset.label = headings[i];
      else {
        const device = document.createElement("small");
        device.textContent = item.device;
        cell.append(device);
      }
    });
    const result = document.createElement("span");
    result.className =
      "badge " +
      (item.code === 0 ? "active" : item.code === 3 ? "inactive" : "failed");
    result.textContent = item.result;
    tr.insertCell().append(result);
    $("records").append(tr);
  }
  $("empty").hidden = !!total;
  current = page;
  set(
    "position",
    total
      ? (page - 1) * size +
          1 +
          "–" +
          ((page - 1) * size + rows.length) +
          " / " +
          total +
          " 条"
      : "0 条记录",
  );
  set("page", page + " / " + Math.max(1, Math.ceil(total / size)));
  $("prev").disabled = page === 1;
  $("next").disabled = page * size >= total;
  $("export").disabled = !total;
}
async function load(page = 1, fresh = false) {
  $("remove").disabled = true;
  const ticket = ++sequence;
  const params = new URLSearchParams(filters);
  if (fresh) params.delete("until");
  params.set("page", String(page));
  $("export").disabled = true;
  $("prev").disabled = $("next").disabled = true;
  error();
  try {
    const res = await fetch("/e350/api/history?" + params, {
      signal: AbortSignal.timeout(10000),
    });
    const data = await res.json();
    if (ticket !== sequence) return;
    if (!res.ok) throw Error(data.error);
    filters = params;
    filters.set("until", String(data.until));
    show(data);
  } catch (e) {
    if (ticket === sequence) error((e instanceof Error && e.message) || "历史记录加载失败");
  }
}
function query() {
  const params = new URLSearchParams({
    unit: $("station").value,
    tz: String(-new Date().getTimezoneOffset()),
  });
  const start = $("startAt").value,
    end = $("endAt").value;
  if (start && end && start > end) {
    error("结束时间不能早于开始时间");
    return;
  }
  if (start) params.set("start", String(new Date(start).getTime()));
  if (end) params.set("end", String(new Date(end).getTime() + 60000));
  filters = params;
  load();
}
$("filter").onsubmit = (e) => {
  e.preventDefault();
  query();
};
const presets = document.querySelectorAll("button[data-days]");
/** @param {Element|null} button */
function highlight(button) {
  for (const b of presets) b.setAttribute("aria-pressed", String(b === button));
}
for (const id of ["startAt", "endAt"]) $(id).oninput = () => highlight(null);
for (const b of presets)
  b.addEventListener("click", () => {
    const start = new Date(),
      end = new Date();
    start.setHours(0, 0, 0, 0);
    start.setDate(start.getDate() - Number(b.getAttribute("data-days")) + 1);
    end.setHours(23, 59, 0, 0);
    $("startAt").value = stamp(start, false);
    $("endAt").value = stamp(end, false);
    highlight(b);
    query();
  });
$("clearFilters").onclick = () => {
  $("filter").reset();
  highlight(null);
  query();
};
$("prev").onclick = () => load(current - 1);
$("next").onclick = () => load(current + 1);
$("reload").onclick = () => load(1, true);
$("export").onclick = () => {
  const link = document.createElement("a");
  link.href = "/e350/api/history.csv?" + filters;
  link.download = "E350-history.csv";
  link.click();
};
$("setup").onclick = () => {
  $("stations").value = units.join(", ");
  $("setupError").hidden = true;
  $("setupDialog").showModal();
};
$("cancel").onclick = () => $("setupDialog").close();
$("save").onclick = async () => {
  const values = $("stations")
    .value.trim()
    .split(/[,，\s]+/)
    .map(Number);
  $("save").disabled = true;
  try {
    if (!values.every((n) => Number.isInteger(n) && n >= 1 && n <= 127))
      throw Error("请输入 1 到 127 之间的站号");
    const res = await fetch("/e350/api/recording", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-E350-Action": "1" },
      body: JSON.stringify(values),
    });
    if (!res.ok) throw Error((await res.json()).error);
    $("setupDialog").close();
    load(1, true);
  } catch (e) {
    set("setupError", e instanceof Error ? e.message : "保存失败");
    $("setupError").hidden = false;
  } finally {
    $("save").disabled = false;
  }
};
query();

$("remove").onclick = () => {
  const { unit, start, end, expected } = selection;
  const from = start ? new Date(start).toLocaleString() : "最早记录";
  const to = end === 253402300799999 ? "查询时刻" : new Date(end - 1).toLocaleString();
  set("deleteScope", (unit ? unit + " 号站" : "全部从站") + " · " + from + " 至 " + to + "，共 " + expected + " 条，包含所有分页。");
  set("deleteError", "");
  $("deleteDialog").showModal();
};
$("keep").onclick = () => $("deleteDialog").close();
$("deleteDialog").onclose = () => $("deleteForm").reset();
$("deleteForm").onsubmit = async (event) => {
  event.preventDefault();
  if (Number($("deleteCount").value) !== selection.expected) {
    set("deleteError", "条数不符，请核对删除范围。");
    return;
  }
  $("destroy").disabled = true;
  try {
    const response = await fetch("/e350/api/history/delete", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-E350-Action": "1",
        Authorization: "Bearer " + $("adminKey").value},
      body: JSON.stringify(selection),
    });
    const data = await response.json();
    if (!response.ok) throw Error(data.error || "未能删除，请刷新并核对记录。");
    $("deleteDialog").close();
    await load(1, true);
  } catch (e) {
    set("deleteError", e instanceof Error ? e.message : "删除结果待核对");
  } finally {
    $("adminKey").value = "";
    $("destroy").disabled = false;
  }
};
