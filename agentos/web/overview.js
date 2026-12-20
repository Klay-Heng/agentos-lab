import {
  icon,
  btn,
  taskName,
  states,
  short,
  taskLink,
  time,
  date,
  badge,
  eventLabel,
  empty,
  table,
  tr,
  panel,
  esc,
} from "./ui.js";
const more = (page) =>
  btn("nav:" + page, "查看全部" + icon("next", 14), "link");
const drawings = [
  '<path d="M40 9 71 25 40 41 9 25Z M9 35l31 16 31-16 M9 45l31 16 31-16" />',
  '<path d="M19 15h42v42H19z M29 25h22v22H29z M28 7v8m12-8v8m12-8v8M28 57v8m12-8v8m12-8v8 M11 24h8m-8 12h8m-8 12h8m42-24h8m-8 12h8m-8 12h8"/>',
  '<path d="M20 11h40m-40 50h40M24 11v7c0 10 11 11 11 18S24 44 24 54v7h32v-7c0-10-11-11-11-18s11-8 11-18v-7z M31 21h18l-9 9zM30 55l10-9 10 9z"/>',
  '<path d="M40 8 64 17v16q0 19-24 31Q16 52 16 33V17z M29 35l8 8 15-16"/>',
];
function metric(i, label, n, color, status) {
  return btn(
    "filter:" + status,
    `<span>${label}<strong>${n}</strong></span>
<svg class="art" viewBox="0 0 92 76" aria-hidden="true">
<path fill="currentColor" opacity=".055" d="M4 54 48 32 90 54 48 76Z"/>
<g stroke="currentColor" stroke-width="1.4" fill="none" opacity=".42"><path d="M6 13h8m-4-4v8m64 33h8m-4-4v8M70 8h5m-2.5-2.5v5"/><circle cx="10" cy="56" r="2"/></g>
<g stroke="currentColor" stroke-width="2.7" stroke-linecap="round" stroke-linejoin="round" fill="currentColor" fill-opacity=".09">
<g transform="translate(5 4)" opacity=".24">${drawings[i]}</g>${drawings[i]}</g></svg>`,
    "metric " + color,
  );
}
export function taskTable(tasks, home = false) {
  return table(
    [
      "任务名称",
      "任务 ID",
      "状态",
      ...(home ? [] : ["线程 ID", "触发来源"]),
      "创建时间",
      "",
    ],
    tasks.map((t) =>
      tr(
        t.task_id,
        taskName(t),
        taskLink(t.task_id),
        badge(t.status),
        ...(home
          ? []
          : [
              short(t.thread_id),
              { timer: "定时调度", manual: "手动触发" }[t.source] || "直接创建",
            ]),
        `<time title="${date(t.created_at)}">${home ? time(t.created_at) : date(t.created_at)}</time>`,
        icon("next", 15),
      ),
    ),
  );
}
export function feed(events, full = false) {
  return events.length
    ? `<div class="feed">${events
        .map((e) => {
          const key = e.event_type;
          const color = /failed|denied|rejected/.test(key)
            ? "red"
            : /interrupt|requested|confirmation/.test(key)
              ? "amber"
              : /succeeded|approved|processed/.test(key)
                ? "teal"
                : "purple";
          return btn(
            "task:" + e.task_id,
            `<i class="${color}"></i><span>${eventLabel(e)}<small>${full ? "#" + e.seq + " · " + esc(key) + " · " : ""}${short(e.task_id)}</small></span><time>${full ? date(e.event_time) : time(e.event_time)}</time>`,
          );
        })
        .join("")}</div>`
    : empty("运行任务后可查看审计事件");
}
export function lifecycle(t, events, compact = false) {
  const wait =
    events.some((e) => e.event_type === "workflow_interrupted") ||
    t?.status === "WAITING_APPROVAL";
  const failed = t?.status === "FAILED";
  const rest = wait || !t;
  const queued = ["READY", "WAITING_RESOURCE"].includes(t?.status);
  const nodes = [
    ["plus", "创建", "CREATED"],
    ...(queued && !wait ? [["list", "就绪", "READY"]] : []),
    ["cpu", "执行", "RUNNING"],
    ...(rest
      ? [
          ["pause", "等待审批", "WAITING_APPROVAL"],
          ...(queued ? [["list", "就绪", "READY"]] : []),
          ["resume", "恢复执行", "RUNNING"],
        ]
      : []),
    ...(t?.status === "WAITING_RESOURCE"
      ? [["clock", "等待资源", "WAITING_RESOURCE"]]
      : []),
    failed ? ["close", "失败", "FAILED"] : ["tick", "完成", "SUCCEEDED"],
  ];
  const active = t
    ? ({
        CREATED: 0,
        READY: wait ? 3 : 1,
        WAITING_RESOURCE: nodes.length - 2,
        RUNNING: events.some((e) => e.event_type === "workflow_resumed")
          ? 3
          : 1,
        WAITING_APPROVAL: 2,
      }[t.status] ?? nodes.length - 1)
    : -1;
  const body = `<div class="diagram">${nodes.map(([sym, label, key], i) => `<div class="step ${i < active ? "passed" : i === active ? "current " + (failed ? "red" : wait && i === 2 ? "amber" : key === "SUCCEEDED" ? "teal" : "purple") : ""}"><i>${icon(sym, 23)}</i><b>${label}</b><small>${key}</small></div>`).join("")}</div>`;
  if (compact) return body;
  return panel(
    icon("flow", 20) +
      "任务生命周期" +
      (t
        ? `<span class="sub">${taskName(t)} <code>${short(t.task_id)}</code></span>`
        : '<span class="sub">审批流程示意</span>'),
    body,
    t
      ? btn(
          "task:" + t.task_id,
          (t.status === "WAITING_APPROVAL" ? "处理审批" : "任务详情") +
            icon("next", 15),
          "link",
        )
      : btn("new:notify", "体验审批流程" + icon("next", 15), "link"),
  );
}
export function overview(d, t, events) {
  const c = d.counts;
  return `<div class="metrics">${metric(0, "任务总数", d.total, "purple", "")}${metric(1, "运行中", c.RUNNING || 0, "blue", "RUNNING")}${metric(2, "等待审批", c.WAITING_APPROVAL || 0, "amber", "WAITING_APPROVAL")}${metric(3, "已完成", c.SUCCEEDED || 0, "teal", "SUCCEEDED")}</div>
${lifecycle(t, events)}
<div class="split">${panel(icon("list", 20) + "最近任务", d.tasks.length ? taskTable(d.tasks.slice(0, 6), true) : empty("还没有任务，点击「新建任务」开始"), more("tasks"))}
${panel(icon("activity", 20) + "事件流", feed(d.events.slice(0, 6)), more("audit"))}</div>`;
}
export function taskPage(d, status, search, offset) {
  const filters = `<form id="find" class="row"><input name="q" value="${esc(search)}" placeholder="任务 ID、线程 ID 或工作流类型" maxlength="100"><select aria-label="任务状态" name="status"><option value="">全部状态</option>${Object.keys(
    states,
  )
    .slice(0, 7)
    .map(
      (k) =>
        `<option value="${k}" ${status === k ? "selected" : ""}>${states[k]}</option>`,
    )
    .join("")}</select><button class="secondary">查询</button></form>`;
  return panel(
    "全部任务 · " + d.total,
    taskTable(d.tasks) +
      `<div class="actions">${btn("prev", "上一页", "secondary", offset ? "" : "disabled")}${offset / 10 + 1}${btn("next", "下一页", "secondary", offset + 10 < d.total ? "" : "disabled")}</div>`,
    filters,
  );
}
