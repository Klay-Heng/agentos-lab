# AgentOS 阶段 3 任务与分工

本阶段完成 Scheduler 与业务 Memory：定时器通过统一触发入口创建 Task，同一计划触发不会重复创建任务；不同 Task 遇到已处理业务对象时能够识别并跳过。阶段成果应能通过离线演示说明“为什么创建了这项任务、为什么没有重复创建、哪些内容已处理或被跳过”。

本任务书供四人小组内部发布，依据 [项目计划书](00-project-plan.md) 的阶段 3 安排，沿用 [阶段二任务书](02-phase2-tasks.md) 的八节结构。开发任务固定为四项，A–D 各负责一项；每项包含相应实现、测试和交接，不再按单个函数拆分任务。

## 1 阶段目标与边界

### 当前起点

阶段二已合入 main，基线提交为 `7f4329e`。已有 Task、Approval、ToolOperation 业务存储，独立 Checkpointer，真实图中断与原线程恢复，以及创建、查询、审批和恢复 HTTP 接口。现有全量测试为 430 项，包含执行后保存失败不重放的回归用例。

### 必须交付

- APScheduler 3.x 定时触发，支持持久化计划、启用/停用和重启后装载。
- 统一 Trigger Event 与持久化触发记录，同一计划时间槽只关联一个 Task。
- 定时和手动触发使用同一业务入口，经 Runtime 执行，不直接调用图或工具。
- 业务对象规范化、持久化处理记录和跨 Task 去重，使用数据库唯一约束及原子认领。
- 一个最小 `demo_memory` 离线工作流，展示重复论文数据的处理、跳过与状态查询。
- 计划、触发及处理记录的最小 API、真实组件集成测试和 README 演示。

继续采用单机、单服务实例和 SQLite。新增业务表放在原业务库，Checkpoint 保持独立。定时回调在调度器工作线程中同步调用业务服务，HTTP 使用现有同步路由方式；不引入可靠后台队列，也不把 APScheduler 当作工作流执行器。

### 留到后续阶段

完整论文收集、筛选、简报和邮件审批链路、完整审计事件存储属于阶段四；真实模型、网络数据源、SMTP 和前端继续后置。本阶段 Memory 是业务处理记录，不建设向量库或长期对话记忆。暂不实现多实例协调、分布式锁、任意失败自动重试、历史任务自动续跑、通用 cron 管理或复杂计划编辑。

## 2 四人分工

| 成员 | 本阶段主责 | 任务编号 | 主要交接对象 |
| --- | --- | --- | --- |
| A 项目负责人 | 共享契约、Trigger 去重与原子建任务、Runtime 接入及总体集成 | P3-01 | 向 B/C/D 提供模型和接口，保证触发入口与原执行链路一致 |
| B 调度负责人 | 计划持久化、APScheduler、时间槽与生命周期管理 | P3-02 | 使用 A 的触发入口，向 D 提供计划管理与手动触发服务 |
| C Memory 负责人 | 业务标识规范化、处理记录与原子认领、最小 Memory 演示图 | P3-03 | 与 A 对齐任务类型及存储边界，向 D 提供处理记录查询 |
| D 接口与测试负责人 | 阶段三 API、真实组件联调、故障验证和 README 演示 | P3-04 | 使用 A/B/C 的服务，组织各模块负责人修复联调问题 |

每人负责自己模块的测试；D 负责跨模块验收，不包办单元测试或全部缺陷修复。B/C 本阶段分别主责 Scheduler 与 Memory，涉及共同模型时先与 A 对齐，不各自定义另一套结构。

## 3 共同实施约定

### 契约先行与模块边界

A 在 P3-01 内先提交一批共享模型和同步 Protocol，其他三人确认后即可并行开发，不另拆第五项任务。共享请求/响应、状态和异常仍放在明确的公共模块，禁止用任意字典绕过校验。具体命名可在实现中由 A 收敛，并同步本节。

| 实体或入口 | 本阶段默认约定 |
| --- | --- |
| Schedule | schedule_id、任务请求模板、interval_seconds、start_at、enabled、时间字段及必要的调度进度；创建后任务模板、基准时间和间隔保持不变，仅允许启用/停用 |
| TriggerEvent / TriggerRecord | trigger_id、schedule_id、scheduled_for、触发来源、请求摘要、关联 task_id 和接收时间；同一时间槽的首次来源作为记录保留 |
| TriggerService.submit(event) | 首次接收原子保存触发记录及 CREATED Task，提交后交给 Runtime；重复接收返回原记录和最新 Task，不再次执行 |
| ScheduleService | create/list/get/set_enabled/fire；APScheduler 与 HTTP 共用 fire/submit 链路，路由不操作调度器对象或数据库 |
| ProcessedItem | scope、item_key、规范化标识及标识版本、处理状态、首次认领 task_id、结果或安全错误、时间字段；只有 PROCESSED 表示已处理完成 |
| MemoryService | 规范化输入、原子认领、读取已有状态、完成或失败记录、列表查询；不操作 Task 生命周期或 Checkpoint 内部表 |
| demo_memory | 输入为有界的论文样例数组，输出处理和跳过摘要；A/C 先冻结字段、数量上限、结果统计及错误语义，扩展 Task 的明确类型联合 |

