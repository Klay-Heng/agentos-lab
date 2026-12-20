const paths = {
  grid: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  list: "M9 6h12M9 12h12M9 18h12M3 6h1M3 12h1M3 18h1",
  shield: "M12 2 3 6v6q1 7 9 10 8-3 9-10V6z M8 12l3 3 5-6",
  clock: "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M12 6v6l4 2",
  db: "M3 6a9 4 0 1 1 18 0 9 4 0 1 1-18 0v12a9 4 0 0 0 18 0V6M3 12a9 4 0 0 0 18 0",
  file: "M5 2h9l5 5v15H5zM13 2v6h6M9 12h6M9 16h5",
  book: "M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14",
  link: "M14 3h7v7M21 3 10 14M9 5H3v16h16v-6",
  menu: "M2 4h20v16H2zM9 4v16",
  refresh:
    "M21 4v6h-6M3 20v-6h6M4 9a8.5 8.5 0 0 1 16-1l1 2M3 14l1 2a8.5 8.5 0 0 0 16-1",
  plus: "M12 4v16M4 12h16",
  play: "M6 3 21 12 6 21z",
  next: "m9 6 6 6-6 6",
  close: "m5 5 14 14M5 19 19 5",
  flow: "M3 3h6v6H3zM15 15h6v6h-6zM6 9v6q0 3 3 3h6M13 6h5v5",
  cpu: "M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3m-6 14v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
  pause: "M8 5v14M16 5v14",
  tick: "M4 12l5 5L20 6",
  resume: "M3 4v6h6M3 10a9 9 0 1 1 2 8M11 9l5 3-5 3z",
  activity: "M2 12h5l3-9 4 18 3-9h5",
  mail: "M2 5h20v14H2zM2 6l10 7L22 6",
  box: "m12 2 10 5v10l-10 5-10-5V7zM2 7l10 5 10-5M12 12v10M7 4.5l10 5",
  terminal: "M4 6l6 6-6 6m9 0h7",
  layers: "M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
  help: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M9 9a3 3 0 1 1 4 3q-1 0-1 2m0 3v.1",
};
export const icon = (name, size = 18) =>
  `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[name]}"/></svg>`;
export const esc = (v) =>
  String(v ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
export const json = (v) => `<pre>${esc(JSON.stringify(v, null, 2))}</pre>`;
export const short = (id) => esc(id?.slice(0, 8));
export const time = (t) => new Date(t).toTimeString().slice(0, 8);
export const date = (t) => new Date(t).toLocaleString("sv-SE").slice(5);
export const btn = (act, label, kind = "", attrs = "") =>
  `<button type="button" class="${kind}" data-act="${esc(act)}" ${attrs}>${label}</button>`;
export const types = {
  paper_briefing: ["论文简报", "mail", "purple"],
  demo_tool: ["工具调用", "box", "blue"],
  demo_memory: ["论文去重", "db", "teal"],
  demo_echo: ["文本回显", "terminal", "gray"],
  paper_research: ["论文研究", "file", "purple"],
};
export function taskName(t) {
  const [label, shape, color] = types[t.task_type];
  return `<span class="row"><i class="tile ${color}">${icon(shape, 17)}</i>${{ mock_notify: "通知审批", mock_blocked: "策略拦截", mock_echo: "工具回显" }[t.tool] || label}</span>`;
}
export const states = {
  CREATED: "已创建",
  READY: "就绪",
  WAITING_RESOURCE: "等待资源",
  RUNNING: "运行中",
  WAITING_APPROVAL: "等待审批",
  SUCCEEDED: "已完成",
  FAILED: "失败",
  PENDING: "待审批",
  APPROVED: "已批准",
  REJECTED: "已拒绝",
  PROCESSED: "已处理",
  PROCESSING: "处理中",
};
export function badge(s) {
  const color =
    {
      SUCCEEDED: "teal",
      PROCESSED: "teal",
      APPROVED: "teal",
      REJECTED: "red",
      FAILED: "red",
      WAITING_RESOURCE: "amber",
      PENDING: "amber",
      WAITING_APPROVAL: "amber",
    }[s] || "blue";
  return `<span class="badge ${color}">${states[s] || esc(s)}</span>`;
}
const labels = {
  task_created: "创建任务",
  task_started: "任务开始执行",
  workflow_interrupted: "工作流中断，等待审批",
  workflow_resumed: "从检查点恢复执行",
  task_succeeded: "任务执行完成",
  task_failed: "任务执行失败",
  trigger_accepted: "接收调度触发",
  item_claimed: "认领论文",
  item_processed: "论文处理完成",
  item_failed: "论文处理失败",
  duplicate_item_skipped: "跳过重复论文",
  item_busy: "论文已被占用",
  briefing_prepared: "简报准备完成",
  briefing_skipped: "无新增论文，跳过简报",
  tool_policy_allowed: "工具策略放行",
  tool_policy_confirmation_required: "工具调用需要确认",
  tool_policy_denied: "工具策略拒绝调用",
  approval_requested: "发起审批请求",
  approval_approved: "审批通过",
  approval_rejected: "审批拒绝",
  tool_operation_started: "开始执行工具",
  tool_operation_succeeded: "工具执行成功",
  tool_operation_failed: "工具执行失败",
  tool_operation_reused: "复用工具操作结果",
  research_manifest_saved: "保存检索清单",
  research_item_claimed: "认领研究论文",
  research_duplicate: "研究论文去重",
  research_model_started: "模型调用开始",
  research_model_finished: "模型调用结束",
  research_analysis_saved: "保存论文分析",
  research_batch_saved: "保存研究批次",
  research_prepared: "研究简报准备完成",
  research_failed: "研究失败",
};
export const eventLabel = (e) => labels[e.event_type] || esc(e.event_type);
export const empty = (s = "暂无记录") => `<div class="empty">${s}</div>`;
export const table = (cols, rows) =>
  rows.length
    ? `<div class="scroll"><table><thead><tr>${cols.map((c) => `<th>${c}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table></div>`
    : empty();
export const tr = (id, ...cells) =>
  `<tr ${id ? `data-act="task:${esc(id)}"` : ""}>${cells.map((c) => `<td>${c}</td>`).join("")}</tr>`;
export const taskLink = (id) => btn("task:" + id, short(id), "mono link");
export const panel = (title, body, action = "") =>
  `<section><div class="bar"><h2>${title}</h2>${action}</div>${body}</section>`;
export async function api(path, body, method = body ? "POST" : "GET") {
  const response = await fetch("/api/v1/" + path, {
    method,
    cache: "no-store",
    headers: body ? { "Content-Type": "application/json" } : {},
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(body ? 660000 : 12000),
  });
  const v = await response.json();
  if (!response.ok)
    throw Error(
      Array.isArray(v.detail)
        ? v.detail.map((x) => x.loc.join(".") + " " + x.msg).join(" · ")
        : v.detail || response.status,
    );
  return v;
}
