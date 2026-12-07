# AgentOS 阶段 2 任务与分工

本阶段把阶段一的任务执行能力扩展为可暂停、可审批、可恢复的工具调用闭环，并加入基本幂等保护。最终应能演示：任务请求受限工具后等待审批，批准后在原执行上下文继续，拒绝时不执行工具，重复请求不会重复产生副作用。

本任务书供四人小组内部发布，依据 [正式计划书](00-project-plan.md) 的阶段 2 安排，沿用阶段一的目标、分工、实施约定、开发任务、推进顺序、分支要求和验收结构。成员仍使用 A–D 代号，本阶段划分为五项开发任务，不逐个函数或文件分派。具体日期由负责人确定，文中的接口与实现约定作为本阶段默认方案。

## 1 阶段目标与边界

### 当前起点

阶段一已经合入 main：Task 模型、SQLite Repository、同步 Runtime、LangGraph Adapter、文件型 Checkpointer，以及任务创建、查询 API。已有集成测试验证真实执行、持久化读取、资源关闭和异常分类。

### 必须交付

- 工具调用的 `ALLOW`、`CONFIRM`、`DENY` 三类治理决策。
- Approval 的持久化、查询与批准/拒绝入口。
- LangGraph interrupt/resume 与 Task 的 `WAITING_APPROVAL` 状态。
- 使用原 task_id/thread_id 恢复执行，服务重启后仍能处理等待中的审批。
- ToolOperation、稳定 operation_id 与重复执行保护。
- 一套无外网、无模型密钥的 Mock 工具演示，以及对应异常与集成测试。

继续采用单机、单服务实例和请求内同步执行。原有 `demo_echo` 接口行为保持兼容；新增一个最小受控工具工作流，具体 task_type 由 A/C 在启动时统一。工具策略由服务端配置决定，客户端不能传入 `ALLOW` 等字段跳过治理。

### 留到后续阶段

本阶段不引入 Scheduler、Memory/论文去重、完整论文简报、真实 LLM/邮件、Dashboard、后台任务队列或多实例调度。审批按可信的课程演示环境实现，不扩展账号系统；完整审计事件存储与查询留到后续阶段，当前记录审批、操作状态和关联日志。

## 2 四人分工

| 成员 | 本阶段主责 | 任务编号 | 主要交接对象 |
| --- | --- | --- | --- |
| A 项目负责人 | 共享模型与接口、Runtime/Adapter 中断恢复、演示图及整体集成 | P2-01、P2-04 | 向 B/C/D 提供统一契约，与 C 对齐图内治理和恢复校验 |
| B 存储负责人 | Task 扩展、Approval/ToolOperation 持久化、条件更新和唯一约束 | P2-02 | 向 A/C 提供稳定的业务存储，协助 D 验证重启与竞争场景 |
| C 治理负责人 | 三类策略、审批业务规则、稳定操作标识、Mock 工具与幂等保护 | P2-03 | 使用 B 的存储，与 A 打通执行链路，向 D 提供审批业务入口 |
| D 接口与测试负责人 | 审批/恢复 API、真实组件集成测试、README 和阶段演示 | P2-05 | 使用 A/C 的业务入口，组织全员修复联调问题 |

每人负责自己实现的测试；D 负责跨模块验证，不包办全部测试。B 本阶段继续承担业务存储，不提前实现长期主责中的 Scheduler/Memory。A/C 可以结对完成演示图与治理入口，不再拆成独立研究任务。

## 3 共同实施约定

先由 A 组织一次简短对齐，B/C/D 共同确认以下内容，并直接更新本文件或代码类型定义，无需另写接口报告：

1. Task、Approval、ToolOperation 的必要字段、关联关系和状态；新增工作流的请求/结果模型，以及中断/完成两类 Adapter 返回结果。
2. 治理判断、审批记录、工具执行、恢复入口的调用边界；延续同步调用方式，资源由应用 lifespan 统一管理。
3. 同一逻辑工具调用的稳定标识、参数摘要规则，以及提交审批后如何发起恢复。

共享模型和接口优先形成一个小 PR 合入 main，其他成员据此开发。不要各自复制模型，也不要通过改成无约束字典来绕过现有校验。涉及依赖调整时由 A 统一更新 pyproject.toml 和 uv.lock；LangGraph API 用法以当前锁定版本的官方说明和实际测试为准。