所有时间必须带时区并规范化为 UTC。业务状态变化有完整校验，额外请求字段仍拒绝。保留 demo_echo、demo_tool、审批与恢复的既有请求/响应；新增 task_type 在图未注册时必须提前拒绝，不能保存成普通执行失败。

### P3-01 已落地的交接契约

共享模型位于 `agentos/models.py`，同步 Protocol 与异常位于 `agentos/contracts.py`。P3-01 已实现 TriggerSubmissionService 和 SQLiteTriggerRepository，并在 lifespan 中通过 `app.state.trigger_service` 装配；退出时移除引用。P3-02 已补齐下述 Schedule 实现；Memory 实现及 HTTP 接口仍分别属于 P3-03、P3-04。

| 使用方 | 直接使用的模型或方法 | 已确定的约定 |
| --- | --- | --- |
| B/D | CreateScheduleRequest / Schedule | 字段名为 task_request、interval_seconds、start_at、enabled；间隔为严格整数 1–31536000 秒，时间带时区转 UTC，enabled 默认 false。Schedule 另含 schedule_id、revision、last_accepted_for、next_fire_at 和创建/更新时间 |
| B | ScheduleRepository / ScheduleService | create/list/get/set_enabled；存储 update_progress 使用 expected_revision 条件更新并递增 revision，保持模板/间隔/基准时间不变。时间槽由 Schedule.is_slot 用整数微秒计算，不使用浮点舍入 |
| B/D | SetScheduleEnabledRequest / FireScheduleRequest | 前者只含严格布尔 enabled，后者只含 scheduled_for。B 的 ScheduleService.fire 负责检查计划存在、启用、时间槽及未来时间；source 由服务端 timer/manual 参数决定，不来自 HTTP 请求体 |
| B | TriggerEvent | schedule_id、scheduled_for、source、task_request；由计划服务读取原模板后构造，不接受客户端 trigger_id/task_id 或授权字段。P3-01 的内部入口不查尚未实现的 Schedule 表，不代替 B 的计划校验 |
| B/D | TriggerSubmissionService.submit(event) | 返回 TriggerResponse(trigger_id, duplicate, task)。duplicate=false 对应首次接收，HTTP 201；true 对应重复读取，HTTP 200。HTTP 路由由 D 实现 |
| D | get_trigger / list_triggers | 查询原触发记录，后者支持 schedule_id、task_id 取交集，limit 为严格整数 1–100，默认 50，按 received_at/trigger_id 升序。记录保留首次 source、received_at、任务请求及摘要 |
| A/B | Runtime.prepare_task / run_created | 前者检查图注册并分配未落库的 CREATED 快照；后者仅供内部执行已保存的 CREATED Task，以条件更新取得资格。重复事件不能调用 run_created，未提供通用重试 HTTP 接口 |
| C | PaperInput / DemoMemoryInput | 每篇包含必填 title，可选 abstract、doi、HTTP(S) url；文本沿用 1–2000 字符校验。items 为不可变元组，JSON 使用数组，长度 1–100 |
| C/D | MemoryItemOutcome / DemoMemoryResult | 每项含 item_key、PROCESSED/DUPLICATE/BUSY、原认领 task_id、result。BUSY 不含结果，前两者含 TaskResult；批结果的 processed/duplicates/busy 必须与各项状态计数一致 |
| C | ProcessedItem / MemoryRepository / MemoryService | scope 固定 papers，identity_version=1，保留 identity_kind、normalized_identity 和原 task_id。claim 返回 MemoryClaim(record, acquired)，finish 同时检查 PROCESSING 与原 task_id；process 返回上述单项结果，既有失败抛安全 ItemProcessingFailedError |

Memory 的 PROCESSING 无结果/错误，PROCESSED 必须有结果及有效 processed_at，FAILED 仅保存 ItemProcessingError。C 实现时需维护该状态约束，不将 BUSY 或失败计作已处理重复。触发、计划和 Memory 的具体实现不必继承 Protocol，但须满足签名及异常语义。

