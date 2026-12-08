# AgentOS

AgentOS 是围绕现有 Agent 工作流框架补充任务管理、恢复和工具治理等能力的轻量级运行时项目。正式项目定位与阶段安排见 [项目计划书](docs/00-project-plan.md)。

**当前支持真实工作流执行、中断、原线程恢复和业务去重。** HTTP 可创建、查询 `demo_echo`、`demo_tool` 和 `demo_memory`；受控工具任务可返回 WAITING_APPROVAL，并可通过审批查询、提交决定和任务恢复接口走完闭环。阶段三已实现 Scheduler 和 Memory 业务组件，阶段三管理/查询 API 留给 P3-04；审计存储、论文简报工作流、真实 LLM、邮件和 Dashboard 继续后置。

阶段 2 已实现 P2-01 至 P2-05，交接方式见 [阶段 2 任务书](docs/02-phase2-tasks.md#p2-04-中断恢复实现交接)。Task、Approval、ToolOperation 与阶段三业务表共用业务库；Checkpoint 使用独立数据库。等待任务在重启后仍需显式决定和恢复，不自动执行。客户端不能传入批准状态或新参数绕过绑定校验。

Runtime 采用同步调用，通过 `create_and_run` 执行 `CREATED → RUNNING → SUCCEEDED/FAILED`，通过 `get_task` 只读查询。工作流失败保存安全错误摘要；存储失败直接抛出 `TaskStorageError`，保留最后已提交状态。业务数据库与 Checkpoint 分开保存，两者没有跨库原子事务。重启后可查询旧任务，不自动重跑 CREATED/RUNNING 任务，也不承诺崩溃续跑。分工和交接约定见 [阶段 1 任务书](docs/01-phase1-tasks.md)。

阶段三已完成 P3-01 触发入口、P3-02 计划/调度及 P3-03 业务 Memory，详见 [阶段三任务书](docs/03-phase3-tasks.md)。同一 schedule_id/计划槽的 timer 和 manual 事件共用身份；触发记录与 CREATED Task 原子落库，只有首次接收者启动。Memory 在不同任务、不同计划和重启后共享 `(papers,item_key)` 去重集合，记录可读规范身份、规则版本、原处理任务和状态。应用 lifespan 已装配相关服务与 demo_memory 图，新增 HTTP 管理/查询接口由 P3-04 提供。自动调度默认关闭；启用时使用单 worker、关闭 reload。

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

在 P3-04 提供处理记录 HTTP 查询前，可从项目目录只读查询同一业务库：

```powershell
uv run --locked python -c "from agentos.core.config import Settings; from agentos.storage import SQLiteMemoryRepository; r=SQLiteMemoryRepository(Settings().task_database_path); print(*[x.model_dump_json() for x in r.list()],sep='\n')"
```

该查询不建表或执行任务，配置须与运行中的服务一致。应用内部的
`app.state.memory_service.list_items(item_key=None, status=None, limit=50)` 为 D 的接入入口。

整批论文标识在共享请求模型中提前校验，任务创建和计划模板采用同一标准。
任一论文的 DOI、URL 查询编码或规范键长度非法，或者 URL 含用户名/密码，
直接任务请求返回 422，整批均不落库、不调用处理器。即使同时提供合法 DOI，
也不能绕过 URL 校验。Memory 日志用事件、当前任务、已知原认领任务和标识摘要解释
处理、重复、占用、失败及存储不确定性，不记录原始 URL 查询串或处理器错误详情。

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
| `POST /api/v1/tasks/{task_id}/resume` | 200，返回最新 Task | 404 任务或审批不存在；409 状态不允许、绑定或 Checkpoint 不一致；422 非法请求体；503 存储不可用 |

恢复接口只接受 `{"approval_id": ...}`。待处理审批、终态任务、他人审批、参数摘要不匹配都不能触发工具执行；请求体里附加 `approved`、`decision`、`input`、`thread_id` 等字段会被校验拒绝（422），不会改变执行权限。提交决定与恢复执行是分开的两步，便于在恢复失败后先查询再处理。

**限制：** 业务记录与 Checkpoint 分开提交，不承诺跨库原子事务，也不承诺任意外部工具的 Exactly-once。如果任一存储提交失败，请先读取原 Task、Approval、ToolOperation 并核对 Checkpoint，不要重新创建任务来“恢复”。恢复入口仅接受绑定一致、操作为 PENDING 且 Checkpoint 正处于审批中断的等待任务。遗留 RUNNING、EXECUTING 或业务库与 Checkpoint 不一致的记录需人工核对执行证据，不自动重置状态或重试工具。工具结果已提交但 Checkpoint/Task 保存失败时也不自动续跑。本阶段审批按可信的课程演示环境实现，没有账号与权限体系，完整审计事件存储留到后续阶段。

## 环境与安装

使用 Python **3.12** 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)；本项目通过 `.python-version` 与 `requires-python` 统一使用 3.12 系列。以下命令均在项目根目录执行，无需手动激活虚拟环境。