### P2-01 已落地的共享契约

共享模型统一从 `agentos/models.py` 导入，Protocol 和异常统一从 `agentos/contracts.py` 导入。所有接口保持同步 `def`，数据库连接和 Checkpointer 的资源归属沿用应用 lifespan。Protocol 只确定交接方式，不表示对应的业务实现已完成。

| 模型 | 字段和约束 |
| --- | --- |
| Task | 新增 WAITING_APPROVAL，等待时 result/error 均为空；保留原 ID、时间和终态约束，不新增必填数据库列 |
| demo_echo | 原 TaskInput/TaskResult 继续使用 `{text}`，原请求和结果 JSON 兼容 |
| demo_tool | DemoToolInput 为 `{tool_name, text}`；DemoToolResult 为 `{tool_name, operation_id, executed, text, reason}`。未执行必须说明 reason；成功结果必须匹配任务类型和输入工具 |
| OperationBinding / ToolCall | 绑定 task_id、thread_id、operation_id、call_key、tool_name、request_digest；ToolCall 另含 `arguments: TaskInput` |
| Approval | 继承完整绑定，另含 approval_id、PENDING/APPROVED/REJECTED、decision_by、reason、decided_at、created_at、updated_at。已决定必须有人员和时间，拒绝必须有原因；PENDING 不得提前写入决定 |
| ToolOperation | 继承完整绑定，另含 PENDING/EXECUTING/SUCCEEDED/FAILED、result、error、started_at、finished_at、created_at、updated_at。认领后必须有开始时间，终态必须有结束时间及匹配的结果或安全错误 |
| WorkflowOutcome | 按 status 区分 WorkflowCompleted（COMPLETED + result）和 WorkflowInterrupted（WAITING_APPROVAL + approval_id + operation_id），中断不携带成功结果 |

上述模型禁止额外字段、采用不可变快照，所有持久化时间要求带时区并转为 UTC。input/result 是明确类型的联合，不是任意字典；task_type 与载荷不匹配时拒绝。工具参数现阶段只包含经过规范化的 text。

新增任务类型固定为 `demo_tool`。工具由客户端选择，策略由服务端映射：`mock_echo → ALLOW`、`mock_notify → CONFIRM`、`mock_blocked → DENY`。不得接受客户端的 decision、approved 或故障开关。P2-01 只声明新任务模型，默认应用仍只注册 demo_echo；demo_tool 图在 P2-04 装配前返回安全 503，且不创建 Task。

**稳定标识与参数摘要：** 以下是 P2-03 需要实现并测试的算法，模型当前校验字段格式，治理层负责计算并与原记录复核。

- 演示图单次逻辑调用固定 `call_key="demo_tool_call"`，不能使用随机值、尝试次数或审批决定；未来同任务多次调用须用不同的固定节点/调用键。
- `operation_id = uuid5(NAMESPACE_URL, f"agentos:v1:operation:{task_id}:{call_key}")`；`approval_id = uuid5(NAMESPACE_URL, f"agentos:v1:approval:{operation_id}")`。使用 UUID 标准小写连字符字符串。标识不包含可修改参数，防止改变参数后生成新 ID 绕过旧绑定。
- `request_digest` 是 `{"tool_name": tool_name, "arguments": {"text": normalized_text}}` 的 SHA-256 小写十六进制。JSON 使用 `sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False`，UTF-8 编码；text 先经 TaskInput 去除首尾空白并校验。不得对原始 HTTP 字节或字典的字符串表示计算摘要。
- 每次节点重入、审批及恢复都复核完整 OperationBinding。相同 operation_id 或同一 `(task_id, call_key)` 对应不同工具/参数/thread 时应报冲突，不能覆盖或生成另一条记录。

**B/C/A/D 的交接入口：**

