import {
  api,
  icon,
  btn,
  esc,
  date,
  panel,
  tr,
  table,
  taskLink,
  taskName,
  badge,
  short,
} from "./ui.js";
import { overview, taskPage, feed } from "./overview.js";
import { editor, buildRequest, guide, detail, timeline } from "./task.js";
import { labPage, connectLab } from "./lab.js";
const $ = (s) => document.querySelector(s),
  dialog = $("dialog");
const pages = {
  home: ["运行概览", "grid"],
  tasks: ["任务管理", "list"],
  runtime: ["运行调度", "cpu"],
  lab: ["调度实验", "activity"],
  approvals: ["审批中心", "shield"],
  schedules: ["调度计划", "clock"],
  memory: ["业务记忆", "db"],
  audit: ["审计日志", "file"],
};
let page = location.hash === "#lab" ? "lab" : "home",
  offset = 0,
  status = "",
  search = "",
  data,
  revision = 0,
  scheduled = false,
  busy = false,
  timer,
  focusId = "";
function toast(message) {
  clearTimeout(timer);
  const el = $("#toast");
  (dialog.open ? dialog : document.body).append(el);
  el.textContent = message;
  el.hidden = false;
  timer = setTimeout(() => (el.hidden = true), 4000);
}
function drawShell(d) {
  $("aside").innerHTML =
    `<div class="brand"><svg width="34" height="36" viewBox="0 0 34 36" aria-hidden="true"><path fill="#5345eb" d="M1 22 17 13 33 22 33 26 17 35 1 26Z"/><path fill="#948dff" stroke="white" stroke-width="1.5" d="M0 17 17 7 34 17 17 27Z"/><path fill="#5a4bf1" stroke="white" stroke-width="1.5" d="M0 10 17 0 34 10 17 20Z"/></svg>AgentOS</div>
<nav>${Object.entries(pages)
      .map(
        ([id, [label, sym]], i) =>
          (i === 0 ? "<h4>工作台</h4>" : i === 5 ? "<h4>数据与观测</h4>" : "") +
          btn(
            "nav:" + id,
            icon(sym, 19) +
              label +
              (id === "approvals" && d.pending ? `<em>${d.pending}</em>` : ""),
            page === id ? "selected" : "",
          ),
      )
      .join("")}</nav>
<footer>${btn("guide", icon("help") + "演示指南")}<a href="/docs" target="_blank" rel="noopener">${icon("book")}API 文档 ${icon("link", 15)}</a>
<div class="version">${icon("cpu")} AgentOS <code>v${esc(d.version)}</code></div></footer>`;
  $("header").innerHTML =
    `${btn("menu", icon("menu"), "plain", 'aria-label="切换导航"')}<span class="crumb">工作台</span>${icon("next", 14)}<b>${pages[page][0]}</b><div class="right"><span class="online">运行时在线</span><span class="env">${d.environment === "classroom" ? "离线演示" : esc(d.environment)}</span>${btn("refresh", icon("refresh"), "plain", 'title="刷新" aria-label="刷新"')}</div>`;
}
async function content(d) {
  switch (page) {
    case "home": {
      const t = d.tasks.find((x) => x.task_id === focusId) || d.tasks[0];
      return overview(d, t, t ? await timeline(t.task_id) : []);
    }
    case "runtime":
      return runtimePage(d);
    case "lab":
      return labPage();
    case "tasks":
      return taskPage(d, status, search, offset);
    case "audit":
      return panel("最近 100 条事件", feed(d.events, true));
    case "approvals": {
      const items = await api("approvals");
      return panel(
        "审批记录 · " + items.length,
        table(
          ["工具名称", "任务 ID", "审批状态", "决策人", "创建时间", "操作"],
          items
            .sort(
              (a, b) =>
                Number(b.status === "PENDING") -
                  Number(a.status === "PENDING") ||
                b.created_at.localeCompare(a.created_at),
            )
            .map((a) =>
              tr(
                a.task_id,
                esc(a.tool_name),
                taskLink(a.task_id),
                badge(a.status),
                esc(a.decision_by || "—"),
                date(a.created_at),
                btn(
                  "task:" + a.task_id,
                  a.status === "PENDING" ? "处理审批" : "查看任务",
                  "link",
                ),
              ),
            ),
        ),
      );
    }
    case "schedules": {
      const [plans, records] = await Promise.all([
        api("schedules?limit=100"),
        api("triggers?limit=100"),
      ]);
      return (
        panel(
          "调度计划 · " + (d.scheduler ? "自动调度已开启" : "仅手动触发"),
          table(
            ["工作流", "首槽时间", "间隔", "状态", "操作"],
            plans.map((s) =>
              tr(
                null,
                taskName(s.task_request),
                date(s.start_at),
                s.interval_seconds + " 秒",
                s.enabled ? "已启用" : "已停用",
                btn(
                  "toggle:" + s.schedule_id + ":" + Number(!s.enabled),
                  s.enabled ? "停用" : "启用",
                  "link",
                ) +
                  btn(
                    "fire:" + s.schedule_id,
                    "触发首槽",
                    "link",
                    s.enabled ? "" : "disabled",
                  ),
              ),
            ),
          ),
          "最近 100 条",
        ) +
        panel(
          "触发历史",
          table(
            ["计划 ID", "任务 ID", "来源", "时间槽", "接收时间"],
            records.map((r) =>
              tr(
                r.task_id,
                short(r.schedule_id),
                taskLink(r.task_id),
                r.source === "timer" ? "定时" : "手动",
                date(r.scheduled_for),
                date(r.received_at),
              ),
            ),
          ),
          "最近 100 条",
        )
      );
    }
    case "memory":
      return (
        await Promise.all(
          ["papers", "paper_briefing:v1"].map(async (scope) => {
            const items = await api("processed-items?limit=100&scope=" + scope);
            return panel(
              scope === "papers" ? "论文处理记录" : "简报摘要记录",
              table(
                ["业务标识", "认领任务", "状态", "更新时间"],
                items.map((i) =>
                  tr(
                    i.task_id,
                    `<span class="identity" title="${esc(i.item_key)}">${esc(i.normalized_identity)}</span>`,
                    taskLink(i.task_id),
                    badge(i.status),
                    date(i.updated_at),
                  ),
                ),
              ),
              scope + " · 最近 100 条",
            );
          }),
        )
      ).join("");
  }
}
async function refresh() {
  const current = ++revision;
  const params = new URLSearchParams(
    page === "tasks" ? { offset, search, ...(status ? { status } : {}) } : {},
  );
  try {
    const d = await api("workbench?" + params);
    if (current !== revision) return;
    const html = await content(d);
    if (current !== revision) return;
    data = d;
    drawShell(d);
    const actions =
      page === "lab"
        ? '<span class="env">独立实验环境 · 170 个任务</span>'
        : page === "schedules"
          ? btn("plan", icon("plus") + "新建计划", "primary")
          : btn("new:notify", icon("plus") + "新建任务", "primary");
    const markup = `<div class="heading"><h1>${pages[page][0]}</h1><div class="row">${page === "home" ? btn("guide", icon("play", 16) + "演示指南", "secondary") : ""}${actions}</div></div>${html}`;
    if (markup !== lastMarkup) {
      $("main").innerHTML = markup;
      if (page === "lab") connectLab();
      lastMarkup = markup;
    }
  } catch (e) {
    if (current !== revision) return;
    $("header").innerHTML =
      "无法刷新运行时 " + btn("refresh", "重试", "secondary");
    if (!data) $("main").textContent = e.message;
    else toast("刷新失败，当前为上次快照");
  }
}
let lastMarkup = "";
function show(title, body) {
  document.body.append($("#toast"));
  dialog.innerHTML = `<div class="bar"><h2>${title}</h2>${btn("close", icon("close"), "plain", 'aria-label="关闭"')}</div><div class="body">${body}</div>`;
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
}
async function inspect(id) {
  focusId = id;
  show("任务详情", await detail(id));
}
function navigate(id) {
  page = id;
  if (id === "lab" || location.hash === "#lab")
    history.replaceState(
      null,
      "",
      id === "lab" ? "#lab" : location.pathname + location.search,
    );
  dialog.close();
  document.body.classList.remove("mobile");
  window.scrollTo(0, 0);
  return refresh();
}
function edit(key) {
  show(scheduled ? "新建计划" : "新建任务", editor(key, scheduled, data));
}
async function act([a, id, extra]) {
  switch (a) {
    case "menu":
      return document.body.classList.toggle(
        innerWidth <= 800 ? "mobile" : "collapsed",
      );
    case "refresh":
      await refresh();
      return;
    case "guide":
      return show("演示指南", guide);
    case "close":
      return dialog.close();
    case "new":
    case "plan":
      scheduled = a === "plan";
      return edit(id || "echo");
    case "nav":
    case "filter":
      offset = 0;
      search = "";
      status = a === "filter" ? id : "";
      focusId = "";
      return navigate(a === "filter" ? "tasks" : id);
    case "prev":
    case "next":
      offset += a === "next" ? 10 : -10;
      return refresh();
    case "task":
      return inspect(id);
    case "approve":
    case "reject":
    case "resume":
      if (a === "resume")
        await api("tasks/" + id + "/resume", { approval_id: extra });
      else
        await api("approvals/" + extra + "/decision", {
          decision: a === "approve" ? "APPROVED" : "REJECTED",
          decision_by: "workbench",
        });
      await inspect(id);
      return refresh();
    case "toggle":
    case "fire": {
      const path = "schedules/" + id;
      const s = await api(path);
      if (
        s.task_request.task_type === "paper_research" &&
        ["source", "online"].includes(data.research) &&
        (a === "fire" || extra === "1") &&
        !confirm("本操作允许联网检索并可能产生模型费用，继续吗？")
      )
        return;
      if (a === "toggle") await api(path, { enabled: extra === "1" }, "PATCH");
      else {
        const r = await api(path + "/fire", { scheduled_for: s.start_at });
        toast(
          (r.duplicate ? "同槽去重，复用任务 " : "已触发任务 ") +
            short(r.task.task_id),
        );
      }
      return refresh();
    }
  }
}
async function run(fn) {
  if (busy) return;
  busy = true;
  document.body.classList.add("busy");
  try {
    await fn();
  } catch (e) {
    toast(e.message);
    await refresh();
  } finally {
    busy = false;
    document.body.classList.remove("busy");
  }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-act]");
  if (b) run(() => act(b.dataset.act.split(":")));
});
document.addEventListener("change", (e) => {
  if (e.target.name === "preset") edit(e.target.value);
  if (e.target.name === "status") e.target.form.requestSubmit();
});
document.addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  run(async () => {
    if (f.id === "find") {
      offset = 0;
      search = f.elements.q.value.trim();
      status = f.elements.status.value;
      return refresh();
    }
    const payload = buildRequest(f, scheduled);
    const asyncSubmit = f.elements.async?.checked;
    const r = await api(
      scheduled ? "schedules" : asyncSubmit ? "tasks?wait=false" : "tasks",
      payload,
    );
    if (asyncSubmit) return navigate("runtime");
    dialog.close();
    if (!scheduled) await inspect(r.task_id);
    return navigateAfterCreate();
  });
});
function navigateAfterCreate() {
  if (scheduled) return navigate("schedules");
  offset = 0;
  search = "";
  status = "";
  return refresh();
}
refresh();
setInterval(() => {
  if (
    !document.hidden &&
    !busy &&
    !dialog.open &&
    ["home", "runtime"].includes(page) &&
    data
  )
    refresh();
}, 2000);
function runtimePage(d) {
  const r = d.runtime,
    c = d.counts;
  const labels = {
    submit: "新任务入队",
    resume: "恢复入队",
    dispatch: "分配执行槽",
    release: "释放执行槽",
    resource_available: "资源释放，重新就绪",
    restart: "重启唤醒",
    OUTCOME_UNKNOWN: "结果未知，已隔离",
  };
  const limits =
    Object.entries(r.limits)
      .map(([k, n]) => esc(k) + " × " + n)
      .join("，") || "仅全局限制";
  return (
    panel(
      "运行时调度器 · " +
        (r.policy === "fcfs" ? "先来先服务 FCFS" : "非抢占式优先级"),
      '<div class="runtimeStats">' +
        [
          ["执行槽", r.active + " / " + r.max_workers],
          ["就绪", c.READY || 0],
          ["等待资源", c.WAITING_RESOURCE || 0],
          ["等待审批", c.WAITING_APPROVAL || 0],
        ]
          .map(([k, v]) => "<div>" + k + "<strong>" + v + "</strong></div>")
          .join("") +
        "</div>",
      "工作流并发上限 · " + limits,
    ) +
    panel(
      "任务队列",
      table(
        [
          "序号",
          "任务",
          "任务 ID",
          "优先级",
          "状态",
          "Worker / 异常",
          "入队时间",
        ],
        r.queue.map((t) =>
          tr(
            t.task_id,
            t.ticket,
            taskName(t),
            taskLink(t.task_id),
            t.priority,
            badge(t.status),
            esc(t.issue || t.worker || "—"),
            date(t.queued_at),
          ),
        ),
      ),
      "按调度顺序展示前 100 条",
    ) +
    panel(
      "调度轨迹",
      table(
        ["序号", "时间", "任务 ID", "状态", "原因", "Worker"],
        r.events.map((e) =>
          tr(
            e.task_id,
            e.seq,
            date(e.event_time),
            taskLink(e.task_id),
            badge(e.status),
            labels[e.reason] || esc(e.reason),
            esc(e.worker || "—"),
          ),
        ),
      ),
      "最近 100 条",
    )
  );
}