**稳定触发规则：** `trigger_id_for(schedule_id, scheduled_for)` 使用 UUID5/NAMESPACE_URL，名称为 `agentos:v1:trigger:{schedule_id}:{UTC槽文本}`，UTC 文本固定微秒精度。`trigger_digest(event)` 对 schedule_id、同格式 scheduled_for 和 task_request 的规范 JSON 计算 SHA-256；使用 sort_keys、UTF-8、ensure_ascii=False、紧凑分隔符及 allow_nan=False。source 与实际接收时间不参与计算。同一身份载荷变化抛 TriggerConflictError；存储及关联记录损坏抛 TaskStorageError，未找到触发记录抛 TriggerNotFoundError。

触发记录与 Task 在原业务库内同一事务提交，包含两个事件唯一约束、Task 关联唯一约束及该事务连接的外键检查。接收已提交但确认丢失时，重入可能返回 CREATED；该响应是读取事实，不会自动执行。demo_memory 已进入明确类型联合及 Adapter 载荷契约，P3-03 已装配默认图；显式缺少 Memory 依赖或图注册时仍提前抛 WorkflowConfigurationError，触发和 Task 均不落库。APScheduler 已锁定为 3.11.3，P3-02 已实现调度开关、线程及资源生命周期。

新增 ScheduleConflictError/MemoryConflictError/TriggerConflictError 属于 BusinessConflictError（409）；ScheduleSlotError 表示时间槽非法（422），缺失计划/触发为各自 NotFoundError（404），存储及配置失败为安全 503。B/C 应在实际实现后补充规范化规则和构造参数，D 按此处契约接入，不在路由中拼图或写数据库。

### P3-02 已落地的调度交接

`app.state.schedule_service` 提供 create/list/get/set_enabled/fire；构造参数为计划 Repository、TriggerService，可注入 clock 与 validate_task_type。自动调度由 `AGENTOS_SCHEDULER_ENABLED` 控制，默认 false；开启后提供 `app.state.scheduler`，`AGENTOS_SCHEDULER_MISFIRE_GRACE_SECONDS` 默认 60，范围 1–86400。HTTP 继续只调用业务服务。

SQLiteScheduleRepository 在业务库中保存 schedules 和 pending_timer_slots。后者每个计划最多保留一个已尝试、待确认的定时槽：执行 TriggerService 前持久化，接收及进度确认后按原槽条件清除。下一回调先查询该槽的原 trigger_id；已接收只补记进度，不执行原 CREATED/RUNNING Task；确认不存在则记录未接收并跳过，不补发历史事件。查询或进度保存失败时保留待确认槽，不推进新槽。该协调状态跨应用重启保留，不是任务重试队列。

自动恢复使用内部 list_enabled 读取全部启用计划，不受 HTTP 列表 limit 限制。启停通知和回调移除 job 时在调度锁内重新读取数据库最新状态，防止旧通知覆盖新设置。关闭时先标记停止并释放调度锁，再等待正在运行的回调，最后释放 Checkpointer，避免等待回调期间持锁。

### P3-03 已落地的 Memory 交接

- 纯规范化规则集中在 `agentos.core.paper_identity`，不依赖共享模型或存储；
  `PaperInput` 在共享请求校验中复用它，Memory 的 normalize_paper 也调用同一入口。
  整批论文在创建任务/计划模板之前完成标识校验。非法 DOI、非法 UTF-8 URL 查询、
  超长规范键及带用户名/密码的 URL 均拒绝；即使 DOI 优先，仍检查提供的 URL。
  直接创建任务的非法批次返回 422，不创建 Task、不认领条目、不调用处理器。
- `agentos.memory.normalize_paper(PaperInput)` 返回不可变标识：`kind`、
  `normalized_identity` 和 `item_key`；scope 固定 `papers`，identity_version 固定 1。
  `item_key` 是 `kind:normalized_identity`，上限沿用共享模型的 4096 字符。
- DOI 优先：去首尾空白，去大小写不敏感的 `doi:` 前缀或
  `http(s)://[dx.]doi.org/` 解析器前缀，解析器 URL 只取路径并解码一次，
  忽略其查询和片段，再统一小写。要求 `10.` 后 4–9 位数字、`/` 及非空无空白后缀。
  首尾空白清理后，在 URL 解析前及路径解码后拒绝 DOI 控制字符，避免 CR/LF/TAB
  被 URL 解析器静默删除后误命中另一标识，也拒绝百分号编码的控制字符。
  已提供但非法的 DOI 不静默回退为另一种身份，不调用外网验证。