| 提供方 | Protocol / 方法 | 使用约束 |
| --- | --- | --- |
| B | TaskRepository.create/get/update_state | 沿用预期状态条件写入；result 扩展为 WorkflowResult，JSON 按 Task 的类型验证；兼容旧表和旧记录 |
| B | ApprovalRepository.create_or_get/get/list/decide | approval_id 和 operation_id 分别唯一；create_or_get 仅插入 PENDING，重复则校验不可变绑定并返回已有状态；decide 原子决定一次 |
| B | ToolOperationRepository.create_or_get/get/claim/finish | operation_id 和 `(task_id, call_key)` 分别唯一；claim 原子提交 PENDING → EXECUTING 后才允许调用工具；finish 仅从 EXECUTING 进入终态 |
| C | ApprovalService.list_approvals/get_approval/decide_approval | 查询不执行；决定只保存。相同决定重复提交保留首次人员、原因和时间，相反决定冲突 |
| C | ToolGovernance.evaluate(call) | 返回服务端 GovernanceEvaluation；CONFIRM 在返回 approval_id 前创建/复用审批；不得执行副作用 |
| C | ToolGovernance.execute(call, approval_id=None) | 再查策略与持久化决定，校验绑定；批准或 ALLOW 后取得执行资格；拒绝返回 executed=False；成功复用，执行中/失败不重试 |
| A | WorkflowAdapter.validate_task_type / execute | execute 保留 task_type、input_data、thread_id 三个位置参数，新增必填关键字 task_id；返回 WorkflowOutcome。Runtime 在 CREATED 前调用 validate_task_type |
| A | ResumableWorkflowAdapter.resume(task, approval) | P2-04 实现；校验原线程的真实中断及完整绑定，使用已保存决定恢复，不创建新线程；完成或再次等待均返回 WorkflowOutcome |
| A | TaskRuntime.create_and_run/get_task；ResumableTaskRuntime.resume_task | 创建至完成或等待；查询只读；P2-04 恢复时读取持久化审批并校验 Task/Checkpoint，再进行条件状态转换 |
| D | ApprovalDecisionRequest / ResumeTaskRequest | 决定请求 `{decision: APPROVED或REJECTED, decision_by, reason?}`，拒绝必须有原因；恢复请求仅 `{approval_id}`，不接受修改 input、thread 或批准状态 |

P2-01 已让现有 Adapter 返回 WorkflowCompleted，Runtime 能识别类型化中断并保存等待快照，业务库也能读取两类 input/result；此处只完成契约接入。真实图的 interrupt/resume、审批/操作表、治理实现和新 API 仍分别属于 P2-02 至 P2-05。当前 Runtime 不开放 WAITING_APPROVAL → RUNNING，P2-04 须在完成恢复校验后启用，不能仅添加状态转换就允许恢复。

**错误交接：** TaskNotFoundError/ApprovalNotFoundError 对外 404；Pydantic 请求校验 422；BusinessConflictError 及其 ApprovalConflictError、ToolOperationConflictError、TaskResumeConflictError 对新接口为安全 409；TaskStorageError 对外安全 503。WorkflowConfigurationError 在 CREATED 前传播，创建接口已映射为 `503 Workflow is unavailable`，不保存 WORKFLOW_EXECUTION_FAILED。普通节点异常仍保存 FAILED 和安全摘要。工具执行失败由 C 先保存安全 ToolOperationError，再抛 ToolExecutionError，由 Runtime 保存任务 FAILED；再次遇到已存 FAILED 操作时抛出已记录的安全失败，不再执行工具。保存执行结果失败则抛 TaskStorageError，操作保留 EXECUTING/不确定状态。原 create/get 对 TaskStateConflictError 保留阶段一的 503；P2-04 把恢复竞争中的该异常转为 TaskResumeConflictError，让 D 映射 409。内部缺失 ToolOperation 时禁止重新执行补建，由业务层转为可排查的冲突；不直接暴露数据库或异常细节。

### P2-03 治理实现交接

实现统一从 `agentos.governance` 导入。`ApprovalDecisionService` 实现
`ApprovalService` Protocol；`ToolGovernanceService` 实现 `ToolGovernance` Protocol。
两者构造参数依次为 `approval_repository, operation_repository, task_repository`，
使用 P2-02 的三个真实 Repository，指向同一个业务库。P2-04 在 lifespan
初始化三个表并装配服务；服务不持有连接、不关闭注入资源、不修改 Task 状态。

`build_tool_call(task_id, thread_id, input_data)` 从原 Task 的 `DemoToolInput`
构造固定 `demo_tool_call` 调用。稳定标识和摘要也可分别通过
`operation_id_for`、`approval_id_for`、`request_digest_for` 计算。
治理和审批决定都会核对原 Task 的工具、参数、thread、固定 call_key、ID 和摘要；
不能通过换参数后重算摘要绕过原输入绑定。

