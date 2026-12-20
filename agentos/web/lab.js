import { api, icon, esc, panel, table, tr } from "./ui.js";

const kinds = {
  T: ["定时触发", 100, 10, "#6657e9"],
  R: ["审批恢复", 50, 90, "#079e84"],
  U: ["用户新建", 20, 50, "#e89420"],
};
const policy = (p) => (p === "priority" ? "优先级" : "FCFS");
const sec = (t) => (t / 1000).toFixed(2) + " s";
const avg = (values) => values.reduce((a, b) => a + b, 0) / values.length;
const legend = Object.entries(kinds)
  .map(
    ([key, [name, n, p]]) =>
      `<span class="lg ${key}">${name} ${n} <small>P${p}</small></span>`,
  )
  .join("");
export function labPage() {
  return `<div id="lab">
<section class="labOptions">
<div class="labRow">
<label>Worker 数量 <select id="slots">${Array.from({ length: 12 }, (_, i) => `<option ${i === 3 ? "selected" : ""}>${i + 1}</option>`).join("")}</select></label>
<div class="switch"><button data-policy="fcfs" aria-pressed="true">FCFS</button><button data-policy="priority" aria-pressed="false">优先级</button></div>
<label title="限制定时与新建任务共用的回显资源，名额为 Worker 数量的一半，至少 1 个"><input id="limit" type="checkbox">限制回显并发</label>
<button class="secondary" id="single">运行一次</button><button class="primary" id="both">${icon("play", 15)}对比两种策略</button></div>
<div class="labRow legend">${legend}<span>统一放行 · 每任务模拟 I/O 180 ms</span></div></section>
<div id="labError" role="alert"></div>
<div id="live"></div>
<div id="history"></div></div>`;
}
function summary(r) {
  const response = r.items.map((j) => j.spans[0][1]);
  const busy = r.items.reduce((n, j) => n + j.spans[0][2] - j.spans[0][1], 0);
  return [
    sec(r.elapsed),
    sec(avg(response)),
    ...["T", "R", "U"].map((k) =>
      sec(
        avg(r.items.filter((j) => j.label[0] === k).map((j) => j.spans[0][1])),
      ),
    ),
    ((100 * busy) / r.elapsed / r.workers).toFixed(1) + "%",
  ];
}
function paired(runs) {
  const pair = runs.filter((r) => r.batch === runs[0].batch);
  if (pair.length !== 2) return "";
  const first = pair.find((r) => r.policy === "fcfs"),
    second = pair.find((r) => r.policy === "priority");
  const end = Math.ceil(Math.max(first.elapsed, second.elapsed) / 1000) * 1000;
  const response = (r) =>
    avg(r.items.filter((j) => j.label[0] === "R").map((j) => j.spans[0][1]));
  const delta = (v) =>
    Math.abs(v) < 5
      ? "基本持平"
      : (v < 0 ? "缩短 " : "增加 ") + sec(Math.abs(v));
  return `<div class="paired"><p>相较 FCFS，优先级调度的审批恢复平均响应时间${delta(response(second) - response(first))}，整批耗时${delta(second.elapsed - first.elapsed)}。</p>
  ${[first, second]
    .map(
      (
        r,
      ) => `<div class="pairedRow"><b>${policy(r.policy)}<small>${sec(r.elapsed)}</small></b><svg width="100%" height="${r.workers * 9}">
  ${r.items
    .map((j) => {
      const [w, s, e] = j.spans[0];
      return `<rect x="${(100 * s) / end}%" y="${(w - 1) * 9}" width="${(100 * (e - s)) / end}%" height="8" fill="${kinds[j.label[0]][3]}"><title>${j.label} · W${w} · ${sec(s)} – ${sec(e)}</title></rect>`;
    })
    .join("")}</svg></div>`,
    )
    .join("")}
  <div class="axis">${[0, 1, 2, 3, 4].map((i) => `<small>${(end * i) / 4000}s</small>`).join("")}</div></div>`;
}
function history(runs) {
  if (!runs.length) return "";
  return panel(
    "实验对比",
    paired(runs) +
      table(
        [
          "策略",
          "Worker",
          "回显上限",
          "总耗时",
          "平均响应",
          "定时响应",
          "恢复响应",
          "新建响应",
          "占用率",
          "",
        ],
        runs.map((r, i) =>
          tr(
            null,
            policy(r.policy),
            r.workers,
            r.limit ? Math.max(1, Math.floor(r.workers / 2)) : "不限",
            ...summary(r),
            `<button class="link" data-replay="${r.id}">回看 #${runs.length - i}</button>`,
          ),
        ),
      ) +
      "<p>响应时间从整批放行算到任务首次获得资源。占用率按 Worker 执行时长之和计算，包含模拟 I/O。保留本次服务最近 8 轮。</p>",
    "最近一轮在前",
  );
}
function queue(title, items, hint) {
  return panel(
    title + " · " + items.length,
    `<div class="chips">${items.length ? items.map((j) => `<span class="${j.label[0]}" title="${kinds[j.label[0]][0]} · P${j.priority}">${j.label}</span>`).join("") : "<small>队列为空</small>"}</div>`,
    hint,
  );
}
function draw(r, cursor) {
  const jobs = r.items,
    t = cursor ?? r.elapsed,
    done = r.phase === "done";
  const end = Math.max(1000, Math.ceil(r.elapsed / 1000) * 1000);
  let finished = 0;
  const ready = [],
    blocked = (r.approvals || []).map((label) => ({ label, priority: 90 }));
  const lanes = Array.from({ length: r.workers }, () => ({
    bars: [],
    current: null,
  }));
  for (const job of jobs) {
    const span = job.spans[0];
    if (!span || span[1] > t) {
      if (job.blocks.some(([s, e]) => s <= t && (e === null || e > t)))
        blocked.push(job);
      else ready.push(job);
      continue;
    }
    const [w, s, e] = span;
    const active = e === null || e > t;
    const lane = lanes[w - 1];
    if (active) lane.current = job.label;
    else finished++;
    const width = (100 * ((active ? t : e) - s)) / end;
    lane.bars.push(
      `<svg x="${(100 * s) / end}%" width="${Math.max(0.08, width)}%" height="100%"><title>${job.label} · ${kinds[job.label[0]][0]} · P${job.priority} · ${sec(s)} – ${active ? "运行中" : sec(e)}</title><rect y="2" width="100%" height="22" rx="3" stroke="white" fill="${kinds[job.label[0]][3]}"/></svg>`,
    );
  }
  if (r.policy === "priority") ready.sort((a, b) => b.priority - a.priority);
  const count = lanes.filter((l) => l.current).length;
  const status = {
    idle: "等待开始",
    prepare: `准备审批任务 · ${r.prepared} / 50`,
    admit: `批量入队 · ${r.admitted || 0} / 170`,
    running: "正在运行",
    error: "实验异常，请查看服务日志",
    done: cursor === null ? "已完成" : "回看中",
  }[r.phase];
  const lines = lanes
    .map(
      (l, i) =>
        `<div class="lane"><code>W${String(i + 1).padStart(2, "0")}</code><b class="${l.current?.[0] || ""}">${l.current || "空闲"}</b><svg width="100%" height="26">${l.bars.join("")}<line x1="${(100 * t) / end}%" x2="${(100 * t) / end}%" y2="26" stroke="#273454" /></svg></div>`,
    )
    .join("");
  return `<section class="labChart"><div class="bar"><h2>${icon("activity")}执行甘特图 <span>${policy(r.policy)} ${r.total === 2 ? r.index + "/2" : ""}</span></h2><b>${status}</b></div>
<div class="labMetrics"><span>执行槽 <b>${count} / ${r.workers}</b></span><span>已完成 <b>${finished} / 170</b></span><span>已用时间 <b>${sec(t)}</b></span><span>回显上限 <b>${r.limit ? Math.max(1, Math.floor(r.workers / 2)) : "不限"}</b></span></div>
<div class="tracks">${lines}<div class="axis">${[0, 1, 2, 3, 4].map((i) => `<small>${(end * i) / 4000}s</small>`).join("")}</div></div>
${done ? `<div class="scrub">时间回看 <input aria-label="回看时间" type="range" min="0" max="${r.elapsed}" step="any" value="${t}"><button class="link" id="latest">返回末尾</button></div>` : ""}
</section><div class="queues">${queue("就绪队列", ready, "从左到右分配")}${queue("阻塞队列", blocked, r.phase === "prepare" || r.phase === "admit" ? "等待审批恢复" : "等待回显名额")}</div>`;
}

