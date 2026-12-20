# AgentOS

AgentOS 是围绕现有 Agent 工作流框架补充任务管理、恢复和工具治理等能力的轻量级运行时项目：
让「触发 → 执行业务工作流 → 人工审批 → 原线程恢复 → 审计解释」这条链路可以被真实运行、
重复演示、失败定位和证据核验。正式项目定位与阶段安排见 [项目计划书](docs/00-project-plan.md)。

## 项目价值与当前能力

平台解决的是**有副作用的 Agent 工作流如何安全地停下来、等人决定、再从原地继续**，
并且每一步都留下可以事后核对的事实：任务执行到一半需要人工确认时，服务端暂停并冻结
当时的参数；批准或拒绝只保存决定，必须对原任务显式恢复才会执行；重复触发、重复论文、
重复恢复通过各自的去重或幂等认领避免重复执行；失败和不确定窗口如实保留，
不伪报成功，也不承诺真实外部服务的 Exactly-once。

| 能力 | HTTP / 工具入口 | 说明 |
| --- | --- | --- |
| 任务创建与查询 | `POST /api/v1/tasks`、`GET /api/v1/tasks/{task_id}` | 原有四类工作流及可选的 `paper_research`；研究任务默认关闭 |
| 审批与恢复 | `GET /api/v1/approvals`、`POST .../decision`、`POST /api/v1/tasks/{task_id}/resume` | 提交决定与恢复执行是分开的两步；恢复只接受 `{"approval_id": ...}` |
| 审批预览 | `GET /api/v1/approvals/{approval_id}/preview` | 只读查看原审批绑定的冻结参数，不授予执行权限 |
| 审计时间线 | `GET /api/v1/tasks/{task_id}/events` | 按 `seq` 升序分页；读到空页才算读完 |
| 计划与触发 | `POST/GET/PATCH /api/v1/schedules`、`POST .../fire`、`GET /api/v1/triggers` | 固定间隔计划、手动触发历史槽、触发记录查询 |
| 业务 Memory | `GET /api/v1/processed-items` | 跨任务/计划/重启共享去重集合，支持 `scope` 筛选 |
| 离线演示 | `scripts/demo_phase5.py` | 五个场景及 all，经真实 HTTP、图、双库和调度器验证 |
| 只读诊断 | `scripts/inspect_task.py` | 只调用既有 GET，关联任务、审批、触发、处理记录与审计 |

**技术边界（讲述时必须区分）：**

- **AgentOS 自研：** 任务状态机与持久化、审批绑定与恢复校验、工具治理策略与幂等认领、
  触发去重与业务去重、审计事件与同库原子提交、只读证据核验、演示与诊断工具。
- **复用的第三方组件：** LangGraph 提供图执行、中断和 Checkpoint；
  `langgraph-checkpoint-sqlite` 提供 Checkpoint 存储；APScheduler 提供定时调度；
  FastAPI/Uvicorn 提供 HTTP 服务；Pydantic 提供模型校验；SQLite 提供业务库。
  AgentOS 没有自研工作流引擎、调度引擎或数据库。
- **Mock 与固定数据：** 论文数据源是固定的离线样例，摘要使用内容模板和显式截断，
  不调用语义模型或网络；邮件发送是 `MockMailExecutor`，回执只表示 Mock 完成，
  不代表真实送达；演示脚本的批量模式使用**模拟审批客户端**，`decision_by` 是调用方声明，
  不是经过认证的身份。这些旧流程继续使用 Mock；阶段六新增可选的真实论文与模型接入，
  见[阶段六使用说明](docs/07-phase6-usage.md)。本项目仍不包含 PDF 解析、真实邮件
  和账号权限体系。真实 DeepSeek 付费联调与分析质量评估待本机配置密钥后执行。

阶段六的方案与独立实施约定见[拓展方案](docs/06-real-paper-llm-extension.md)。
新增模型适配器支持 DeepSeek 官方 Chat Completions 和可配置的 OpenAI 兼容接口；
不同供应商需验证各自协议行为，不承诺所有 API 格式通用。

无密钥、无网络的阶段六演示（依赖已安装）：

```powershell
uv run --locked --offline python scripts/demo_phase6.py --mode fake
```

该演示启动独立服务，执行审批等待、同槽去重、真实进程重启与原任务恢复，结束后关闭服务，
结果和双库保存在 `.runs/phase6/`。另支持明确标注采集时间的真实论文快照回放。

## 课程演示工作台

在仓库根目录执行以下命令，打开 <http://127.0.0.1:8000/>。前端由 FastAPI 同源托管，无需安装 Node.js。

```powershell
uv sync --locked --dev
uv run --locked --offline python scripts/workbench.py
```

可用 `--port 18761` 更换端口。首次在 `.runs/workbench/` 建立独立双库并运行 8 个样例，
重启沿用原数据。教学服务强制使用 fake 研究模式、Mock 通知和邮件，关闭自动调度。
常规 API 服务也在根路径提供工作台，直接连接其配置的数据库，打开页面不会创建样例。
本项目没有身份认证，建议仅在本机使用。线上研究模式可能产生费用。

| 演示动作 | 可核对的 OS 机制 |
| --- | --- |
| 概览 → 处理审批 → 批准，暂时不恢复 | 工作流在副作用前阻塞。待审批数减少，等待中的任务数不变 |
| Ctrl+C 后用相同命令重启，审批中心 → 查看任务 → 恢复原任务 | 持久化上下文与唤醒。任务 ID 和 LangGraph 线程 ID 保持不变，从审计时间线核对恢复和工具执行 |
| 新建任务 → 策略拦截 | 访问控制。工作流正常结束，工具结果为 `executed=false` |
| 调度计划 → 新建计划 → 对同一计划触发首槽两次 | 固定时间槽的唯一约束。第二次复用原任务，触发历史只有一条 |
| 使用相同 DOI 再次运行论文去重，查看业务记忆 | 共享状态的互斥认领。重复项被跳过，可追溯首次认领任务 |

这些是应用层的 OS 思想。线程 ID 标识工作流上下文，业务记忆记录去重事实。
概览与运行调度每 2 秒刷新，生命周期中的虚线表示后续可能路径。全局事件流显示最近 100 条，
任务详情按 seq 翻页读取完整时间线。计划、触发历史和各记忆范围分别显示最近 100 条。
前端模块位于 `agentos/web/`，新增工作流时可扩展 `ui.js` 类型映射和 `task.js` 创建模板。
只读统计与分页查询由 `GET /api/v1/workbench` 提供，写操作沿用原有 API。

## 两层调度实验

启动工作台后，选择「调度实验」或直接打开 <http://127.0.0.1:8000/#lab>。
选择 1–12 个 Worker，点「对比两种策略」可按选中策略优先的顺序连续执行两轮。
定时触发 100 个（P10）、审批恢复 50 个（P90）、用户新建 20 个（P50）依次入队，
统一放行。每轮通过独立临时库和独立线程池运行，参数不影响常规工作台。

建议先用 4 个 Worker 比较两种算法，再勾选「限制回显并发」观察资源阻塞。
定时和新建任务共享回显配额，配额为 Worker 数量的一半向下取整，至少 1 个。
准备阶段自动批准 Mock 通知，计时从整批放行开始，每个执行段加入 180 ms 模拟 I/O。
甘特图来自运行时分配和释放事件，拖动时间条可还原对应时刻的队列。响应时间包含等待资源的时间，
占用率衡量执行槽而非 CPU。临时库在每轮结束时清理，最近 8 轮结果在服务重启前可回看。

触发调度器决定何时提交任务。运行时调度器通过持久化 READY 队列和专用线程池决定谁获得执行槽。
工作台「运行调度」展示并发上限、资源等待、审批阻塞和 Worker 分配轨迹。
[设计、状态机及故障边界](docs/08-runtime-scheduler.md)

```powershell
# 离线压力实验，使用独立库，100 次时间槽触发 + 50 次审批恢复 + 20 个新任务
uv run --locked --offline python scripts/demo_dispatch.py

# 用优先级模式启动教学工作台，常规服务也支持这些设置
$env:AGENTOS_MAX_WORKERS = '4'
$env:AGENTOS_RUNTIME_POLICY = 'priority'
$env:AGENTOS_RUNTIME_LIMITS = '{"paper_research":1,"paper_briefing":2}'
uv run --locked --offline python scripts/workbench.py
```

同一业务库只启动一个服务进程，使用一个 Uvicorn worker。Agent Worker 数量单独配置。
新建任务或计划模板可以填写 `priority`，默认 0，最高 100。创建与恢复支持 `?wait=false`，
返回提交后的快照。默认等待本轮执行结束，兼容原演示脚本。定时触发始终异步提交。