供 A 在 P2-04 图节点中接入的调用顺序如下（中断及恢复校验由 A 实现）：

```python
call = build_tool_call(task.task_id, task.thread_id, task.input)
evaluation = governance.evaluate(call)
if evaluation.decision is GovernanceDecision.CONFIRM:
    interrupt(
        {
            "approval_id": str(evaluation.approval_id),
            "operation_id": str(call.operation_id),
        }
    )
result = governance.execute(call, approval_id=evaluation.approval_id)
```

- `evaluate` 是准备入口：创建/复用 PENDING 操作；CONFIRM 另创建/复用审批；
  不调用工具、不认领执行。只允许原任务处于 RUNNING 或 WAITING_APPROVAL。
  在保存审批前发生故障时可能留下 PENDING 操作，重复准备可复用它。
- `execute` 不调用 `evaluate`，不补建缺失操作或审批。必须先准备；
  CONFIRM 必须引用匹配的已持久化决定。中断恢复值不作为授权依据，
  即使其中声称批准，也必须重新读取审批。A 负责在恢复校验后先将 Task
  条件转换为 RUNNING，再继续执行。
- ALLOW/批准：新工具调用只在 Task 为 RUNNING 且原子 claim 提交成功后发生。
  SUCCEEDED 复用 `TaskResult` 并组合成 `DemoToolResult`；EXECUTING 报冲突；
  FAILED 抛出已保存的安全 `ToolExecutionError`，均不重试工具。
  若初次读取 PENDING 后认领竞争失败，则重新读取并复核绑定，按最新状态复用
  成功结果、抛出已保存失败或保留执行中冲突；不会重新认领或重放工具。
- DENY/人工拒绝：返回 `executed=False`，保留原文本及明确原因，不认领操作。
  相应操作保留 PENDING，不伪造“工具已执行成功”的记录；Task 最终结果由 A 保存。
- 工具普通异常/非法结果先持久化安全 FAILED，再抛 `ToolExecutionError`；
  存储异常原样传播为 `TaskStorageError`，不改报普通工具失败。
  认领后结果保存失败保留 EXECUTING，不通过再次执行修复。
- 已有审批而操作缺失时，连重复 `evaluate` 也拒绝补建；跨库和 Checkpoint
  不一致由 A 的恢复入口继续校验。不存在的审批查询/决定抛 `ApprovalNotFoundError`；
  操作缺失或绑定不一致为业务冲突，存储异常仍由 D 映射安全 503。

D 使用 `ApprovalDecisionService.list_approvals/get_approval/decide_approval`。
查询只读；提交决定只保存，重复相同决定保留首次元数据，相反决定冲突，
不会恢复工作流。`MockToolExecutor` 默认供治理服务使用，也可通过构造参数
`tool_executor=` 注入测试工具；其 `calls` 返回线程安全的不可变调用快照，
仅用于验证副作用次数，执行授权仍由 SQLite claim 保证。

本任务提供业务组件及真实存储测试；默认应用尚未装配治理服务或注册 demo_tool 图，
HTTP 审批/恢复接口留给 P2-05，不能把组件可调用视为完整恢复链路已经交付。

### P2-04 中断恢复实现交接

P2-04 已将 demo_tool 图、治理服务和三个业务表接入应用 lifespan；前文 P2-01/P2-03 中“仅注册 demo_echo、尚未装配”的描述为各任务交接时的状态，以本节及当前代码为准。