- 无 DOI 时使用 URL。沿用 AnyHttpUrl 对协议、IDNA 主机和默认端口的规范化，
  删除片段；仅删除大小写不敏感的 `utm_source`、`utm_medium`、`utm_campaign`、
  `utm_term`、`utm_content`、`gclid`、`fbclid` 查询参数。保留 HTTP/HTTPS 差异、
  非默认端口、路径大小写与末尾斜杠，以及其他查询参数的重复、顺序和空值。
  查询按 UTF-8 严格解码后重新编码，不将非法字节替换成相同字符而误合并身份。
  URL 用户信息不进入业务记录；Memory 观察日志记录事件、当前 task_id、已知的原认领
  owner_task_id 与 item_key 的 SHA-256，不输出原 URL、路径、查询串或处理器错误详情。
  用于业务去重和查询的规范标识仍保留在记录中。
- 无 DOI/URL 时，对 title、abstract 做 Unicode NFC 和连续空白折叠，保留大小写；
  缺失 abstract 规范为 `""`。固定对象 `{"title": ..., "abstract": ...}` 使用
  sort_keys、ensure_ascii=False、紧凑分隔符及 allow_nan=False 的 JSON，
  按 UTF-8 计算 SHA-256。content 的 normalized_identity 为该摘要，DOI/URL 则保留
  可读规范值；解释时结合 identity_kind/version 与原 Task 论文输入。
  不做跨标识种类的实体合并、模糊标题匹配或查询参数重排。

存储实现 `agentos.storage.SQLiteMemoryRepository(database_path)` 的
initialize/claim/get/finish/list 满足 MemoryRepository Protocol；与 Task 共用业务库。
`(scope,item_key)` 为主键，claim 在 `BEGIN IMMEDIATE` 内插入并提交 PROCESSING，
只有新插入者 acquired=true；任何已有记录（包括原认领者再次进入）均不再授予资格。
首次 task_id、规范标识和版本不可变；finish 在同一事务内检查 PROCESSING、原 task_id，
并以两者为条件写入结果。外键与新认领前检查保证原任务存在。
get 未找到返回 None；缺失/错属/已终结的 finish 抛 MemoryConflictError；
损坏记录、缺表和连接/提交失败包装为 TaskStorageError。列表按 created_at/item_key
升序，item_key 与 status 取交集，limit 为严格整数 1–100，默认 50。

业务入口为 `agentos.memory.PaperMemoryService(repository, processor=...)`，
默认处理器 `MockPaperProcessor` 只返回论文标题，`calls` 提供线程安全调用快照。
process 返回 PROCESSED、DUPLICATE 或 BUSY，task_id 始终指向原认领者；
遇到已存 FAILED 抛其安全 ItemProcessingFailedError，不重试。
普通处理异常或非法输出先保存安全 FAILED 再抛出业务失败；存储异常保持原分类。
结果保存失败不重做处理；重入读取实际已提交状态：PROCESSING 为 BUSY，
PROCESSED 为 DUPLICATE，确认丢失也不重放。服务不修改 Task 或 Checkpoint。
日志事件覆盖 CLAIMED、PROCESSED、DUPLICATE、BUSY、FAILED、PREVIOUS_FAILURE 和
STORAGE_UNCERTAIN；前三类记录认领/完成/复用事实，BUSY 和失败分别说明跳过原因。
存储异常仅记录不确定性并原样传播，不把失败的提交日志伪报为处理成功。

`build_demo_memory_graph(checkpointer, memory)` 是真实 StateGraph，逐项调用 MemoryService，
失败即停止当前批次，之前已提交的对象保留。Adapter 的可选 `memory=` 参数控制图注册；
默认应用 lifespan 初始化 processed_items，并提供 `app.state.memory_service` 和
`app.state.paper_processor`，关闭时移除引用。D 使用 memory_service.list_items 接入
`GET /api/v1/processed-items`；本任务不提前增加阶段三 HTTP 路由。

`agentos.memory.samples.demo_memory_input()` 提供 7 条固定样例，包含等价 DOI、等价 URL、
等价内容及不同内容。空库首次运行统计为 processed=4/duplicates=3/busy=0；
新 Task 再运行全部 7 条重复。去重也跨计划和重启生效；BUSY 计为占用/不确定，
不计已处理重复，批次可正常返回含 BUSY 的摘要，需人工核对原记录而非自动重试。

### P3-04 已落地的接口与验收交接