```powershell
uv python install 3.12
uv sync --locked --dev
```

`uv.lock` 锁定依赖，提交仓库；`.venv` 是本地环境，不提交。开发依赖包含 pytest、httpx 和 Ruff。运行依赖包含 FastAPI、Uvicorn、Pydantic、Pydantic Settings，以及阶段 1 使用的 LangGraph 和 SQLite Checkpointer；仅安装依赖不代表已接入业务能力。

本机验证使用 Python 3.12.15、uv 0.13.1。此 Windows 环境中，`uv python install 3.12` 下载了解释器，但创建 minor-version 快捷链接时提示 `Missing expected target directory`；随后 `uv sync --locked --dev` 能找到实际解释器并成功安装，测试与服务启动均通过。如遇相同提示，先执行同步命令确认实际解释器是否可用；若同步仍失败，可自行安装 Python 3.12 后重试。该提示属于本机安装环境限制。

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
| `AGENTOS_TASK_DATABASE_PATH` | `data/tasks.sqlite3` | Task 业务数据库 |
| `AGENTOS_CHECKPOINT_DATABASE_PATH` | `data/checkpoints.sqlite3` | LangGraph Checkpoint 数据库 |

配置从当前工作目录的 `.env` 读取，进程环境变量优先。`.env` 不提交，示例文件不包含密钥。基础日志输出到标准错误；普通日志不代表业务审计能力。

数据库路径在读取 Settings 时解析为绝对路径，两个文件必须不同。应用启动时自动建目录、初始化业务库的 Task/Approval/ToolOperation 三张表和 Checkpoint 库，并将 Runtime 与审批服务放在 `app.state`；关闭或启动失败时释放 Checkpointer，关闭后移除相关引用。Task Repository 每次操作独立打开、关闭连接，Runtime 不持有跨图执行的数据库事务。

## 启动 API

```powershell
uv run --locked uvicorn agentos.main:create_app --factory --reload --host 127.0.0.1 --port 8000
```

访问健康检查：<http://127.0.0.1:8000/api/v1/health>。默认配置返回：

```json
{"status":"ok","app_name":"AgentOS","environment":"development"}
```

该接口仅表示 API 进程存活，不表示尚未实现的 AgentOS 模块已就绪。交互式 API 文档位于 <http://127.0.0.1:8000/docs>。`--reload` 用于本地开发。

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

多次 POST 会创建多个独立任务，本阶段不提供业务去重或创建幂等保证。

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

**限制：** 本阶段只保证已提交的 Task 和 Checkpoint 可重新读取，不提供崩溃自动续跑。进程中断留下的 CREATED/RUNNING 记录会保留，不会自动重试。Task 与 Checkpoint 使用独立 SQLite 文件，不保证跨库原子提交。

## 测试与代码规范

```powershell
uv run --locked pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
```

需要自动格式化时运行 `uv run --locked ruff format .`。测试覆盖模型、存储、图与 Adapter、Runtime 状态和故障分类、任务 HTTP 契约、审批与恢复 HTTP 契约、真实组件端到端执行（含等待、批准、拒绝、重启恢复、重复与并发请求、绑定校验和失败窗口）、应用重启后的 Task/Checkpoint 读取、lifespan 资源关闭、测试数据隔离及健康检查。失败注入通过依赖覆盖、受控节点或工具替身完成，不向正式 API 添加故障开关。测试只使用临时库，并实际进入 lifespan；不访问开发数据库。GitHub Actions 在 push 和 pull_request 时运行相同的安装、lint、格式和测试命令。

## 代码结构

```text
agentos/
  __init__.py
  main.py                 # create_app 应用工厂
  models.py               # 阶段 1 共享模型与请求响应
  contracts.py            # 同步接口与异常契约
  api/
    __init__.py
    health.py             # 健康检查路由与响应模型
    tasks.py              # 任务创建/查询/恢复路由与 Runtime 依赖
    approvals.py          # 审批查询与决定路由与审批服务依赖
  core/
    __init__.py
    config.py             # 统一配置
    logging.py            # 日志初始化
  storage/tasks.py        # 按操作管理连接的 Task Repository
  storage/approvals.py    # Approval 持久化与原子决定
  storage/operations.py   # ToolOperation 持久化与原子认领
  workflows/demo.py       # 确定性 echo 图
  workflows/tool.py       # 受控工具图（interrupt/resume）
  adapters/langgraph.py   # 同步图执行与恢复适配器
  runtime/service.py      # Task 状态、执行、恢复与查询
  governance/             # 策略、审批业务、稳定绑定与幂等 Mock 工具执行
tests/                    # 单元、资源生命周期与真实组件集成测试
docs/00-project-plan.md   # 项目计划书
docs/01-phase1-tasks.md   # 阶段 1 分工、接口与验收矩阵
.github/workflows/ci.yml
.env.example
.gitignore
.python-version
pyproject.toml
uv.lock
README.md
```

当前工程独立构建，没有预建后续业务空包。后续依照正式计划书逐阶段添加能力和依赖。