- `app.state.runtime` 提供 `create_and_run/get_task/resume_task`；`app.state.approval_service` 提供审批查询和决定。两者仅在 lifespan 成功启动后可用，退出时移除引用并关闭共享 Checkpointer。`app.state.tool_executor.calls` 是本次应用运行的 Mock 观察记录，不是授权来源或持久化审计。
- Runtime 构造函数保留原 Repository/Adapter 两个参数；新增关键字 `approval_repository`、`operation_repository`。旧 echo 测试替身可不提供这两个依赖；恢复必须提供。Adapter 新增关键字 `governance`，生产装配后注册 demo_echo 和 demo_tool。
- demo_tool 使用单节点真实 `interrupt`。中断前只有可重复的准备操作；节点重入复用原审批和操作标识。`Command(resume=...)` 的值仅用于唤醒，实际授权重新读取业务库，工具执行仍由治理层的持久化 claim 控制。
- `ResumableWorkflowAdapter.validate_resume(task, approval)` 在 Task 条件更新前读取原线程的公开 StateSnapshot，检查待执行节点、中断负载及完整原任务上下文，不直接查询 Checkpoint 内部表。Runtime 校验等待状态、决定、完整绑定和 PENDING 操作后，执行 WAITING_APPROVAL → RUNNING 的条件更新；成功者才调用 `resume`。Adapter 再复核 Checkpoint，`resume` 的 Task 参数此时必须是已认领的 RUNNING 快照。
- `resume_task(task_id, ResumeTaskRequest(approval_id=...))` 返回已保存的 Task。待决定、重复/终态恢复、竞争、绑定或 Checkpoint 不一致为 TaskResumeConflictError；缺失 Task/Approval 为对应 NotFoundError；数据库故障仍为 TaskStorageError。失败不创建新 Task/thread，不将存储异常保存为普通节点 FAILED。
- 拒绝后恢复正常完成且 `executed=False`；批准后执行一次。原 HTTP 创建接口现可返回等待审批的 201；审批决定和恢复 HTTP 路由继续留给 P2-05。D 使用上述两个 app.state 服务进行可覆盖的依赖注入，不在路由中处理图或数据库。

**跨库故障处理：** Task、审批/操作、Checkpoint 各自提交，不承诺跨库原子事务。等待快照保存失败时保留最后的 RUNNING，工具结果已保存但 Checkpoint 或 Task 终态写入失败时也不自动重放。恢复前两侧不一致应拒绝，保留记录供人工排查。排查时核对原 task_id/thread_id/approval_id/operation_id、操作状态与工具执行证据；EXECUTING 可能未执行、正在执行或执行后未能保存结果，不能仅凭该状态自动重试。当前不提供通用人工重置或补偿接口。

