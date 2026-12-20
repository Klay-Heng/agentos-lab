import { api, btn, types, esc, json, badge, eventLabel, date } from "./ui.js";
import { lifecycle } from "./overview.js";
export async function timeline(id) {
  const events = [];
  let seq = 0;
  while (true) {
    const page = await api(`tasks/${id}/events?limit=100&after_seq=${seq}`);
    if (!page.items.length) return events;
    events.push(...page.items);
    seq = page.next_after_seq;
  }
}
export const presets = {
  notify: [
    "通知审批",
    "阻塞与恢复",
    "demo_tool",
    { tool_name: "mock_notify", text: "AgentOS 任务完成通知" },
  ],
  brief: [
    "论文简报",
    "审批与去重",
    "paper_briefing",
    { dataset: "security_demo", recipient: "owner@example.org" },
  ],
  memory: [
    "论文去重",
    "跨任务共享记忆",
    "demo_memory",
    { items: [{ title: "Operating Systems", doi: "10.1234/os" }] },
  ],
  deny: [
    "策略拦截",
    "工具访问控制",
    "demo_tool",
    { tool_name: "mock_blocked", text: "策略拦截测试" },
  ],
  allow: [
    "工具回显",
    "策略放行",
    "demo_tool",
    { tool_name: "mock_echo", text: "Hello, AgentOS" },
  ],
  echo: ["文本回显", "基础执行", "demo_echo", { text: "Hello, AgentOS" }],
  research: [
    "论文研究",
    "模型与证据",
    "paper_research",
    {
      subscription_id: "os-lab",
      recipient: "owner@example.org",
      keywords: ["security"],
      categories: ["cs.CR"],
    },
  ],
};
export function editor(key, scheduled, d) {
  const options = Object.entries(presets).filter(
    ([k]) => k !== "research" || d.research !== "disabled",
  );
  const [, desc, kind, input] = presets[key];
  const online =
    key === "research" && ["online", "source"].includes(d.research);
  return `<form id="editor"><label>工作流<select name="preset">${options.map(([k, [name, concept]]) => `<option value="${k}" ${k === key ? "selected" : ""}>${name} · ${concept}</option>`).join("")}</select></label>
<p>${kind} / ${desc}${key === "research" ? " · " + esc(d.research) : ""}</p>
<label>优先级（0–100，数值越大越优先）<input type="number" name="priority" min="0" max="100" required value="0"></label>
<label>输入参数（JSON）<textarea spellcheck="false" rows="7" name="input" required>${esc(JSON.stringify(input, null, 2))}</textarea></label>
${scheduled ? "" : '<label><input type="checkbox" name="async"> 提交后立即查看运行队列</label>'}
${scheduled ? '<label>间隔（秒）<input type="number" name="interval" min="1" max="31536000" value="300" required></label><p>创建即启用，从当前时间开始。' + (d.scheduler ? "调度器将自动触发。" : "全局调度已关闭，可手动触发。") + "</p>" : ""}
${online ? '<label><input type="checkbox" required> 允许联网检索' + (d.research === "online" ? "及可能付费的模型调用" : "") + (scheduled ? "，此计划可反复执行" : "") + "</label>" : "<p>离线工作流，邮件和通知均为 Mock。</p>"}
<div class="actions">${btn("close", "取消", "secondary")}<button class="primary">${scheduled ? "创建计划" : "创建并运行"}</button></div></form>`;
}
export function buildRequest(form, scheduled) {
  const f = new FormData(form);
  let input;
  try {
    input = JSON.parse(f.get("input"));
  } catch {
    throw Error("输入参数需要符合 JSON 格式");
  }
  const task = {
    task_type: presets[f.get("preset")][2],
    input,
    priority: Number(f.get("priority")),
  };
  return scheduled
    ? {
        task_request: task,
        start_at: new Date().toISOString(),
        interval_seconds: Number(f.get("interval")),
        enabled: true,
      }
    : task;
}
async function approvalBlock(t, a) {
  let preview;
  const notification =
    a.tool_name === "mock_notify" && t.input.tool_name === a.tool_name;
  try {
    if (notification) {
      // Match tool_request_digest's sorted JSON for the single text argument.
      const payload = {
        arguments: { text: t.input.text },
        tool_name: a.tool_name,
      };
      const bytes = new TextEncoder().encode(JSON.stringify(payload));
      const digest = await crypto.subtle.digest("SHA-256", bytes);
      preview = {
        arguments: payload.arguments,
        request_digest: Array.from(new Uint8Array(digest), (n) =>
          n.toString(16).padStart(2, "0"),
        ).join(""),
      };
    } else {
      preview = await api("approvals/" + a.approval_id + "/preview");
    }
  } catch {
    preview = null;
  }
  const bound = preview && preview.request_digest === a.request_digest;
  const waiting = t.status === "WAITING_APPROVAL";
  const pending = a.status === "PENDING";
  const action = (act) => act + ":" + t.task_id + ":" + a.approval_id;
  return `<article><h3>${esc(a.tool_name)} ${badge(a.status)}</h3>
${bound ? `<details ${waiting && pending ? "open" : ""}><summary>${notification ? "原任务输入" : "冻结参数"} · 请求摘要匹配</summary>${json(preview.arguments)}<code>${esc(a.request_digest)}</code></details>` : "<p>无法核对请求参数，请检查审批记录。</p>"}
${waiting && pending ? `<p>任务已阻塞。保存决定后仍需手动恢复，审批人记为 workbench。</p><div class="row">${btn(action("reject"), "拒绝", "secondary")}${btn(action("approve"), "批准", "primary", bound ? "" : "disabled")}</div>` : waiting ? `<p>决定已保存，任务仍在等待。恢复后${a.status === "APPROVED" ? "继续原线程并执行 Mock 工具。" : "沿拒绝分支结束，跳过工具调用。"}</p>${btn(action("resume"), "恢复原任务", "primary")}` : ""}
<details><summary>审批记录</summary>${json(a)}</details></article>`;
}
export async function detail(id) {
  const [t, approvals, events, dispatch] = await Promise.all([
    api("tasks/" + id),
    api("approvals?task_id=" + id),
    timeline(id),
    api("workbench/tasks/" + id),
  ]);
  const approvalsHtml = await Promise.all(
    approvals.map((a) => approvalBlock(t, a)),
  );
  const research =
    t.task_type === "paper_research"
      ? await api("tasks/" + id + "/research").catch((e) => ({
          error: e.message,
        }))
      : null;
  const result = t.result;
  const outcome =
    {
      NO_NEW_ITEMS: "没有新增论文，跳过发送",
      REJECTED: "已拒绝，未发送",
      MOCK_SENT: "Mock 发送完成",
    }[result?.status] ||
    (result?.executed === false
      ? "工具未执行"
      : result?.executed
        ? "Mock 工具已执行"
        : "");
  return `<h3>${types[t.task_type][0]} ${badge(t.status)}</h3>
${lifecycle(t, events, true)}
<div class="ids">任务 ID <code>${esc(id)}</code><br>线程 ID <code>${esc(t.thread_id)}</code></div>
${outcome ? `<h3>${outcome}</h3>` : ""}
${t.error ? json(t.error) : ""}${approvalsHtml.join("")}
 ${dispatch.job ? `<details><summary>调度轨迹 · 优先级 ${dispatch.job.priority} ${esc(dispatch.job.issue)}</summary>${dispatch.events.map((e) => `<p>#${e.seq}　${badge(e.status)}　${esc(e.worker || e.reason)} <time>${date(e.event_time)}</time></p>`).join("")}</details>` : ""}
<details><summary>任务输入</summary>${json(t.input)}</details>
${result ? `<details open><summary>执行结果</summary>${json(result)}</details>` : ""}
${research ? `<details><summary>研究证据</summary>${json(research)}</details>` : ""}
<h3>审计时间线 · ${events.length}</h3>
${events.map((e) => `<details><summary>#${e.seq}　${eventLabel(e)} <time>${date(e.event_time)}</time></summary>${json(e)}</details>`).join("")}`;
}
export const guide = `<p>把 Agent 工作流看作可暂停、可恢复的任务。以下机制运行在应用层，演示操作系统中的管理思想。</p>
<article><h3>01　阻塞与唤醒</h3><p>创建通知任务，核对原任务输入后批准。观察状态仍为 WAITING_APPROVAL，再恢复原任务，对照任务 ID 和线程 ID。</p>${btn("new:notify", "体验审批与恢复", "primary")}</article>
<article><h3>02　保存执行上下文</h3><p>在等待审批时重启服务，复用同一对 SQLite 文件。从审批中心找到原任务，恢复后在时间线核对中断、恢复与工具调用。LangGraph 提供检查点，AgentOS 校验审批与线程绑定。</p></article>
<article><h3>03　访问控制</h3><p>对比放行、确认与拒绝策略。拦截后工作流可正常完成，检查 executed 为 false。</p>${btn("new:deny", "体验策略拦截", "secondary")}</article>
<article><h3>04　调度与互斥</h3><p>创建一个计划，连续触发同一首槽，核对是否复用任务 ID。再用相同 DOI 创建两次论文去重任务，观察共享记录的唯一认领与跳过事件。</p>${btn("plan", "创建调度计划", "secondary")}</article>
<p>AgentOS 管理状态、工具授权、幂等与审计。定时器由 APScheduler 提供。线程 ID 指 LangGraph 执行上下文，业务记忆用于去重。演示不涉及内核调度或物理内存管理。</p>`;