计划管理、手动触发、触发记录及处理记录接口已接入真实应用，路由仅校验参数和映射
异常，查询不执行工作流。fire 首次接收返回 201，重复读取返回 200，OpenAPI 同时声明
两种 TriggerResponse；响应仍需检查 Task 状态。列表参数 limit 为 1–100 的十进制整数，
默认 50，组合筛选取交集。具体命令、配置、重启与人工核对步骤见 README。

真实 HTTP 验收覆盖运行中启停、启用计划重启重建、触发竞争、跨任务 Memory 去重、
BUSY/FAILED 只读查询、提交确认丢失，以及业务处理完成后 Checkpoint/Task 保存失败。
同一业务键的 FAILED 不会因创建新任务而重试；本阶段没有重置记录或强制重跑接口。

### 触发去重与任务创建

两种去重解决不同问题：Trigger 去重防止同一计划触发重复创建 Task；Memory 去重防止不同 Task 重复处理同一业务对象。ToolOperation 继续负责同一任务内的工具副作用保护，不能相互替代。

1. 定时事件身份由服务端根据 `schedule_id + scheduled_for` 稳定生成；scheduled_for 是固定基准时间及间隔计算出的计划槽，不能直接使用回调实际执行时的当前时间。同一槽的定时、手动和重复提交必须使用同一身份。
2. 业务库对 trigger_id 和 `(schedule_id, scheduled_for)` 建立唯一约束。请求摘要绑定计划槽及任务模板，实际接收时间和 timer/manual 来源不参与摘要；同一身份载荷不一致返回冲突，不覆盖原记录。
3. **触发记录与其 CREATED Task 必须在同一个业务库事务中提交。** A 提供对应原子存储方法，并在提交后通过 Runtime 执行该已创建任务；不能先记触发再单独调用会新建 Task 的 create_and_run，也不能在事务中等待图执行。
4. 首次提交者才允许启动任务，并以 CREATED → RUNNING 条件更新取得资格。重复提交只查询原 Task，即使其为 CREATED、RUNNING、WAITING_APPROVAL 或 FAILED，也不能因此重跑、自动恢复或生成新 task_id/thread_id。
5. 提交成功但返回失败时，调用方用原事件身份查询/重入，返回已保存关系。事务失败不得留下只有触发或只有任务的半条记录。提交后进程崩溃可能留下 CREATED，本阶段保留并明确提示人工核对，不承诺每个接收事件最终都会执行成功。

原 `POST /tasks` 保持现有语义，多次调用仍会创建多个任务；触发幂等通过独立入口提供。定时触发 demo_tool 后若进入 WAITING_APPROVAL，仍需原审批/恢复接口继续，下一次调度不能充当审批或恢复。

### 计划、时区与服务生命周期