实现遵循 [LangGraph interrupt 官方语义](https://reference.langchain.com/python/langgraph/types/interrupt)（所在节点会重入），并使用当前锁定版本执行真实图、重启、并发和写入故障测试。README 提供可运行的业务服务演示。

### P2-05 接口与联调交接

路由在 `agentos/api/approvals.py` 和 `agentos/api/tasks.py` 中实现，只做参数校验、依赖取用和异常到状态码的映射，不接触图、治理或数据库。

| 接口 | 依赖入口 | 成功响应 |
| --- | --- | --- |
| `GET /api/v1/approvals` | `app.state.approval_service.list_approvals` | 200，`Approval` 数组 |
| `POST /api/v1/approvals/{approval_id}/decision` | `app.state.approval_service.decide_approval` | 200，已保存的 `Approval` |
| `POST /api/v1/tasks/{task_id}/resume` | `app.state.runtime.resume_task` | 200，最新 `Task` |

- 列表接口的查询参数为 `task_id` 和 `status`（内部以 `status_filter` 接收，避免与 `fastapi.status` 冲突）；两个条件同时出现时取交集，都省略时返回全部。响应直接返回 `Approval` 数组，与 `TaskResponse = Task` 的做法一致，不额外包一层。
- 状态码：`TaskNotFoundError`/`ApprovalNotFoundError` → 404；`BusinessConflictError` 及其子类 → 409；`TaskStorageError` → 503；Pydantic 校验 → 422。409/503 的 `detail` 为固定安全文案，不回显异常信息。恢复接口的 404 统一为 `Task or approval not found`，不区分是哪一侧缺失，避免泄露绑定关系。
- 恢复请求体只有 `approval_id`；附加 `approved`、`decision`、`input`、`thread_id`、`status` 等字段会因 `extra="forbid"` 返回 422，不会改变执行权限。提交决定与恢复执行仍是两个独立请求。
- 依赖通过 `Depends(get_runtime)` / `Depends(get_approval_service)` 取用，测试用 `app.dependency_overrides` 替换为 `Mock(spec=...)`，不需要启动真实图即可覆盖路由与状态码。

测试分两层：`tests/test_approval_api.py` 用契约替身覆盖路由、参数校验和状态码；`tests/test_phase2_http_integration.py` 实际进入 lifespan，使用真实图、真实业务库和 Checkpoint 库走 HTTP，覆盖验收矩阵的八类场景，并用 `app.state.tool_executor.calls` 断言工具副作用次数。故障通过工具替身、Repository 方法替换和依赖注入构造，未向正式 API 添加故障开关。

### 任务状态与中断

在现有状态转换中加入：

```text
CREATED -> RUNNING -> SUCCEEDED / FAILED
              |
              v
       WAITING_APPROVAL -> RUNNING -> SUCCEEDED / FAILED
```

创建请求完成一段执行后仍返回 201，Task 可以处于 WAITING_APPROVAL；它表示已保存等待状态，不表示任务结束。此时不能填写成功结果或执行失败错误。中断属于正常执行结果，不能被现有通用异常处理误记为 FAILED。

Task 状态仍由 Runtime 集中管理。恢复必须使用原 task_id 和 thread_id，且只能恢复具有匹配审批记录和有效中断 Checkpoint 的等待任务。终态不能重新执行，不提供通用失败重试、任意节点恢复或进程崩溃自动续跑。

阶段二扩展 task_type 时，客户端未知类型在校验阶段拒绝；服务端类型已声明但图未注册，应在启动或 CREATED 落库前报告配置错误，不能执行到 Adapter 后再把 `Unsupported task type` 归为 WORKFLOW_EXECUTION_FAILED。

### 审批与恢复流程

默认采用“**提交决定与恢复执行分开**”的流程，便于明确审批已保存、恢复是否完成，也便于恢复请求失败后查询处理。

| 接口 | 职责 |
| --- | --- |
| `GET /api/v1/approvals` | 查询审批记录，支持按任务或审批状态筛选 |
| `POST /api/v1/approvals/{approval_id}/decision` | 保存批准或拒绝决定，不直接执行工具 |
| `POST /api/v1/tasks/{task_id}/resume` | 校验已保存决定与执行上下文，恢复原工作流并返回最新 Task |

查询和成功提交决定/恢复返回 200；不存在的记录返回 404，参数非法返回 422，状态不允许或决定冲突返回 409，存储不可用返回安全的 503。原任务创建、查询和健康检查继续可用。

审批记录至少关联 task_id、thread_id、operation_id、工具名称、参数摘要及审批状态。待处理审批只能原子地决定一次；相同决定重复提交返回已有记录，相反决定返回冲突，不覆盖已生效结果。待处理审批不允许恢复；恢复请求只引用已保存的审批，不能信任客户端自报的“已批准”或替换后的工具参数。

恢复前和工具执行前应复核审批与当前操作是否匹配。被拒绝的调用进入明确的拒绝分支，不执行工具，也不简单标记为 CANCELLED。本阶段演示工作流把“拒绝后安全结束”视为正常完成，结果说明未执行及拒绝原因；直接 DENY 的分支同样返回明确的未执行结果。

### 工具幂等与持久化边界

operation_id 和 approval_id 对同一逻辑调用必须稳定，且与任务、工具和参数摘要绑定。节点重新执行时查找已有记录，不能重新生成 ID 来绕过旧操作。幂等针对同一 Task 的逻辑调用；多次创建任务仍不承诺业务去重。

工具执行前必须先取得持久化执行资格：唯一约束和原子条件更新防止重复恢复或并发请求同时执行。已 SUCCEEDED 的操作复用已存结果；EXECUTING 或执行结果不确定的操作不能盲目重放；FAILED 默认返回已记录失败，本阶段不开放自动重试。用 Mock 工具的调用记录或独立计数证明没有重复副作用，不能只检查最终 Task 状态。

LangGraph 中断可能导致所在节点从头执行，因此中断之前不放不可重复的外部副作用。审批复核、操作认领和工具实际执行应有清晰边界。

Approval 和 ToolOperation 放在现有业务数据库，Checkpoint 仍由独立 Checkpointer 管理。业务记录与 Checkpoint 不承诺跨库原子提交：恢复时发现两侧状态不匹配，应明确拒绝执行并保留可排查记录；存储故障不伪装为工作流成功。重启后保留原等待任务和审批，按显式恢复请求继续，不默认重跑遗留 RUNNING/EXECUTING 记录。对结果不确定的执行窗口明确说明人工处理方式，不宣称对任意外部工具提供 Exactly-once 保证。

## 4 开发任务

### P2-01 统一模型与审批恢复接口

- **负责人：A；评审：B、C、D。依赖：阶段一已合并代码。**
- 扩展共享 Task 模型，定义 Approval、ToolOperation 及必要状态，统一新增工作流的输入/结果、中断与完成两类执行结果。
- 明确治理、存储、Adapter 与 Runtime 的交接接口，确定审批记录和参数绑定规则、恢复入口及 HTTP 错误语义。
- 落实 task_type 注册关系的前置校验约定，检查现有模型和接口需要怎样兼容扩展；依赖调整由 A 统一锁定。
- **验收：** 共享模型与接口可供 B/C/D 直接使用，校验测试通过，阶段一模型行为保持兼容；共同约定已在代码类型或本文件中明确。

### P2-02 实现审批与工具操作存储

- **负责人：B；评审：A、C。依赖：P2-01。**
- 扩展现有业务库，保存 Task 等待状态、Approval 和 ToolOperation，提供查询、条件更新和必要唯一约束。
- 保证审批只能有效决定一次，操作执行资格通过原子条件更新取得；同一逻辑调用不能因重试或节点重入产生多份记录。
- 处理旧库初始化兼容、事务和连接管理，保留存储错误语义；Checkpoint 继续由独立 Checkpointer 管理。
- **验收：** 数据关闭重开后可读，关联和参数摘要往返一致；重复审批、重复操作和并发竞争受约束；旧 Task 可继续查询，临时库测试通过。

### P2-03 实现治理审批与幂等工具执行

- **负责人：C；评审：A、B。依赖：P2-01，最终持久化验证依赖 P2-02。**
- 实现 ALLOW/CONFIRM/DENY 策略和审批决定业务，定义稳定的 approval_id、operation_id 与参数摘要规则。
- 实现 Mock 工具及统一治理入口，执行前复核审批、工具参数和操作状态；批准、拒绝、直接允许/拒绝的行为符合共同约定。
- 对已完成操作复用结果，对正在执行、已失败或结果不确定的操作按约定拒绝盲目重放；向 A 交接图内调用方式。
- **验收：** 策略和审批规则测试通过；真实存储下重复或竞争请求不会重复取得执行资格，Mock 调用记录能证明工具未被重复执行。

### P2-04 打通工作流中断与原线程恢复

- **负责人：A；评审：B、C。依赖：P2-01、P2-02、P2-03。**
- 扩展 Runtime 和 Adapter，接入真实 interrupt/resume，完成受控工具演示图，并在应用 lifespan 中装配资源。
- 正常区分完成、中断和失败，保存 WAITING_APPROVAL；根据已持久化的审批决定，使用原 task_id/thread_id 恢复，拒绝时进入安全结束分支。
- 校验等待状态、审批关联和 Checkpoint，拒绝冲突恢复；重启后不默认重跑遗留任务，保留跨库不一致和存储失败的明确边界。
- **验收：** 真实图与存储跑通等待、批准恢复、拒绝和重启恢复；不新建执行线程，不重复副作用，异常分类及资源关闭测试通过。

### P2-05 完成 API 与阶段联调交付

- **负责人：D；评审：A，B/C 参与集成测试评审。依赖：P2-01，真实联调依赖 P2-02 至 P2-04。**
- 实现审批查询、提交决定和任务恢复 API，使用业务入口与统一响应模型，完成 200/201/404/409/422/503 等约定行为。
- 组织真实组件集成测试，覆盖下方验收矩阵；故障通过测试替身、节点或依赖注入构造，不增加正式 API 故障开关。
- 更新 README 的运行配置、审批/恢复命令、演示步骤及限制，协助 A 完成集成；各成员修复自己模块的问题。
- **验收：** 新环境可按 README 演示完整闭环，全量测试、Ruff 与 CI 通过；阶段一能力回归通过，无需额外过程报告。

## 5 开发顺序与排期

按以下交付顺序推进，具体起止日期由负责人统一发布，不为每个函数设置独立排期。

| 推进阶段 | 主要工作 | 可检查结果 |
| --- | --- | --- |
| 契约对齐 | A 组织完成 P2-01，全员确认关键字段、状态和交接方式 | 共享模型及接口先合入 main，其他任务有共同基线 |
| 并行实现 | B 开发存储，C 开发治理和 Mock 工具；A/D 按契约编写恢复及 API 测试 | 各模块能独立测试，依赖未就绪时使用契约一致的替身 |
| 首条闭环 | 接入真实存储与治理，完成 P2-04，并由 D 接上 API | CONFIRM → 等待 → 批准 → 原线程恢复可运行 |
| 异常与交付 | 全员补齐拒绝、重启、重复/并发及故障场景，D 完成 P2-05 | 验收矩阵通过，README 可复现，PR 完成评审与 CI |

完成一个可运行闭环后再完善演示，不要求各模块一次写全才开始联调。P2-03/P2-05 可以提前按契约实现和测试，但须在依赖合并后完成真实联调，不能以全量 Mock 作为最终交付。

## 6 分支与 PR 要求

| 成员 | 任务 | 开发分支 | 主要评审人 |
| --- | --- | --- | --- |
| A | P2-01 模型与接口 | `feature/p2-01-a-contract` | B/C/D 参与确认，至少一人批准 |
| B | P2-02 业务存储 | `feature/p2-02-b-storage` | A、C |
| C | P2-03 治理与幂等 | `feature/p2-03-c-governance` | A、B |
| A | P2-04 中断与恢复 | `feature/p2-04-a-runtime` | B、C |
| D | P2-05 API 与联调 | `feature/p2-05-d-api-tests` | A，B/C 参与测试评审 |

各成员先确认工作区干净，从最新 main 新建对应任务分支，不直接向 main 推送业务改动，也不共用任务分支。以 B 为例：

```powershell
git switch main
git pull --ff-only origin main
git switch -c feature/p2-02-b-storage
git push -u origin feature/p2-02-b-storage
```

依赖 PR 合并后，在干净的当前任务分支执行 `git fetch origin` 和 `git merge origin/main`，处理冲突并重跑受影响检查。每个任务可以分批提交小 PR，不必凑成一个大 PR；提交信息和 PR 标题包含任务编号，目标分支为 main。

PR 说明实现范围、依赖 PR、接口或配置变更、实际检查结果和限制；未完成时使用 Draft，准备好后指定评审人。至少一名非作者批准、依赖已合并、评审意见已处理且 CI 通过后，由 A 执行 Squash merge。A 自己的代码同样需要其他成员评审；合并后删除远程任务分支，新任务重新建分支。

请求评审前执行第 8 节的统一检查命令，并检查暂存内容。数据库、密钥和虚拟环境不入库；不为本阶段另建过程报告或验收签字材料。

## 7 验收用例

| 场景 | 验收结果 |
| --- | --- |
| ALLOW 与 DENY | ALLOW 执行 Mock 工具并保存结果；DENY 不调用工具，返回明确拒绝结果 |
| CONFIRM 与批准 | 创建可查询审批，Task 为 WAITING_APPROVAL；批准后仍未执行工具，显式恢复后在原 thread 完成 |
| 人工拒绝 | 决定持久化，恢复进入拒绝分支，工具调用次数为零，Task 正常结束并说明未执行 |
| 重启后恢复 | 关闭并重建应用后，原 Task、审批及 Checkpoint 可读；使用原 ID 恢复，不新建 Task/thread |
| 重复与并发请求 | 相同决定可重复读取，冲突决定被拒绝；重复/并发恢复不重复执行同一 operation |
| 审批绑定校验 | 错误任务、未决定审批、已结束任务、参数摘要不匹配或伪造批准字段不能触发工具 |
| 失败与不确定窗口 | 节点失败、工具失败、数据库错误和跨库状态不一致有明确结果；保留已存状态，不盲目重放或误报成功 |
| 原能力回归 | demo_echo、已有 API、资源释放与原测试继续通过；新字段/表能兼容阶段一已有任务库 |

集成测试必须实际进入 lifespan，使用临时业务库和 Checkpoint 库。成功与审批恢复链路使用真实图和真实存储；故障通过受控节点、工具替身或依赖注入构造，不向正式 API 添加 `force_fail` 等测试开关。

## 8 完成标准与演示

阶段结束前，安装与以下检查必须实际执行并通过：

```powershell
uv sync --locked --dev
uv lock --check
uv run --locked pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
```

验收演示按“创建受控任务 → 查询等待状态与审批 → 批准 → 使用原任务恢复 → 查询结果”展开，再展示拒绝、重启恢复和重复请求场景。D 更新 README 的命令、当前能力和限制，A 组织统一验证；阶段完成以可运行代码和通过的测试为准，不以本任务书编写完成代替功能完成。
