# AgentOS

AgentOS 是围绕现有 Agent 工作流框架补充任务管理、恢复和工具治理等能力的轻量级运行时项目。正式项目定位与阶段安排见 [项目计划书](docs/00-project-plan.md)。

**当前支持真实工作流执行、中断和原线程恢复。** HTTP 可创建、查询 `demo_echo` 和 `demo_tool`；受控工具任务可返回 WAITING_APPROVAL。P2-04 已接入业务存储、治理、LangGraph interrupt/resume 和应用资源装配。审批决定及恢复目前通过业务服务调用，对应 HTTP 接口由 P2-05 实现；Scheduler、Memory/去重、审计存储、论文简报工作流、真实 LLM、邮件和 Dashboard 留待后续阶段。

阶段 2 已实现 P2-01 至 P2-04，交接方式见 [阶段 2 任务书](docs/02-phase2-tasks.md#p2-04-中断恢复实现交接)。服务启动时初始化业务库中的 Task、Approval、ToolOperation，并注册两个工作流；Checkpoint 使用独立数据库。等待任务在重启后仍需显式决定和恢复，不自动执行。客户端不能传入批准状态或新参数绕过绑定校验。

Runtime 采用同步调用，通过 `create_and_run` 执行 `CREATED → RUNNING → SUCCEEDED/FAILED`，通过 `get_task` 只读查询。工作流失败保存安全错误摘要；存储失败直接抛出 `TaskStorageError`，保留最后已提交状态。业务数据库与 Checkpoint 分开保存，两者没有跨库原子事务。重启后可查询旧任务，不自动重跑 CREATED/RUNNING 任务，也不承诺崩溃续跑。分工和交接约定见 [阶段 1 任务书](docs/01-phase1-tasks.md)。

## 审批恢复业务演示（P2-04）

安装开发依赖后，在项目根目录执行以下 PowerShell 命令。该演示实际进入应用 lifespan、调用真实图并保存到配置的两份数据库；不需要另行启动 HTTP 服务。

```powershell
@'
from fastapi.testclient import TestClient
from agentos.main import create_app
from agentos.models import CreateTaskRequest, ApprovalDecisionRequest, ResumeTaskRequest

app = create_app()
with TestClient(app):
    runtime = app.state.runtime
    approvals = app.state.approval_service
    task = runtime.create_and_run(CreateTaskRequest(
        task_type="demo_tool", input={"tool_name": "mock_notify", "text": "hello"}
    ))
    print("waiting:", task.task_id, task.thread_id, task.status)
    approval = approvals.list_approvals(task_id=task.task_id)[0]
    approvals.decide_approval(approval.approval_id, ApprovalDecisionRequest(
        decision="APPROVED", decision_by="owner"
    ))
    finished = runtime.resume_task(task.task_id, ResumeTaskRequest(
        approval_id=approval.approval_id
    ))
    print(finished.model_dump_json(indent=2))
    print("tool calls:", len(app.state.tool_executor.calls))
'@ | uv run --locked python -
```

批准只保存决定；显式恢复后 Task 使用原 task_id/thread_id 完成，工具调用次数为 1。将决定改成 `REJECTED` 并提供 `reason="Owner declined"`，任务安全完成但不执行工具。`mock_echo` 直接允许、`mock_blocked` 直接拒绝。重复恢复已完成任务报 TaskResumeConflictError；P2-05 将该类业务冲突映射为安全 409。

如果任一存储提交失败，请先读取原 Task、Approval、ToolOperation 并核对 Checkpoint，不要重新创建任务来“恢复”。本阶段恢复入口仅接受绑定一致、操作为 PENDING 且 Checkpoint 正处于审批中断的等待任务。遗留 RUNNING、EXECUTING 或业务库与 Checkpoint 不一致的记录需人工核对执行证据，不自动重置状态或重试工具。工具结果已提交但 Checkpoint/Task 保存失败时也不自动续跑；不得据此宣称任意外部工具的 Exactly-once。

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

数据库路径在读取 Settings 时解析为绝对路径，两个文件必须不同。应用启动时自动建目录、初始化两库并将 Runtime 放在 `app.state.runtime`；关闭或启动失败时释放 Checkpointer，关闭后移除 Runtime 引用。Task Repository 每次操作独立打开、关闭连接，Runtime 不持有跨图执行的数据库事务。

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

需要自动格式化时运行 `uv run --locked ruff format .`。测试覆盖模型、存储、图与 Adapter、Runtime 状态和故障分类、任务 HTTP 契约、真实组件端到端执行、应用重启后的 Task/Checkpoint 读取、lifespan 资源关闭、测试数据隔离及健康检查。失败注入通过依赖覆盖完成，不向正式 API 添加故障开关。测试只使用临时库，并实际进入 lifespan；不访问开发数据库。GitHub Actions 在 push 和 pull_request 时运行相同的安装、lint、格式和测试命令。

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
    tasks.py              # 任务创建/查询路由与 Runtime 依赖
  core/
    __init__.py
    config.py             # 统一配置
    logging.py            # 日志初始化
  storage/tasks.py        # 按操作管理连接的 Task Repository
  workflows/demo.py       # 确定性 echo 图
  adapters/langgraph.py   # 同步图执行适配器
  runtime/service.py      # Task 状态、执行与查询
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