export function connectLab() {
  const root = document.querySelector("#lab"),
    el = (s) => root.querySelector(s);
  let selected = "fcfs",
    report = { history: [] },
    watch = null,
    cursor = null,
    timer,
    request = 0;
  const config = () => ({
    workers: Number(el("#slots").value),
    policy: selected,
    limit_echo: el("#limit").checked,
  });
  const current = () =>
    report.history.find((r) => r.id === watch) ||
    report.current || {
      ...config(),
      limit: config().limit_echo,
      items: [],
      phase: "idle",
      elapsed: 0,
    };
  function render() {
    const scroll = [...root.querySelectorAll(".chips")].map((x) => x.scrollTop);
    el("#live").innerHTML = draw(current(), cursor);
    root
      .querySelectorAll(".chips")
      .forEach((x, i) => (x.scrollTop = scroll[i] || 0));
  }
  function lock(value) {
    root
      .querySelectorAll(
        ".labOptions button,.labOptions select,.labOptions input",
      )
      .forEach((b) => (b.disabled = value));
  }
  async function poll(start) {
    clearTimeout(timer);
    const seq = ++request;
    try {
      if (start) {
        lock(true);
        watch = null;
        cursor = null;
        await api("experiment", start);
      }
      const result = await api("experiment");
      if (seq !== request || !root.isConnected) return;
      const sync = !report.current || result.busy;
      report = result;
      if (sync && report.current) {
        el("#slots").value = report.current.workers;
        el("#limit").checked = report.current.limit;
        selected = report.current.policy;
        root
          .querySelectorAll("[data-policy]")
          .forEach((x) =>
            x.setAttribute(
              "aria-pressed",
              String(x.dataset.policy === selected),
            ),
          );
      }
      el("#labError").textContent = "";
      if (report.busy) {
        watch = null;
        cursor = null;
      }
      lock(report.busy);
      render();
      el("#history").innerHTML = history(report.history);
      root
        .querySelectorAll("[data-replay]")
        .forEach((x) => (x.disabled = report.busy));
    } catch (e) {
      el("#labError").textContent = esc(e.message);
      lock(false);
    }
    if (root.isConnected && seq === request)
      timer = setTimeout(() => {
        if (root.isConnected && (report.busy || el("#labError").textContent))
          poll();
      }, 350);
  }
  root.onclick = (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.policy) {
      selected = b.dataset.policy;
      root
        .querySelectorAll("[data-policy]")
        .forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
      if (!report.current) render();
    } else if (["single", "both"].includes(b.id))
      poll({ ...config(), compare: b.id === "both" });
    else if (b.dataset.replay && !report.busy) {
      watch = b.dataset.replay;
      cursor = null;
      render();
      el("#live").scrollIntoView({ block: "start" });
    } else if (b.id === "latest") {
      cursor = null;
      render();
    }
  };
  root.onchange = (e) => {
    if (!report.current && e.target.type !== "range") render();
  };
  root.oninput = (e) => {
    if (e.target.type !== "range") return;
    cursor = Number(e.target.value);
    const temp = document.createElement("div");
    temp.innerHTML = draw(current(), cursor);
    for (const selector of [
      ".labChart .bar",
      ".labMetrics",
      ".tracks",
      ".queues",
    ]) {
      el(selector).replaceWith(temp.querySelector(selector));
    }
  };
  render();
  poll();
}