## 快速开始

先在项目根目录安装依赖并运行完整演示；首次安装需要联网：

```powershell
uv sync --locked --dev
uv run --locked --offline python scripts/demo_phase5.py --scenario all
```

该命令结束时会关闭自己的服务，保留结果与双库。人工操作请按下面的
[现场演示](#现场演示与讲述)在一个终端启动独立服务，再在另一个终端创建任务、
取得实际 `$taskId` 后运行诊断；不要将自动演示已经关闭的地址用于查询。

完整说明按 [环境与安装](#环境与安装) → [启动 API](#启动-api) →
[现场演示与讲述](#现场演示与讲述) → [阶段五离线演示](#阶段五离线演示p5-02) →
[原任务只读诊断](#原任务只读诊断p5-03) 顺序阅读。

## 环境与安装

使用 Python **3.12** 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)；本项目通过 `.python-version` 与 `requires-python` 统一使用 3.12 系列。以下命令均在项目根目录执行，无需手动激活虚拟环境。

```powershell
uv python install 3.12
uv sync --locked --dev
```

`uv.lock` 锁定依赖，提交仓库；`.venv` 是本地环境，不提交。开发依赖包含 pytest、httpx 和 Ruff。运行依赖包含 FastAPI、Uvicorn、Pydantic、Pydantic Settings、LangGraph、SQLite Checkpointer 和 APScheduler。LangGraph 提供图执行与持久化能力，AgentOS 实现任务状态、恢复校验、工具治理、触发/业务去重与执行证据。

项目版本以 `pyproject.toml` 的 `project.version` 为唯一来源；`agentos.__version__` 读取已安装的包元数据，FastAPI/OpenAPI 使用同一值。更改版本后重新运行 `uv sync --locked --dev`，使安装元数据同步更新；阶段编号不代替发布版本。

**已验证环境与前置条件：** 交付基线在 Ubuntu（Linux）上按锁文件干净安装并跑通全量测试与
离线演示；Python 3.12.3、uv 0.12.7。Windows 与 Linux 的锁定安装、全量测试和离线演示入口
由 GitHub Actions 的 `windows-latest` / `ubuntu-latest` 各跑一次，Ruff 与格式检查集中在
Linux 执行，CI 日志会打印实际的 uv 版本、解释器版本、平台和 `agentos.__version__`，
以该日志为准而不是本文档里的数字。

环境前置条件：能访问包索引完成首次安装（`uv sync` 会下载依赖），Python 3.12 系列可用。
**核心演示在依赖安装完成后不需要联网**——离线命令验证的是"依赖已就绪后的运行"，
不代替首次安装验证。

可选：复制默认配置（PowerShell）：

```powershell
Copy-Item .env.example .env
```

macOS/Linux 使用 `cp .env.example .env`。不创建 `.env` 也可直接启动。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `AGENTOS_APP_NAME` | `AgentOS` | 应用名称 |
| `AGENTOS_ENVIRONMENT` | `development` | 运行环境标识 |
| `AGENTOS_LOG_LEVEL` | `INFO` | DEBUG/INFO/WARNING/ERROR/CRITICAL |
| `AGENTOS_TASK_DATABASE_PATH` | `data/tasks.sqlite3` | Task 业务数据库（含 Schedule、Trigger、ProcessedItem 表） |
| `AGENTOS_CHECKPOINT_DATABASE_PATH` | `data/checkpoints.sqlite3` | LangGraph Checkpoint 数据库 |
| `AGENTOS_SCHEDULER_ENABLED` | `false` | 全局自动调度开关；关闭时仍可管理计划并手动触发 |
| `AGENTOS_SCHEDULER_MISFIRE_GRACE_SECONDS` | `60` | 定时回调的 misfire 宽限秒数，范围 1–86400 |

配置从当前工作目录的 `.env` 读取，进程环境变量优先。`.env` 不提交，示例文件不包含密钥。基础日志输出到标准错误；普通日志不代表业务审计能力。

数据库路径在读取 Settings 时解析为绝对路径，两个文件必须不同；已存在的文件还按文件实体核对，硬链接不能绕过分库检查。启动在初始化前再次验证路径分离。应用启动时自动建目录、初始化业务库的 Task/Approval/ToolOperation/Schedule/Trigger/ProcessedItem/审计表和 Checkpoint 库，并将 Runtime、审批、触发、计划和 Memory 服务放在 `app.state`；关闭或启动失败时释放 Checkpointer，关闭后移除相关引用。Task Repository 每次操作独立打开、关闭连接，Runtime 不持有跨图执行的数据库事务。

## 启动 API

```powershell
uv run --locked uvicorn agentos.main:create_app --factory --reload --host 127.0.0.1 --port 8000
```

访问健康检查：<http://127.0.0.1:8000/api/v1/health>。默认配置返回：

```json
{"status":"ok","app_name":"AgentOS","environment":"development"}
```

该接口仅表示 API 进程存活，不表示任务、调度器或存储已就绪，也不代表任何业务结果。
交互式 API 文档位于 <http://127.0.0.1:8000/docs>。`--reload` 用于本地开发。

**启用自动调度时必须单 worker 并关闭 reload**（reload 会重启进程并重建 job，演示会反复中断）：

```powershell
$env:AGENTOS_SCHEDULER_ENABLED = 'true'
uv run --locked uvicorn agentos.main:create_app --factory --workers 1 --host 127.0.0.1 --port 8000
```

调度器只在全局开关和计划 `enabled` 同时为真时运行；关闭时仍可用 `POST /api/v1/schedules/{id}/fire` 手动触发历史槽。计划保存在业务库，APScheduler 只用内存 JobStore，启动时由持久化计划重建 job。

## 现场演示与讲述

本节是 8–10 分钟的现场操作顺序，讲述线索为：**平台解决什么问题 → 触发并等待 →
查看原参数、批准和原线程恢复 → 拒绝及重复的独立证据 → 重启与失败诊断 → 技术边界**。
核心主链路优先展示；故障注入留在自动化测试或独立测试环境，不在现场库上临时改数据。

### 演示前准备

```powershell
# 1. 全新目录启动，避免与之前的演示或开发库互相消耗样例
$demoDir = Join-Path $env:TEMP ('agentos-live-' + [guid]::NewGuid().ToString('N'))
$env:AGENTOS_TASK_DATABASE_PATH = Join-Path $demoDir 'business.sqlite3'
$env:AGENTOS_CHECKPOINT_DATABASE_PATH = Join-Path $demoDir 'checkpoints.sqlite3'
$env:AGENTOS_SCHEDULER_ENABLED = 'false'
uv run --locked uvicorn agentos.main:create_app --factory --host 127.0.0.1 --port 8000
```

以下步骤在**另一个终端**执行，终端同样位于项目根目录：

```powershell
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
```

自动批量演示见[阶段五离线演示](#阶段五离线演示p5-02)；
本节是演示者自己看预览、自己提交决定、自己显式恢复的人工路径。

### 第一步：触发并等待（约 1 分钟）

```powershell
$body = @{ task_type = 'paper_briefing'; input = @{ recipient = 'owner@example.org'; dataset = 'security_demo' } } | ConvertTo-Json -Depth 5
$task = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/tasks' -ContentType 'application/json' -Body $body
$task.status                                 # WAITING_APPROVAL
if ($task.status -cne 'WAITING_APPROVAL') { throw '请使用新的演示双库。' }
$taskId = $task.task_id
$threadId = $task.thread_id                  # 与 task_id 是两个不同的 UUID
```

**讲述要点：** 任务没有失败，而是**主动停在副作用之前**。摘要已经保存（4 篇新摘要），
但邮件一封都没发。`task_id` 与 `thread_id` 分开：前者是业务记录，后者是 LangGraph
的恢复线程。

### 第二步：查看原参数（约 1 分钟）

```powershell
$approvals = @(Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/approvals?task_id=' + $taskId))
if ($approvals.Count -ne 1) { throw '预期一条原任务审批，请先核对状态。' }
$approvalId = $approvals[0].approval_id
$preview = Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/approvals/' + $approvalId + '/preview')
$preview.arguments | ConvertTo-Json -Depth 5   # 冻结的收件人、主题、正文
$preview.request_digest -ceq $approvals[0].request_digest   # True
```

**讲述要点：** 预览读的是业务库里**不可变的参数快照**，不依赖运行中的 Checkpoint，
只读、不授予执行权限。`request_digest` 与审批绑定同一摘要——恢复时会校验，
所以中间换参数绕不过去。

### 第三步：批准并原线程恢复（约 2 分钟）

需要现场展示重启时，在第二步之后用 Ctrl+C 停止服务，**保持服务终端及两个路径变量不变**，
在同一服务终端重新执行原 uvicorn 命令；客户端终端保留 `$taskId`、`$threadId` 和
`$approvalId`。先 GET 原任务确认仍为 WAITING_APPROVAL，再继续以下操作，不创建新任务。

```powershell
# 决定只保存，不发送
Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/approvals/' + $approvalId + '/decision') `
    -ContentType 'application/json' -Body '{"decision":"APPROVED","decision_by":"demo-reviewer"}'
(Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId)).status  # 仍为 WAITING_APPROVAL

# 显式恢复原任务，Mock 发送一次
$finished = Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/resume') `
    -ContentType 'application/json' -Body (@{ approval_id = $approvalId } | ConvertTo-Json)
$finished.status                              # SUCCEEDED
$finished.result.executed                     # True
($finished.task_id -ceq $taskId) -and ($finished.thread_id -ceq $threadId)  # True

# 发送参数与冻结预览逐字段一致
$mail = $finished.result.prepared.mail
($mail.recipient -ceq $preview.arguments.recipient) -and `
    ($mail.subject -ceq $preview.arguments.subject) -and `
    ($mail.body -ceq $preview.arguments.body)  # True
```

**讲述要点：** 决定和恢复是**两次请求**，不是一次。恢复用的是原 `task_id`/`thread_id`，
不重新收集、不重新摘要、不换正文。`MOCK_SENT` 和回执只表示 **Mock 完成**，
不代表真实邮件送达。

### 第四步：审计解释与只读诊断（约 2 分钟）

```powershell
# 完整时间线：为什么处理、为什么跳过、谁批准、是否执行、哪里失败
$after = 0L
$timeline = @()
do {
    $events = Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/events?after_seq=' + $after + '&limit=5')
    if ($events.items.Count -eq 0) { break }
    if ($events.next_after_seq -le $after) { throw '审计游标未前进，请先核对响应。' }
    $timeline += $events.items
    $after = $events.next_after_seq
} while ($true)
$timeline | Select-Object seq, event_type, actor | Format-Table
# 典型顺序：task_created → task_started → item_processed/duplicate_item_skipped
#          → briefing_prepared → tool_policy_confirmation_required → approval_requested
#          → workflow_interrupted → approval_approved → workflow_resumed
#          → tool_operation_started → tool_operation_succeeded → task_succeeded

# 一次命令拿到关联事实与不确定项
uv run --locked --offline python scripts/inspect_task.py --base-url http://127.0.0.1:8000 --task-id $taskId --json
```

**讲述要点：** 审计按 `seq` 升序，读到**空页**才算读完；`limit` 截断不代表拿到全量。
诊断只调用 GET，不写入、不补记事件、不执行工具，并且明确区分「业务完成」和
「工具执行完成」。它会如实报告**哪些事实确认了、哪些仍不确定**——例如 ToolOperation
行状态、Checkpoint 健康和独立 Mock 调用计数公开接口都没有暴露。

### 第五步：重复与拒绝的独立证据（约 2 分钟）

```powershell
# 重复：同一批数据的新任务不再摘要，也不产生发送审批
$again = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/tasks' -ContentType 'application/json' -Body $body
$again.result.status                          # NO_NEW_ITEMS

# 拒绝：使用尚未处理过的另一组数据，不清空 Memory
$rejectBody = @{ task_type = 'paper_briefing'; input = @{ recipient = 'owner@example.org'; dataset = 'security_rejected' } } | ConvertTo-Json -Depth 5
$rejected = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/tasks' -ContentType 'application/json' -Body $rejectBody
if ($rejected.status -cne 'WAITING_APPROVAL') { throw '拒绝样例已被处理，请核对原库。' }
$rejectApprovals = @(Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/approvals?task_id=' + $rejected.task_id))
if ($rejectApprovals.Count -ne 1) { throw '预期一条拒绝样例审批。' }
$rejectId = $rejectApprovals[0].approval_id
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/approvals/' + $rejectId + '/preview')
Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/approvals/' + $rejectId + '/decision') `
    -ContentType 'application/json' -Body '{"decision":"REJECTED","decision_by":"demo-reviewer","reason":"演示拒绝"}'
$rejectFinished = Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $rejected.task_id + '/resume') `
    -ContentType 'application/json' -Body (@{ approval_id = $rejectId } | ConvertTo-Json)
$rejectFinished.result.status                # REJECTED
$rejectFinished.result.executed              # False
```

拒绝路径使用另一组新数据，因为 `security_demo` 已被上面处理过。
三类防重证据各自独立：
同槽重复触发只读取原 Task、跨任务重复论文不再摘要、同一操作的重复恢复不重发。

### 第六步：技术边界（约 1 分钟）

收尾时明确区分三件事（详见[项目价值与当前能力](#项目价值与当前能力)）：

- **平台自研**：状态机与持久化、审批绑定与恢复校验、治理策略与幂等认领、去重、审计、诊断。
- **复用组件**：LangGraph（图执行、中断、Checkpoint）、APScheduler（调度）、
  FastAPI/Uvicorn（HTTP）、SQLite（存储）。没有自研引擎。
- **Mock 边界**：固定离线论文集、模板摘要、`MockMailExecutor` 邮件、模拟审批客户端。
  `decision_by` 是声明不是认证身份。

### 现场注意事项

- 演示库必须是**新目录**；同一数据集第二次创建会是 `NO_NEW_ITEMS`，不是失败。
- 演示脚本的服务只监听本机随机端口，人工服务监听 `127.0.0.1`；诊断工具是 GET 客户端，
  不启动监听服务。主链路不依赖外部论文源、模型或 SMTP。
- 若中途服务异常，不要新建任务来"补发"——先查原 Task、Approval、ToolOperation 和事件，
  见[定时演示与失败排查](#定时演示与失败排查)的人工排查表。
- 重启恢复演示：保持两个数据库路径不变重启，再对原 `task_id`/`approval_id` 继续，
  不会重新摘要或改写正文。

## 阶段五离线演示（P5-02）

依赖安装完成后，在项目根目录运行：

```powershell
uv run --locked --offline python scripts/demo_phase5.py --scenario all

# 也可只运行一个场景；指定的运行目录必须尚不存在
uv run --locked --offline python scripts/demo_phase5.py --scenario restart --run-dir .runs/phase5/my-restart --timeout 60
```

支持 approve、reject、restart、dedup、timer，默认 all。all 各场景使用独立双库，
每次运行在 `.runs/phase5/` 新建会话，已有目录拒绝覆盖，开发库不受影响。
脚本启动仅监听本机随机端口的独立服务进程，经真实 HTTP、LangGraph、双 SQLite
和 APScheduler 验证行为，不依赖外部模型、论文源或 SMTP；首次安装依赖可能联网。

| 场景 | 核对结果 |
| --- | --- |
| approve | 决定本身零发送，显式 resume 后发送一次；再次 resume 被拒绝且不重发 |
| reject | 3 篇摘要保留、零发送，正常结果为 REJECTED |
| restart | 两个独立进程复用原双库和 Task/thread/审批；摘要/发送从 4/0 变为 0/1，发送参数与冻结预览一致 |
| dedup | 同槽复用原 Task，跨任务命中旧论文不重复摘要；NO_NEW_ITEMS 不产生发送审批 |
| timer | 真实定时器触发首个槽并等待审批，核对 trigger/schedule 审计绑定，停用后关闭进程 |

自动演示使用**模拟审批客户端**，decision 和 resume 是两次请求；这不构成人员身份
认证。人工查看预览、提交决定和恢复的步骤见[审计查询与审批预览](#审计查询与审批预览p4-04)。

stdout 为 JSON，日志写 stderr；本轮根目录的 `result.json` 保存 ID、路径、断言、
每个服务 PID 的 Mock 计数和未确认项，异常细节保存在对应运行目录的
`diagnostics.log`。退出码 0 表示演示断言通过，1 表示运行/证据失败或中断，2 表示
参数错误。请求与轮询共享场景截止时间，不自动重试写请求。

结束后服务地址不再可访问，数据库保留供复核。关闭使用独立的 15 秒正常排空预算，
最终计数在排空后获取；若无法正常关闭，只终止本脚本拥有的子进程并报告失败，
将最终计数及在途写入标为未知，不重置或重放。演示同时复用下述只读核验函数，
结果保存在 `observed.diagnostics`；独立 Mock 计数仍由受管理演示进程提供。

## 原任务只读诊断（P5-03）

先按原配置启动 API，再替换为实际任务 ID：

```powershell
$taskId = '替换为实际任务 UUID'
uv run --locked --offline python scripts/inspect_task.py --base-url http://127.0.0.1:8000 --task-id $taskId --json --timeout 60
```

`--base-url` 为不含凭据、路径或查询串的 HTTP(S) 服务地址；诊断只调用现有 GET，
不初始化数据库、不解析 Checkpoint、不提交决定、不恢复或重放任务。不加 `--json`
时输出相同事实的文本版本。所有请求与审计分页共享一个截止时间，响应头、响应体
和分块编码的底层读取也使用剩余预算，持续少量返回数据不会重置超时。审计读到空页才
标记 `read_until_empty`，历史完整性仍为未知。

JSON 是一个 `schema_version=1` 对象，包含 `base_url`、UTC `observed_at`、`task`、
`correlations`、`business_result`、`tool_execution`、`coverage`、`unconfirmed`、
`ok` 和 `error`。stdout 仅放结果，失败提示放 stderr。退出码 0 表示诊断完成，
**包括成功诊断 FAILED 任务**；1 表示服务、存储、超时、响应损坏或证据冲突，
2 表示参数错误。输出不包含邮件正文、完整地址、原始论文 URL/查询串或底层异常；
论文关联使用 SHA-256，审批预览仅报告绑定摘要及核验情况。

后续预览或分页失败时，已取得且属于原 Task/thread 的审批、操作 ID 仍保留在
`correlations`，并标记 `partial=true`；此时 `ok=false`，不提供已完成的执行结论。
`partial=false` 仅表示本轮关联核验完成，历史与查询范围是否完整仍以 coverage 为准。
稳定观察下，任务状态与终态审计、等待状态与执行事件、CONFIRM 工具与必需的已保存
批准记录必须一致；观察正在变化也不能解释同一 Task 同时存在成功和失败两种终态事实。
首次或末次读取的 Task 若已完成，其终态仍与已读审计核对，不因审批变化跳过。
缺少旧审计历史仍按未知处理，不能据此推断没有副作用。

业务完成与执行完成分别解释：等待审批表示暂停，决定已保存仍需显式 resume；
REJECTED/NO_NEW_ITEMS 可以正常完成且不发送，PROCESSED 只表示摘要保存；
MOCK_SENT 和回执表示 Mock 完成，不代表真实邮件送达。缺少成功事件不能证明
没有副作用，`decision_by` 也不代表经过认证的身份。

策略观察事件可能早于审批写入：如果只有 `tool_policy_confirmation_required`，
尚未查到审批，报告 `APPROVAL_REQUIRED_PERSISTENCE_UNCONFIRMED`，并将事件中的
审批 ID 单列为未确认关联，不作为已保存审批或执行证据。已保存决定、审批请求事实
及执行事件引用缺失审批时，仍按证据冲突处理。重启演示会保留重启前、恢复后的诊断报告。

公开接口没有 ToolOperation 状态、Checkpoint 健康或独立调用计数，因此报告相应
空值与限制。processed-items 优先按已知 item_key 精确查找；等待简报任务未公开
完整准备结果时仅查询最多 100 条 scope 样本，明确不完整，不猜测论文或重新准备。
trigger 列表同样有界，审计引用的 trigger 会额外精确读取。多次 GET 不是原子快照；
观察到 Task/审批变化时保留最初 Task、标记变化，建议再次只读查询。

B/D 可复用 `agentos.diagnostics.inspect_task(base_url, task_id, timeout=60)`，
注入 `get(path)` 与既有单调时钟 `deadline`；注入的 transport 也应限制单次请求
耗时。`read_timeline(get, task_id, thread_id=..., limit=100)` 提供公共分页核验，
`verify_evidence(...)` 接受现有共享业务模型。查询或断言失败都不构成自动重放依据。

## 受控论文简报（P4-03）

自动调度保持关闭并启动 API 后，可复用原审批/恢复接口运行新任务：

```powershell
$body = @{ task_type = 'paper_briefing'; input = @{ recipient = 'owner@example.org'; dataset = 'security_demo' } } | ConvertTo-Json -Depth 5
$task = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/tasks' -ContentType 'application/json' -Body $body
$task | ConvertTo-Json -Depth 8 # 空库首次为 WAITING_APPROVAL；此时摘要已保存，邮件未发送
$approvals = @(Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/approvals?task_id=' + $task.task_id))
$approvalId = $approvals[0].approval_id
# 决定仅保存，不发送；决定前先查看冻结的收件人、主题和正文
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/approvals/' + $approvalId + '/preview')
Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/approvals/' + $approvalId + '/decision') -ContentType 'application/json' -Body '{"decision":"APPROVED","decision_by":"demo-reviewer"}'
$resumeBody = @{ approval_id = $approvalId } | ConvertTo-Json
$finished = Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $task.task_id + '/resume') -ContentType 'application/json' -Body $resumeBody
$finished.result | ConvertTo-Json -Depth 8 # MOCK_SENT、mock=true，完整 prepared 与原审批参数一致
```

上述审批路径以该数据集尚未处理为前提。再次创建同批新任务会直接 NO_NEW_ITEMS，
不创建邮件审批；拒绝演示可使用另一组新数据 `security_rejected`，决定改为 REJECTED
并提供 reason，恢复后结果为 REJECTED 且无发送。`security_empty` 默认规则下无命中。
等待期间可重启服务，再用相同审批和任务 ID 决定/恢复；不会重新摘要或更换正文。
等待期间即使更新主题或正文模板，恢复也按原持久化快照发送；新任务采用新模板。
准备事件保存完整 PreparedBriefing 的指纹，恢复时同时核对统计、摘要顺序和邮件参数；
指纹缺失或内容冲突会拒绝执行，不从 Checkpoint 反填证明。该校验不重新渲染旧模板。
等待任务的 result 为 null，预览接口 `GET /api/v1/approvals/{approval_id}/preview` 提供
待审批正文；正常结束后，resume 响应和任务详情的 result.prepared.mail 包含冻结正文
（批准和拒绝均适用）。原审批列表不返回邮件参数，审计详情不含正文或完整地址。

BUSY 单独统计，不伪报为已处理；PROCESSING/EXECUTING/FAILED 不自动抢占、重试或补发。
业务事实与审计在同库原子提交，Checkpoint 独立；发送后保存失败可能留下 RUNNING Task
和已成功或不确定的操作，需联合查询事实核对，不通过创建新任务声称可靠补发。
工具回执在保存前重新校验，非法输出保存为安全 FAILED；创建执行遇到业务绑定或
准备结果冲突返回安全 409，存储失败返回 503，均不盲目重发。
完整服务交接和数据库兼容规则见 [P4-03 交接说明](docs/04-phase4-tasks.md#p4-03-已落地的邮件与工作流交接)。

## 审计查询与审批预览（P4-04）

阶段四新增三类只读接口：任务审计时间线、审批发送预览和处理记录 scope 筛选。查询
只读已保存事实，不触发图、发送、恢复或补记事件；路由只调用业务服务，不直接写
SQLite，也不从 Checkpoint 拼装记录。审计从升级到阶段四后开始记录，旧任务没有历史
事件时返回空列表。先完成[环境安装](#环境与安装)，按下面方式启动服务，
再在另一个 PowerShell 终端执行查询与审批步骤。

本节与前面的 P4-03 演示应分别使用空库。若已跑过前一段，请先停止旧服务，在新的
PowerShell 窗口用以下独立路径启动，再到另一终端执行本节步骤；原数据库会保留。

```powershell
$demoDir = Join-Path $env:TEMP ('agentos-phase4-' + [guid]::NewGuid().ToString('N'))
$env:AGENTOS_TASK_DATABASE_PATH = Join-Path $demoDir 'business.sqlite3'
$env:AGENTOS_CHECKPOINT_DATABASE_PATH = Join-Path $demoDir 'checkpoints.sqlite3'
$env:AGENTOS_SCHEDULER_ENABLED = 'false'
uv run --locked uvicorn agentos.main:create_app --factory --host 127.0.0.1 --port 8000
```

```powershell
# 1. 创建简报任务：空库首次为 WAITING_APPROVAL，摘要已保存、邮件未发送
$body = @{ task_type = 'paper_briefing'; input = @{ recipient = 'owner@example.org'; dataset = 'security_demo' } } | ConvertTo-Json -Depth 5
$task = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/tasks' -ContentType 'application/json' -Body $body
$taskId = $task.task_id
if ($task.status -ne 'WAITING_APPROVAL') { throw '本节需使用新的数据库；该数据集可能已经处理。' }

# 2. 审计时间线：为什么处理、为什么跳过、谁批准、是否执行、哪里失败
$events = Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/events')
$events.items | Select-Object seq, event_type, actor, approval_id, operation_id | Format-Table
$events.next_after_seq                        # 本页最后一条 seq；空页不推进

# 3. 续查与筛选：after_seq 严格非负整数，limit 1–100 默认 50，筛选取交集
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/events?after_seq=' + $events.next_after_seq + '&limit=5')
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/events?event_type=item_processed')
# 读到空页才算读完；limit 截断不代表已返回全量时间线

# 4. 审批预览：决定前查看冻结的收件人、主题、正文与请求摘要（只读，不授予执行权限）
$approvals = @(Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/approvals?task_id=' + $taskId))
if ($approvals.Count -ne 1) { throw '预期一条待审批记录，请核对原任务状态。' }
$approvalId = $approvals[0].approval_id
$preview = Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/approvals/' + $approvalId + '/preview')
$preview.arguments | ConvertTo-Json -Depth 5
$preview.request_digest -ceq $approvals[0].request_digest   # True（与审批绑定同一摘要）

# 5. 批准后显式恢复：Mock 发送一次，参数与预览一致；再查事件可见 succeeded
Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/approvals/' + $approvalId + '/decision') -ContentType 'application/json' -Body '{"decision":"APPROVED","decision_by":"demo-reviewer"}'
$finished = Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/resume') -ContentType 'application/json' -Body (@{ approval_id = $approvalId } | ConvertTo-Json)
$mail = $finished.result.prepared.mail
($mail.recipient -ceq $preview.arguments.recipient) -and `
    ($mail.subject -ceq $preview.arguments.subject) -and `
    ($mail.body -ceq $preview.arguments.body)            # True（逐字段、区分大小写比较）
(Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/events?event_type=tool_operation_succeeded')).items.Count  # 1

# 6. 新任务处理同一批数据：NO_NEW_ITEMS，不创建审批；事件说明 duplicate 与 owner
$again = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/tasks' -ContentType 'application/json' -Body $body
$again.result.status                          # NO_NEW_ITEMS
(Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $again.task_id + '/events?event_type=duplicate_item_skipped')).items |
    Select-Object -First 1 | ForEach-Object { $_.details.owner_task_id -eq $taskId }   # True

# 7. 两个 Memory scope 分别查询：papers 仍是阶段三记录，新 scope 保存摘要
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/v1/processed-items'
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/v1/processed-items?scope=paper_briefing%3Av1'
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/v1/processed-items?scope=paper_briefing%3Av1&status=PROCESSED&limit=5'
```

macOS/Linux 使用 curl 时，把 PowerShell 变量换成上一步 JSON 里的对应字段即可，请求
路径与参数一致；示例将 `scope=paper_briefing:v1` 的冒号编码为 `%3A`。

**接口行为：**

| 接口 | 成功 | 失败 |
| --- | --- | --- |
| `GET /api/v1/tasks/{task_id}/events` | 200，返回 `items` 与 `next_after_seq` | 404 任务不存在；422 非法 `event_type`/`after_seq`/`limit` 或 UUID；503 存储不可用 |
| `GET /api/v1/approvals/{approval_id}/preview` | 200，返回原绑定与冻结邮件参数 | 404 审批不存在；409 旧工具无邮件预览；422 非法 UUID；503 快照损坏或存储不可用 |
| `GET /api/v1/processed-items` | 200，返回处理记录数组 | 422 非法 `scope`/`item_key`/`status`/`limit`；503 存储不可用 |

**语义要点：**

- 事件按数据库递增 `seq` 排序，而不是按 `event_time`；`seq` 只表示入库顺序，不保证
  跨线程因果，也不要求连续无缺号。`next_after_seq` 是本页最后一条的 `seq`，空页保持
  传入的游标不变，因此调用方应读到空页为止，不能把被 `limit` 截断的一页当作全量。
- `event_type`、`after_seq`、`limit` 同时给出时取交集；`limit` 默认 50、范围 1–100，
  `after_seq` 为严格非负十进制整数（`"12"` 可接受，`1.5`、`-1`、`5.0` 返回 422）。
- 存在 Task 但没有匹配事件返回 200 空列表，Task 不存在才是 404。
- 事件详情只含允许字段（状态转换、`source`、论文 `scope`/`item_sha256`/`owner_task_id`、
  简报 `stats`/`prepared_digest`、工具 `tool_name`/`request_digest`/安全原因码、审批
  `decision_by_sha256`）；邮件正文、完整收件地址、原始 DOI/URL 和原始异常都不进入
  审计。`decision_by` 是提交者声明而非认证身份，本阶段不作为访问控制依据。
- 预览读取业务库中不可变的操作参数快照，不依赖运行中的 Checkpoint，不追加事件、
  不执行工具；旧工具没有邮件快照，返回 409。预览与 resume 后的
  `result.prepared.mail` 是同一份冻结参数。
- `scope` 省略时仍查询 `papers`，保持阶段三行为；`paper_briefing:v1` 保存
  PaperSummary。同一 `item_key` 在两个 scope 中互不压制，`item_key`/`status`/`limit`
  可与 `scope` 组合取交集。
- 重复统计按候选出现次数，审计按当前任务内的唯一论文与逻辑步骤记录。默认首批
  有 2 条同批镜像跳过事件；另一个任务再次处理时，duplicates=6 对应 4 个唯一论文的
  duplicate_item_skipped 事件。同批镜像已包含在这些论文的业务重复中，不再另记一条；
  事件键包含当前 task_id，跨任务保留各自的观察记录，并非复用前一任务的事件。

**重启与失败核对：**

```powershell
# 等待审批期间重启服务，再用相同 task_id/approval_id 继续
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/events')   # 原时间线完整保留
# 批准/拒绝后恢复：使用原 Checkpoint，不重新收集、不重新摘要、不更换正文

# 发送后 Task 保存失败：Task 可能仍为 RUNNING，操作已 SUCCEEDED；resume 返回 409
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/events?event_type=tool_operation_succeeded')
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId) | Select-Object status
# 排查需联合原 Task、Approval、ToolOperation 与事件；不通过新建任务声称补发

# 拒绝与无新内容：REJECTED 时 executed=false 且零发送；NO_NEW_ITEMS 不创建审批
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $taskId + '/events?event_type=approval_rejected')
```

## 审批与恢复演示（P2-05）

该演示走 HTTP 接口，实际进入应用 lifespan、调用真实图并保存到配置的两份数据库。工具策略由服务端决定：`mock_echo` 直接允许、`mock_notify` 需要审批、`mock_blocked` 直接拒绝。

启动服务后，在另一个终端执行以下 PowerShell 命令：

```powershell
# 1. 创建受控工具任务：CONFIRM 策略会保存等待状态并返回 201
$created = Invoke-RestMethod -Method Post `
    -Uri 'http://127.0.0.1:8000/api/v1/tasks' `
    -ContentType 'application/json' `
    -Body '{"task_type":"demo_tool","input":{"tool_name":"mock_notify","text":"hello"}}'
$created | ConvertTo-Json -Depth 5      # status = WAITING_APPROVAL

# 2. 查询等待状态与待处理审批
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $created.task_id)
$approvals = Invoke-RestMethod `
    -Uri ('http://127.0.0.1:8000/api/v1/approvals?task_id=' + $created.task_id)
$approvals | ConvertTo-Json -Depth 5    # status = PENDING

# 3. 提交批准决定（只保存决定，不执行工具）
Invoke-RestMethod -Method Post `
    -Uri ('http://127.0.0.1:8000/api/v1/approvals/' + $approvals[0].approval_id + '/decision') `
    -ContentType 'application/json' `
    -Body '{"decision":"APPROVED","decision_by":"owner"}'

# 4. 使用原任务恢复，工具只执行一次
$finished = Invoke-RestMethod -Method Post `
    -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $created.task_id + '/resume') `
    -ContentType 'application/json' `
    -Body ('{"approval_id":"' + $approvals[0].approval_id + '"}')
$finished | ConvertTo-Json -Depth 5      # status = SUCCEEDED, result.executed = true
```

macOS/Linux 可使用以下命令：

```bash
created=$(curl -sS -X POST 'http://127.0.0.1:8000/api/v1/tasks' \
    -H 'Content-Type: application/json' \
    -d '{"task_type":"demo_tool","input":{"tool_name":"mock_notify","text":"hello"}}')
task_id=$(printf '%s' "$created" | uv run --locked python -c \
    'import json, sys; print(json.load(sys.stdin)["task_id"])')
approval_id=$(curl -sS "http://127.0.0.1:8000/api/v1/approvals?task_id=$task_id" \
    | uv run --locked python -c \
    'import json, sys; print(json.load(sys.stdin)[0]["approval_id"])')
curl -sS -X POST "http://127.0.0.1:8000/api/v1/approvals/$approval_id/decision" \
    -H 'Content-Type: application/json' \
    -d '{"decision":"APPROVED","decision_by":"owner"}'
curl -sS -X POST "http://127.0.0.1:8000/api/v1/tasks/$task_id/resume" \
    -H 'Content-Type: application/json' \
    -d "{\"approval_id\":\"$approval_id\"}"
printf '\n'
```

**其他演示场景：**

- **人工拒绝**：把第 3 步的请求体改成 `{"decision":"REJECTED","decision_by":"owner","reason":"Owner declined"}`，恢复后任务安全结束，`result.executed` 为 `false` 且 `result.reason` 说明原因，工具调用次数为 0。
- **直接允许/拒绝**：`mock_echo` 创建即 `SUCCEEDED` 并执行一次；`mock_blocked` 创建即 `SUCCEEDED` 但 `executed` 为 `false`，不产生审批记录。
- **重启恢复**：在第 2 步之后停止并重启服务（两个数据库路径保持不变），原 Task、审批和 Checkpoint 仍可查询；重启不会自动执行等待中的任务，按第 3、4 步显式继续即可，不需要重新创建任务。
- **重复请求**：重复提交相同决定返回已有记录（保留首次人员、原因和时间）；相反决定返回 409。重复或并发恢复只有一个请求成功，其余返回 409，工具不会重复执行。

**接口行为：**

| 接口 | 成功 | 失败 |
| --- | --- | --- |
| `GET /api/v1/approvals` | 200，返回审批数组 | 422 非法筛选参数；503 存储不可用 |
| `POST /api/v1/approvals/{approval_id}/decision` | 200，返回已保存决定 | 404 审批不存在；409 相反决定或绑定冲突；422 非法请求体；503 存储不可用 |
| `POST /api/v1/tasks/{task_id}/resume` | 200，返回最新 Task | 404 任务或审批不存在；409 状态不允许、绑定或 Checkpoint 不一致；422 非法请求体；503 工作流配置或存储不可用 |

恢复接口只接受 `{"approval_id": ...}`。待处理审批、终态任务、他人审批、参数摘要不匹配都不能触发工具执行；请求体里附加 `approved`、`decision`、`input`、`thread_id` 等字段会被校验拒绝（422），不会改变执行权限。提交决定与恢复执行是分开的两步，便于在恢复失败后先查询再处理。

**限制：** 业务记录与 Checkpoint 分开提交，不承诺跨库原子事务，也不承诺任意外部工具的 Exactly-once。如果任一存储提交失败，请先读取原 Task、Approval、ToolOperation 并核对 Checkpoint，不要重新创建任务来“恢复”。恢复入口仅接受绑定一致、操作为 PENDING 且 Checkpoint 正处于审批中断的等待任务。遗留 RUNNING、EXECUTING 或业务库与 Checkpoint 不一致的记录需人工核对执行证据，不自动重置状态或重试工具。工具结果已提交但 Checkpoint/Task 保存失败时也不自动续跑。本阶段审批按可信的课程演示环境实现，没有账号与权限体系；持久化审计事件由阶段四提供，只追加、不可编辑或删除，不含防篡改签名。

## 计划、触发与业务去重演示（P3-04）

本节演示阶段三的四类接口：计划管理、手动触发、触发记录和处理记录。所有请求都经
业务服务完成；触发经 Runtime 执行真实图，查询只读已保存记录，路由不操作
调度器对象或数据库。先按[启动 API](#启动-api)启动服务（自动调度保持关闭），再在另一个
PowerShell 终端执行：

```powershell
# 1. 创建已启用的固定间隔计划；时间槽 = start_at + n * interval_seconds
$planBody = @{
    task_request     = @{ task_type = 'demo_echo'; input = @{ text = 'scheduled hello' } }
    interval_seconds = 600
    start_at         = '2026-01-01T00:00:00Z'
    enabled          = $true
} | ConvertTo-Json -Depth 4
$plan = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/schedules' `
    -ContentType 'application/json' -Body $planBody
$plan.schedule_id

# 2. 显式提交同一合法历史槽两次：相同 trigger_id/task_id，只执行一次
$slot = @{ scheduled_for = '2026-01-01T00:00:00Z' } | ConvertTo-Json
$first = Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/schedules/' + $plan.schedule_id + '/fire') `
    -ContentType 'application/json' -Body $slot      # HTTP 201, duplicate = false
$again = Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/schedules/' + $plan.schedule_id + '/fire') `
    -ContentType 'application/json' -Body $slot      # HTTP 200, duplicate = true
$again.trigger_id -eq $first.trigger_id              # True
$again.task.task_id -eq $first.task.task_id          # True

# 3. 按 trigger_id 定位原任务，或按计划/任务筛选触发记录
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/triggers/' + $first.trigger_id)
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/triggers?schedule_id=' + $plan.schedule_id)
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/triggers?task_id=' + $first.task.task_id)

# 4. 下一槽是新事件、新任务；跨任务业务去重另见下方 demo_memory 演示
$next = Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:8000/api/v1/schedules/' + $plan.schedule_id + '/fire') `
    -ContentType 'application/json' -Body (@{ scheduled_for = '2026-01-01T00:10:00Z' } | ConvertTo-Json)
$next.trigger_id -ne $first.trigger_id                # True

# 5. 停用后不再接受触发，历史记录保留
Invoke-RestMethod -Method Patch -Uri ('http://127.0.0.1:8000/api/v1/schedules/' + $plan.schedule_id) `
    -ContentType 'application/json' -Body '{"enabled":false}'
```

macOS/Linux 使用 curl 时，把 `$plan.schedule_id` 换成 `$(printf '%s' "$plan" | uv run --locked python -c 'import json,sys; print(json.load(sys.stdin)["schedule_id"])')` 即可，请求体与上面一致。

**接口行为：**

| 接口 | 成功 | 失败 |
| --- | --- | --- |
| `POST /api/v1/schedules` | 201，返回已保存计划 | 422 非法请求体或间隔/基准时间越界；409 计划冲突；503 未注册工作流或存储不可用 |
| `GET /api/v1/schedules` | 200，返回计划数组 | 422 非法 `limit`；503 存储不可用 |
| `GET /api/v1/schedules/{schedule_id}` | 200，返回计划 | 404 计划不存在；422 非法 UUID；503 存储不可用 |
| `PATCH /api/v1/schedules/{schedule_id}` | 200，返回更新后计划 | 404 计划不存在；409 修订号冲突；422 请求体含 `enabled` 以外字段；503 存储不可用 |
| `POST /api/v1/schedules/{schedule_id}/fire` | 首次接收 201，重复接收 200，返回 `trigger_id`/`duplicate`/最新 Task | 404 计划不存在；422 非锚定槽或未来槽；409 计划停用或载荷冲突；503 工作流或存储不可用 |
| `GET /api/v1/triggers` | 200，返回触发记录数组 | 422 非法筛选参数或 `limit`；503 存储不可用 |
| `GET /api/v1/triggers/{trigger_id}` | 200，返回触发记录 | 404 触发不存在；422 非法 UUID；503 存储不可用 |
| `GET /api/v1/processed-items` | 200，返回处理记录数组 | 422 非法 `item_key`/`status`/`limit`；503 存储不可用 |

**语义要点：**

- fire 的 `scheduled_for` 必须属于该计划的合法槽且不晚于当前时间，时区先规范化为 UTC；`source` 由服务端固定为 `manual`，请求体里传 `source`、`task_request`、`trigger_id` 等字段一律 422。
- 201/200 只表示**是否首次接收**，不代表 Task 的执行状态。重复接收只读取原 Task，即使它是 `CREATED`、`RUNNING`、`WAITING_APPROVAL` 或 `FAILED` 也不会重跑；等待审批仍按 [P2-05 演示](#审批与恢复演示p2-05)继续。
- `PATCH` 只接受 `{"enabled": ...}`，计划的任务模板、基准时间和间隔创建后不可修改；停用不删除历史触发和处理记录。
- 列表接口返回裸数组，顺序稳定（计划/处理记录按创建时间，触发记录按 `received_at`），`limit` 为严格整数 1–100，默认 50；`"5"` 可接受，`5.0`、`0`、`101` 返回 422。
- `POST /api/v1/tasks` 语义不变：多次调用仍创建多个任务。触发防重只由 fire/定时入口保证，业务去重只由 Memory 保证，两者互不替代。

## 业务 Memory 演示（P3-03）

服务启动后，在另一个 PowerShell 终端运行以下命令。固定离线样例含 7 条论文，
覆盖 DOI、URL 和内容哈希等价形式；无需外网或密钥。

```powershell
$body = uv run --locked python -c "import json; from agentos.memory.samples import demo_memory_input; print(json.dumps({'task_type':'demo_memory','input':demo_memory_input().model_dump(mode='json')},ensure_ascii=False))"
$first = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/tasks' -ContentType 'application/json' -Body ([System.Text.Encoding]::UTF8.GetBytes($body))
$first.result | ConvertTo-Json -Depth 6  # processed=4, duplicates=3, busy=0
$second = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/tasks' -ContentType 'application/json' -Body ([System.Text.Encoding]::UTF8.GetBytes($body))
$second.result | ConvertTo-Json -Depth 6 # processed=0, duplicates=7, busy=0
```

以上预期统计针对空业务库。两个请求创建不同 Task/thread，重复项引用首次认领 task_id，
不会再次调用处理器。重启服务并再次提交仍命中已有记录。规范化与服务接入细节见
[P3-03 交接说明](docs/03-phase3-tasks.md#p3-03-已落地的-memory-交接)。
只有 PROCESSED 表示 Mock 业务处理已完成，不表示论文已发送邮件。
PROCESSING 返回 BUSY，FAILED 报安全业务失败，均不自动重试；处理结果、Checkpoint
或 Task 保存失败可能留下需人工核对的状态，两库没有跨库事务。

用处理记录接口解释「为什么处理、为什么跳过、谁认领的」：

```powershell
# 全部记录：规范标识、规则版本、原认领任务、状态与结果
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/v1/processed-items'
# 按规范业务键或状态筛选，两者同时给出时取交集
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/v1/processed-items?item_key=doi%3A10.1234%2Fdemo'
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/v1/processed-items?status=PROCESSED'
```

单条记录示例（`item_key` = `identity_kind:normalized_identity`，`identity_version` 固定 1）：

```json
{
  "scope": "papers",
  "item_key": "doi:10.1234/demo",
  "identity_kind": "doi",
  "normalized_identity": "10.1234/demo",
  "identity_version": 1,
  "task_id": "7a2fefb9-5ad7-4b99-96d0-0b5fd87543c7",
  "status": "PROCESSED",
  "result": {"text": "Security paper"},
  "error": null,
  "processed_at": "2026-12-08T11:03:39.496833Z"
}
```

`PROCESSING` 记录没有 `result`/`processed_at`，表示被占用或结果不确定，不计入「已处理重复」；
`FAILED` 只保存安全的 `ITEM_PROCESSING_FAILED`，本阶段不自动重试。处理记录是只读接口，
本阶段不提供修改或重跑入口。应用内部对应
`app.state.memory_service.list_items(item_key=None, status=None, limit=50)`。

整批论文标识在共享请求模型中提前校验，任务创建和计划模板采用同一标准。
任一论文的 DOI、URL 查询编码或规范键长度非法，或者 URL 含用户名/密码，
直接任务请求返回 422，整批均不落库、不调用处理器。即使同时提供合法 DOI，
也不能绕过 URL 校验。Memory 日志用事件、当前任务、已知原认领任务和标识摘要解释
处理、重复、占用、失败及存储不确定性，不记录原始 URL 查询串或处理器错误详情。

## 创建和查询任务

服务启动后，在另一个终端执行以下 PowerShell 命令。创建接口会同步执行最小图，返回 **201** 和已保存的最终任务状态；查询接口只读数据库，不会重新执行图。

```powershell
$requestBody = @{
    task_type = 'demo_echo'
    input = @{ text = 'hello AgentOS' }
} | ConvertTo-Json -Depth 3

$created = Invoke-RestMethod -Method Post `
    -Uri 'http://127.0.0.1:8000/api/v1/tasks' `
    -ContentType 'application/json' `
    -Body $requestBody
$created | ConvertTo-Json -Depth 5

$task = Invoke-RestMethod `
    -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $created.task_id)
$task | ConvertTo-Json -Depth 5
```

成功响应的 `status` 为 `SUCCEEDED`，`result.text` 与规范化后的输入一致；`task_id` 和 `thread_id` 是两个不同的 UUID。图执行失败但 FAILED 状态已成功保存时，创建接口仍返回 201，响应中的 `error.code` 为 `WORKFLOW_EXECUTION_FAILED`，`result` 为 null。查询不存在的合法 UUID 返回 404；非法输入或 UUID 返回 422；存储不可用返回 503。

macOS/Linux 可使用以下命令：

```bash
created=$(curl -sS -X POST 'http://127.0.0.1:8000/api/v1/tasks' \
    -H 'Content-Type: application/json' \
    -d '{"task_type":"demo_echo","input":{"text":"hello AgentOS"}}')
printf '%s\n' "$created"
task_id=$(printf '%s' "$created" | uv run --locked python -c \
    'import json, sys; print(json.load(sys.stdin)["task_id"])')
curl -sS "http://127.0.0.1:8000/api/v1/tasks/$task_id"
printf '\n'
```

多次 POST 会创建多个独立任务，任务创建不保证幂等。demo_memory 仍通过共享业务记录
跨任务去重；同一计划槽的触发防重由 fire/定时入口保证。

## 重启持久化验证

保持上面的 `$created`（PowerShell）或 `$task_id`（macOS/Linux），按 `Ctrl+C` 停止服务，再使用相同配置重新启动。随后查询同一任务：

```powershell
Invoke-RestMethod `
    -Uri ('http://127.0.0.1:8000/api/v1/tasks/' + $created.task_id) `
    | ConvertTo-Json -Depth 5
```

```bash
curl -sS "http://127.0.0.1:8000/api/v1/tasks/$task_id"
printf '\n'
```

重启后仍能读取原任务，查询不会重放工作流。自动化测试还使用 LangGraph Checkpointer 的公开接口读取原 `thread_id` 对应的图状态，验证 Checkpoint 落盘和不同线程的隔离。若使用 `--reload` 或环境变量配置，重启时必须保持两个数据库路径不变；`data/` 下的本地数据库不入库。

计划、触发和处理记录同样保存在业务库，重启后仍可查询。启用自动调度时，重启会从固定基准时间计算下一个未来槽，**不会补发停机期间错过的历史槽**；需要补做时用 `POST /api/v1/schedules/{id}/fire` 显式提交该历史槽。

**限制：** 本阶段只保证已提交的 Task、计划、触发和处理记录可重新读取，不提供崩溃自动续跑。进程中断留下的 CREATED/RUNNING 记录会保留，不会自动重试。Task 与 Checkpoint 使用独立 SQLite 文件，不保证跨库原子提交。

## 定时演示与失败排查

**自动定时演示**（`AGENTOS_SCHEDULER_ENABLED=true`，单 worker、关闭 reload）：

```powershell
# 短间隔计划：start_at 设为当前时间附近，interval_seconds = 5
$timerBody = @{
    task_request     = @{ task_type = 'demo_echo'; input = @{ text = 'timer' } }
    interval_seconds = 5
    start_at         = (Get-Date).ToUniversalTime().AddSeconds(1).ToString('yyyy-MM-ddTHH:mm:ssZ')
    enabled          = $true
} | ConvertTo-Json -Depth 4
$timer = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/schedules' `
    -ContentType 'application/json' -Body $timerBody
# 等待若干秒后查询：每条触发记录对应一个新 Task，source = timer
Invoke-RestMethod -Uri ('http://127.0.0.1:8000/api/v1/triggers?schedule_id=' + $timer.schedule_id)
# 停用后不再产生新任务，历史记录保留
Invoke-RestMethod -Method Patch -Uri ('http://127.0.0.1:8000/api/v1/schedules/' + $timer.schedule_id) `
    -ContentType 'application/json' -Body '{"enabled":false}'
```

**人工排查步骤：**

| 现象 | 先查什么 | 处理方式 |
| --- | --- | --- |
| 重复提交同一槽只执行一次 | `GET /api/v1/triggers?schedule_id=...` 的条数与 `duplicate` | 这是设计行为；重复接收只读取原 Task，不重跑 |
| fire 返回 409 | 计划 `enabled` 是否为 false，或同一槽的载荷是否与首次不同 | 先 `PATCH` 启用；载荷冲突需人工核对原记录，不覆盖 |
| fire 返回 422 | `scheduled_for` 是否等于 `start_at + n * interval_seconds`，是否晚于当前时间 | 改用合法历史槽；未来槽不能提前触发 |
| 定时器没有产生任务 | 全局 `AGENTOS_SCHEDULER_ENABLED` 与计划 `enabled` 是否同时为真；日志是否有 `Timer ...` 记录 | 两者都开；确认未使用 `--reload`/多 worker |
| 重启后没有补做停机期间的槽 | 计划的 `next_fire_at` 与 `last_accepted_for` | 本阶段不自动补发；用 fire 显式提交该历史槽 |
| 某条记录是 `CREATED`/`RUNNING` 却没有结果 | `GET /api/v1/tasks/{task_id}` 与 `GET /api/v1/triggers/{trigger_id}` | 提交已落库但执行未完成，保留并人工核对，不要重新创建任务 |
| 处理记录是 `PROCESSING` | `GET /api/v1/processed-items?status=PROCESSING` 的 `task_id` | 占用或结果不确定，不计为已处理、不自动重放；核对原任务后再决定 |
| 处理记录是 `FAILED` | 记录的 `error.code` 与原任务状态 | 保留失败事实并人工核对；新任务遇到同一业务键仍会失败，本阶段没有重置或重试该条目的接口 |
| 接口返回 503 | 响应 `detail`（工作流不可用 / 存储不可用） | 先读原记录确认是否已提交，再重试同一请求；不要换时间槽或换身份重发 |
| 任务为什么等待、跳过或失败 | `GET /api/v1/tasks/{task_id}/events` 的 `event_type` 与 `details` | 审计只解释已提交事实，不补造历史；正文、完整地址和原始异常不在事件里，业务内容查原 Task/处理记录 |

日志至少关联 `schedule_id`、`trigger_id`、`task_id`，Memory 事件另带 `item_sha256`。普通日志不代表业务审计能力；持久化审计从阶段四升级后开始记录，见 [审计查询与审批预览](#审计查询与审批预览p4-04)。

## 数据复用与限制

**运行目录与数据隔离**

- 离线演示默认在 `.runs/phase5/` 下新建会话目录（UTC 时间 + 随机会话标识），
  每个场景各用独立子目录和 `business.sqlite3` / `checkpoints.sqlite3`；指定 `--run-dir`
  时该目录必须尚不存在，拒绝覆盖已有会话。`.runs/` 已被忽略，执行输出不入库。
- 演示不删除开发者的 `data/` 或任何已有数据库，不通过换 scope、随机业务键或删除
  处理记录来制造"可重复演示"——可重复靠的是每次新建独立运行目录。
- 人工演示建议同样使用新目录（见[现场演示与讲述](#现场演示与讲述)的准备步骤），
  否则同一数据集第二次创建会是 `NO_NEW_ITEMS` 而不是失败。

**保留什么、可以复用什么**

- 演示结束后服务地址不再可访问，但本轮数据库、关键 ID（task/thread/approval/
  operation/trigger）和 `result.json` 都保留，可按原配置重新启动后查询与核对。
- 重新运行演示会创建**新会话和新任务**，不要把"创建了新 Task"说成"恢复了原任务"。
- 拒绝或发送失败后，已完成的摘要记录保留，不会自动补发。

**明确限制**

- 业务库与 Checkpoint 是两个独立 SQLite 文件，**没有跨库原子事务**，也不承诺任意外部
  工具的 Exactly-once。发送后 Task 保存失败可能留下 RUNNING Task 与已成功或不确定的
  操作，需联合原 Task、Approval、ToolOperation 与事件核对，**不要重新创建任务来"补发"**。
- 不提供崩溃自动续跑、强制重跑、自动补发、Memory 重置、任务取消或批量修复接口。
  遗留 `CREATED`/`RUNNING`/`EXECUTING`/`PROCESSING` 记录如实保留，需人工核对。
- 没有账号与权限体系：`decision_by` 是调用方声明，不作为访问控制依据；持久化审计
  只追加、不可编辑或删除，但不含防篡改签名。
- 真实 LLM、网络论文抓取、PDF 解析、SMTP、前端控制台均不在交付范围；邮件是 Mock，
  论文是固定离线样例，摘要是模板加显式截断。
- 单服务实例、单 worker、单 SQLite 业务库加独立 Checkpoint 库；启用自动调度时必须
  关闭 `--reload` 并使用单 worker。重启不会补发停机期间错过的历史槽。
- 旧任务缺少审计历史只说明历史不完整，不补造过往事件，也不据此推断没有副作用。


## 测试与代码规范

```powershell
uv sync --locked --dev
uv lock --check
uv run --locked pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
```

需要自动格式化时运行 `uv run --locked ruff format .`。测试覆盖模型、存储、图与 Adapter、Runtime 状态和故障分类、任务/审批/恢复 HTTP 契约、阶段三计划/触发/处理记录 HTTP 契约、阶段四审计时间线/审批预览/scope 查询 HTTP 契约、阶段五稳定性回归、离线演示场景和只读诊断、真实组件端到端执行（含等待、批准、拒绝、重启恢复、重复与并发请求、绑定校验和失败窗口）、真实 APScheduler 定时触发与停用重启、跨任务业务去重与处理竞争、应用重启后的 Task/Checkpoint 读取、lifespan 资源关闭、测试数据隔离及健康检查。失败注入通过依赖覆盖、受控节点或工具替身完成，不向正式 API 添加故障开关。测试只使用临时库，并实际进入 lifespan；不访问开发数据库。自动调度在测试中默认关闭，只有专项用例显式启用。

**CI 覆盖：** GitHub Actions 在 push 和 pull_request 时运行上述安装、测试和演示命令：

| Job | 平台 | 内容 |
| --- | --- | --- |
| `lint` | `ubuntu-latest` | `uv lock --check`、`ruff check`、`ruff format --check`（与平台无关，集中执行一次） |
| `tests` | `ubuntu-latest`、`windows-latest` | 锁定安装、全量 `pytest`、`scripts/demo_phase5.py --scenario all` |

CI 日志会打印实际的 uv 版本、解释器版本、平台和 `agentos.__version__`。唯一按平台跳过的用例是 `tests/test_app_lifespan.py` 中的 Windows 路径比较语义用例（`os.name != "nt"` 时 skip），其余用例两个平台都执行。

## 代码结构

```text
agentos/
  __init__.py
  main.py                 # create_app 应用工厂与 lifespan 装配
  models.py               # 共享模型与请求响应（含 Schedule/Trigger/Memory）
  contracts.py            # 同步接口与异常契约
  api/
    __init__.py
    health.py             # 健康检查路由与响应模型
    tasks.py              # 任务创建/查询/恢复路由与 Runtime 依赖
    audit.py              # 任务审计时间线路由与审计服务依赖
    approvals.py          # 审批查询、决定与发送预览路由
    schedules.py          # 计划创建/查询/启停/手动触发路由
    triggers.py           # 触发记录查询路由
    memory.py             # 处理记录查询路由（含 scope 筛选）
    query.py              # 列表 limit 与审计 after_seq 共享查询参数校验
  core/
    __init__.py
    config.py             # 统一配置（含调度开关与宽限秒数）
    logging.py            # 日志初始化
    paper_identity.py     # 论文标识 identity-v1 规范化规则
  storage/tasks.py        # 按操作管理连接的 Task Repository
  storage/approvals.py    # Approval 持久化与原子决定
  storage/operations.py   # ToolOperation 持久化与原子认领
  storage/schedules.py    # 计划与待确认定时槽持久化（revision CAS）
  storage/triggers.py     # 触发记录与 CREATED Task 的原子提交
  storage/memory.py       # 处理记录唯一约束、原子认领与完成
  triggers/               # 稳定事件身份、请求摘要与统一触发入口
  scheduling/             # 计划服务、时间槽计算与 APScheduler 生命周期
  memory/                 # 业务 Memory 服务、Mock 处理器与固定样例
  workflows/demo.py       # 确定性 echo 图
  workflows/tool.py       # 受控工具图（interrupt/resume）
  workflows/memory.py     # 业务去重批处理图
  workflows/briefing.py   # 冻结简报准备与受控邮件发送图
  audit/                  # 审计事件身份与只读时间线服务
  adapters/langgraph.py   # 同步图执行与恢复适配器
  runtime/service.py      # Task 状态、执行、恢复与查询
  governance/             # 策略、审批业务、稳定绑定与幂等 Mock 工具执行
  demo/                   # 真实 HTTP 演示、独立服务进程与执行证据
  diagnostics/            # 只读查询、审计分页与任务证据核验
scripts/demo_phase5.py    # 阶段五离线演示 CLI（五个场景及 all）
scripts/inspect_task.py   # 原任务只读诊断 CLI（文本或 JSON）
tests/                    # 单元、资源生命周期与真实组件集成测试
docs/00-project-plan.md   # 项目计划书
docs/01-phase1-tasks.md   # 阶段 1 分工、接口与验收矩阵
docs/02-phase2-tasks.md   # 阶段 2 分工、接口与验收矩阵
docs/03-phase3-tasks.md   # 阶段 3 分工、接口与验收矩阵
docs/04-phase4-tasks.md   # 阶段 4 分工、接口与验收矩阵
docs/05-phase5-tasks.md   # 阶段 5 稳定、演示、诊断与交付分工
.github/workflows/ci.yml
.env.example
.gitignore
.python-version
pyproject.toml
uv.lock
README.md
```

当前工程独立构建，不含预建的空业务包；能力以本 README 和已合入代码为准。