默认只做固定间隔计划：interval_seconds 为正整数，start_at 为固定 UTC 基准时间，具体数值边界由共享模型明确。计划和调度进度保存在业务库，APScheduler 使用内存 JobStore，由持久化计划重建 job，不另引入一套持久化 job 数据源。依赖采用 `APScheduler>=3,<4`，由 A 统一更新并锁定实际版本；B 按 [3.x 官方文档](https://apscheduler.readthedocs.io/en/3.x/userguide.html) 实现并实际验证。

- 新增全局自动调度开关，默认关闭；单个计划 enabled 默认 false。全局关闭时仍可管理计划和显式手动触发，自动计时仅在全局及计划均启用时运行。手动触发停用计划返回 409，不隐式启用计划。
- 同一计划不并发执行回调，明确配置 max_instances、coalesce 和 misfire_grace_time。运行期间积压默认合并为最新到期槽，错过或跳过的槽记录原因；这些调度选项不代替业务库唯一约束。
- 重启或重新启用时跳过停机/停用期间的旧槽，从固定基准计算下一未来槽，不自动补发历史任务；历史槽可由用户显式手动触发。B 必须用可注入时间测试边界，不在恢复时重设 start_at。
- 数据库接收结果不确定时，保留原槽身份先协调查询，不能换时间生成新事件。只有确认关联记录已提交，才能把相应槽记为已接收；停机跳过的槽与接收成功应有不同记录或日志含义。
- job 使用稳定标识，启动、重新装载及启停不得生成重复 job。应用先装配 Runtime 和存储，再启动调度；关闭时先停止调度、等待正在执行的回调结束，再关闭 Checkpointer。启动失败同样释放已取得的资源。
- README 的自动调度演示采用单 worker，关闭 reload；测试默认关闭自动调度，只有专项测试显式启用。不得在模块导入时启动线程或在异步事件循环中直接执行阻塞回调。

### 业务 Memory 与处理记录

新增 demo_memory 使用固定离线论文样例，演示跨批次和跨任务去重。该图只做规范化与确定性的 Mock 处理，不调用受限外部工具；完整论文简报与发送前审批仍属于阶段四。

- 标识选择顺序为 DOI、规范化 URL、规范化内容的 SHA-256。C 实现可复用规范化函数并冻结规则：DOI 去除约定前缀、首尾空白并统一大小写；URL 规范化协议/主机、片段和明确列举的跟踪参数，保留有业务含义的查询参数及路径；内容哈希使用约定的标题/摘要字段、Unicode 和空白规范化及固定 JSON 编码。不得用随机值、数组位置、抓取时间或 Python hash() 作为业务标识。
- 样例至少包含等价 DOI、等价 URL、内容哈希回退和不同内容。保存可解释的规范化标识及规则版本，不仅保存不可读哈希。本阶段按选出的规范主键去重，不承诺 DOI 缺失与存在等不同标识之间的自动实体合并，不实现标题模糊匹配。
- 去重范围由服务端固定为论文业务 scope，跨 task_id、schedule_id 生效。数据库以 `(scope, item_key)` 唯一约束和原子认领防止并发同时处理；不能只做“查到不存在，再开始处理”。
- 处理记录采用 PROCESSING → PROCESSED/FAILED。新调用只有成功认领后才开始 Mock 处理；PROCESSED 返回已有记录并统计为重复，PROCESSING 表示被占用或不确定，不能伪报为已处理或抢占重跑。FAILED 保留安全原因，本阶段不自动重试。
- 只有业务处理完成且结果提交成功才标为 PROCESSED。Mock 处理失败使当前 Task 保存安全 FAILED；此前已成功提交的对象保留，后续批次跳过它们。遇到既有 FAILED 记录须明确报告不能自动重试；遇到 PROCESSING 须明确报告占用/不确定，不计入“已处理重复”数量。
- 结果保存失败保留最后状态，按 TaskStorageError 传播，不把未完成内容记成成功。重启后可查询记录，不清空去重集合、不默认重放 PROCESSING。此次去重记录表示 Mock 业务处理完成，不表示邮件已发送；阶段四再定义完整业务的完成位置。

### API 与错误语义

| 接口 | 职责与默认响应 |
| --- | --- |
| `POST /api/v1/schedules` | 创建并保存计划，201；请求使用任务模板、间隔、基准时间及 enabled，不接收 job 对象或服务端 ID |
| `GET /api/v1/schedules`、`GET /api/v1/schedules/{schedule_id}` | 查询计划及启用状态，200 |
| `PATCH /api/v1/schedules/{schedule_id}` | 仅接受 enabled，保存启停设置，200；不删除历史触发和处理记录 |
| `POST /api/v1/schedules/{schedule_id}/fire` | 请求只含 scheduled_for，服务端读取原任务模板并生成事件；首次接收 201，重复接收 200 |
| `GET /api/v1/triggers` | 按 schedule_id、task_id 筛选触发记录，200，能定位原 Task |
| `GET /api/v1/processed-items` | 按业务标识或处理状态筛选记录，200，能解释处理、重复和占用结果 |

fire 的 scheduled_for 必须属于该计划的合法槽且不晚于当前时间，时区先规范化。触发响应包含原 trigger_id、是否重复及最新 Task，不以 HTTP 201/200 代替 Task 的执行状态；等待审批仍是合法结果。普通 POST /tasks 也可创建 demo_memory，以证明 Memory 去重独立于触发去重。

列表查询使用明确响应模型、稳定顺序及有界 limit，先不做复杂分页。缺失记录 404，非法参数 422，停用计划、载荷/状态冲突 409，持久化或工作流配置不可用为安全 503。新增冲突异常由 BusinessConflictError 体系表达，不改变原接口兼容行为；调度回调捕获并记录同一异常分类，不能因某次失败永久停止其他计划。日志至少关联 schedule_id、trigger_id、task_id，以及适用的 item_key，记录创建、重复、跳过、失败和不确定状态；完整审计库仍留到阶段四。

## 4 开发任务

### P3-01 统一契约并实现触发去重与 Runtime 接入

- **负责人：A；评审：B、C，D 确认 HTTP 契约。依赖：阶段二 main。**
- 与 B/C/D 对齐本节模型、状态及响应，优先交付共享契约；统一新增 task_type 的校验和依赖锁定。
- 实现 TriggerService、触发记录存储、稳定事件身份和请求摘要；将触发与 CREATED Task 放入同一业务库事务，支持重复读取和冲突拒绝。
- 扩展 Runtime 内部执行入口，执行已创建 Task，保留原 ID、状态机、异常与中断行为；不把该入口开放为任意旧任务重跑 API。
- 配合 B/C 装配新服务，检查资源顺序和旧库兼容，完成触发关联日志与本模块测试。
- **验收：** 重复和竞争事件最多关联一个 Task，只有首次接收者能启动；插入、提交、返回及执行前后故障不产生孤立关系或重复执行；原有创建/审批/恢复保持兼容。

### P3-02 实现计划管理与定时调度

- **负责人：B；评审：A、D。依赖：P3-01 的共享契约与触发入口。**
- 实现 Schedule 持久化和管理服务，支持固定间隔、创建、查询、启停及显式手动触发；计划模板保持不可变。
- 接入 APScheduler 3.x，统一 UTC 和固定时间槽，落实并发限制、积压合并、重启跳过旧槽及稳定 job 标识。
- 定时与手动路径共用 TriggerService；处理确认丢失和调度进度保存失败，不能重建不同身份来绕过旧事件。
- 在 lifespan 中控制调度开关、启动及停止，测试启停、重建和后台异常不影响原服务；向 D 交接业务方法及配置。
- **验收：** 真实调度器能产生关联 Task；可控时钟测试证明时间槽稳定，重复回调和重启不产生重复任务；应用关闭后无遗留 job/线程或访问已关闭 Checkpointer 的回调。

### P3-03 实现业务 Memory 与最小去重工作流

- **负责人：C；评审：A、B。依赖：P3-01 的共享契约；可先独立验证规范化与存储。**
- 实现 DOI/URL/内容标识规范化及解释字段，提供固定样例和规则测试；不依赖外网数据源。
- 实现 ProcessedItem 存储和 MemoryService，落实唯一约束、原子认领、处理状态、结果保存与失败边界，支持按标识/状态查询。
- 完成真实 demo_memory 图与任务输入/结果校验，由 Runtime 执行；同批、跨 Task、跨计划及重启后都使用同一业务去重集合。
- 提供独立 Mock 处理记录或计数，证明被判重复或占用的对象未再次进入处理；处理节点重入也复用原认领关系，不随机换键。
- **验收：** 规范等价标识正确命中，真实存储下竞争只有一个处理者；失败和未完成记录不被计作已处理，结果提交失败不盲目重放；旧任务和治理接口回归通过。

### P3-04 完成 API 与阶段联调交付

- **负责人：D；评审：A，B/C 参与对应集成测试评审。依赖：P3-01 的 HTTP 契约，真实联调依赖 P3-01 至 P3-03。**
- 实现第 3 节的计划、手动触发、触发记录和处理记录接口，仅调用业务服务，验证参数、筛选及 200/201/404/409/422/503 语义。
- 组织真实调度器、图、两类数据库与 HTTP 的集成验证，覆盖第 7 节矩阵，检查工具及业务处理的独立计数。
- 补齐触发/业务记录提交失败和跨库不确定窗口的 HTTP 回归，故障恢复后重复请求也不能重复执行；不添加正式 API 故障开关。
- 更新 README 的新增配置、单实例启动、手动/定时演示、重启及人工排查方式；与各负责人完成缺陷修复，不另建过程报告。
- **验收：** 新环境按 README 能重复演示定时创建、触发防重、跨任务业务去重及原审批恢复；全量测试、Ruff 和 CI 通过。

## 5 开发顺序与排期

具体日期由负责人统一安排，按下面顺序交付，不再拆分更多开发任务。

| 推进阶段 | 主要工作 | 可检查结果 |
| --- | --- | --- |
| 契约基线 | A 在 P3-01 内先交付模型和接口，B/C/D 确认字段和失败语义 | 其他成员可直接导入共享契约，无需等待整项 P3-01 完成 |
| 并行实现 | A 打通触发与既有 demo_echo；B 开发调度；C 开发 Memory/图；D 编写接口契约测试 | 各模块独立通过测试，B 的首次定时任务不依赖 Memory 图 |
| 联通场景 | 合入依赖，定时及手动触发 demo_memory，保留定时触发 demo_tool 的审批路径 | 同一事件只建一次 Task，不同时间槽的新任务跳过已处理对象 |
| 故障与交付 | D 组织验收矩阵，全员处理本模块缺陷并完善 README | 重启、竞争和确认丢失均有可解释结果，CI 与演示通过 |

使用契约替身可以提前开发，但最终成功链路必须接入真实组件，不能以全部 Mock Repository 或直接调用服务代替 HTTP 与调度集成验证。

## 6 分支与 PR 要求

| 成员 | 任务 | 开发分支 | 主要评审人 |
| --- | --- | --- | --- |
| A | P3-01 契约与触发入口 | `feature/p3-01-a-trigger-runtime` | B、C，D 确认接口 |
| B | P3-02 定时调度 | `feature/p3-02-b-scheduler` | A、D |
| C | P3-03 业务 Memory | `feature/p3-03-c-memory` | A、B |
| D | P3-04 API 与阶段交付 | `feature/p3-04-d-api-tests` | A，B/C 参与测试评审 |

各成员在干净工作区从最新 main 新建自己的分支，不直接向 main 推送业务改动，不共用开发分支。以 B 为例：

```powershell
git switch main
git pull --ff-only origin main
git switch -c feature/p3-02-b-scheduler
git push -u origin feature/p3-02-b-scheduler
```

依赖合并后，在干净的任务分支执行 `git fetch origin` 和 `git merge origin/main`，解决冲突后重跑受影响检查。每项可以分批提交小 PR，A 的契约首批仍计入 P3-01；标题和提交信息包含任务编号，PR 目标为 main。

PR 写明实现范围、依赖、接口/配置/依赖版本变更、实际测试结果和限制。未接入依赖或验证未完成时标为 Draft；准备好后指定评审人。评审除正确性外，还需检查职责边界、重复处理证据、故障可解释性及是否对项目目标有价值。至少一名非作者批准、依赖已合并、意见已处理且 CI 通过后，由 A 执行 Squash merge；A 自己的实现同样需要评审，负责人另有明确指示时按指示执行。

请求评审前完成第 8 节检查并核对暂存内容。数据库、密钥、虚拟环境、测试临时文件不入库。合并后删除任务分支，下一个任务重新建分支。

## 7 验收用例

| 场景 | 验收结果 |
| --- | --- |
| 真实定时触发 | 启用全局调度及计划后，真实 APScheduler 经统一入口创建 Task，可按 trigger_id 定位原任务 |
| 同槽重复与竞争 | 手动/定时重复或并发提交同一槽，只保存一条触发关系和一个 Task；任务执行次数为一，相同身份不同载荷被拒绝 |
| 不同时间槽 | 同一计划两个合法槽各建一个 Task；Memory 仍能跨任务命中已处理对象，不把触发去重误当业务去重 |
| 提交失败及确认丢失 | 触发与 Task 原子提交，无孤立记录；已提交但返回失败后重入读取原关系，故障移除后也不重复执行 |
| 计划启停及重启 | 停用后不创建新任务；同一基准时间与间隔重建 job 不重复；默认跳过停机旧槽，保留触发和处理记录 |
| 标识规范化 | DOI 前缀/大小写/空白、约定的 URL 等价形式和内容哈希回退符合固定规则；不同业务内容不误合并 |
| 同批及跨任务去重 | 样例批次内部及跨批次重复只处理一次，查询可解释规范键及原处理任务，独立计数与结果摘要一致 |
| 处理竞争与未完成状态 | 真实库唯一约束和原子认领只有一个赢家；PROCESSING 不伪报已处理，FAILED 不自动重试，结果保存失败不重复产生处理效果 |
| 业务处理与任务失败 | 处理中途失败不把失败对象标为 PROCESSED；此前成功记录可读并被下一任务跳过，存储故障不伪装成普通业务失败 |
| 资源及回归 | 调度停止后不访问关闭的资源；阶段二旧库可初始化、旧 API 兼容、定时 demo_tool 仍通过原审批恢复且不重复工具副作用 |

集成测试必须进入 lifespan、使用临时业务库和 Checkpoint 库。大多数时间规则由可注入时钟确定性验证；另保留有界等待的真实计时触发测试，使用事件同步与明确超时，不用长时间 sleep 碰运气。副作用由独立 Mock 调用记录或计数证明；故障通过 SQLite 触发器、连接/依赖替换等测试手段构造。

## 8 完成标准与演示

阶段交付前实际执行以下命令，并在 PR 写明结果：

```powershell
uv sync --locked --dev
uv lock --check
uv run --locked pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
```

演示先在自动调度关闭时创建已启用的计划，显式提交同一合法历史槽两次，展示相同 trigger_id/task_id 和一次执行；再提交下一槽或直接创建新的 demo_memory Task，展示业务对象被跳过。随后启用真实定时器，展示自动创建及查询，停用并重启验证记录保留和无历史重放，最后回归 demo_tool 的批准/拒绝路径。

D 更新 README 的完整命令、配置、时间槽示例和失败排查步骤；A 组织统一验证。完成标准是可运行、可重复演示且具备失败证据的系统，不以编写任务书或增加模块目录代替功能完成。
