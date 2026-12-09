# AgentOS 阶段 4 任务与分工

本阶段用“每日网络安全论文简报 Agent”串联已有 Runtime、Scheduler、Memory、治理和审批恢复能力，并补齐可查询的持久化审计。交付后，应能离线演示从计划触发、论文筛选与去重、生成简报、等待审批，到原线程恢复、Mock 发送和审计追踪的完整过程。

本任务书供四人小组内部发布，依据 [项目计划书](00-project-plan.md) 的阶段 4 安排，沿用 [阶段三任务书](03-phase3-tasks.md) 的八节结构。开发任务仍为四项，A–D 各负责一项，每项包含实现、测试和交接，不再按单个函数拆分。

## 1 阶段目标与边界

### 当前起点

阶段三 P3-01 至 P3-04 已合入 main，基线提交为 `18f3742`，全量测试为 732 项。已有真实图执行、原线程审批恢复、ToolOperation 幂等保护、计划与触发管理、业务 Memory，以及对应 HTTP 查询接口。自动调度默认关闭，按单实例、单 worker 运行。

当前 `demo_memory` 的处理器只返回论文标题；其 PROCESSED 表示 Mock 处理完成。当前普通日志还不是持久化审计库，`demo_tool` 的审批恢复校验也只支持原演示图。这些是本阶段需要扩展的起点，不能直接作为完整简报能力的交付证据。

### 必须交付

- 新增 `paper_briefing` 任务类型，使用固定 Mock 数据源和确定性的筛选、摘要、简报生成逻辑，无需密钥、网络或模型服务。
- 复用阶段三的论文身份规则、原子认领和跨任务去重；明确摘要完成、简报生成和发送结果各自的含义。
- 新增有明确收件人、主题和正文的 Mock 邮件工具，经统一治理，在默认策略下等待人工审批。
- 审批通过或拒绝后，以原 task_id/thread_id 恢复；恢复使用审批绑定的原简报，不重新收集或改写待发送内容。
- 持久化任务、业务处理、工具策略、审批和工具执行关键事件，提供按任务查询审计时间线的 API。
- 完成真实组件端到端测试和 README 离线演示，能说明“为什么处理、为什么跳过、谁批准、是否执行、哪里失败”。

继续采用 SQLite 业务库和独立 Checkpoint 库。Runtime、治理和存储保持通用，论文业务放在独立的应用/工作流模块，不把论文筛选规则写进 Runtime 或 HTTP 路由。

### 留到后续阶段

真实论文抓取、PDF 解析、LLM、SMTP 和前端不列入本阶段必交；核心闭环验收后，负责人再决定是否安排增强。暂不增加任务取消、可靠队列、多实例协调、自动重试、历史任务自动续跑、邮件补发或 Memory 重置接口，也不承诺任意外部副作用的 Exactly-once。系统整理、展示材料和最终环境复验继续属于阶段五。

## 2 四人分工

| 成员 | 本阶段主责 | 任务编号 | 主要交接对象 |
| --- | --- | --- | --- |
| A 项目负责人 | 共享契约、审计存储基础、Task/Trigger 审计及总体装配 | P4-01 | 向 B/C/D 提供模型、审计事务入口和 API 契约，统筹跨模块边界 |
| B 论文处理负责人 | Mock 数据源、筛选摘要、业务 Memory 扩展与简报生成 | P4-02 | 向 C 提供确定性的准备简报服务，向 D 提供固定样例和预期结果 |
| C 治理与工作流负责人 | Mock 邮件、发送治理、完整简报图和审批恢复扩展 | P4-03 | 使用 A/B 的契约和服务，向 D 交接真实审批及发送闭环 |
| D 审计接口与测试负责人 | 审计查询 API、系统验收、故障验证和 README 演示 | P4-04 | 使用 A 的审计查询及 B/C 的业务服务，组织集成问题修复 |

每人负责本模块测试和审计接入。A 不代写所有事件调用，D 不包办全部测试；B 负责 Memory 的处理事实，C 负责治理、审批和邮件操作事实，D 负责验证它们可在同一 Task 下关联。

## 3 共同实施约定

### 契约先行与实现范围

A 在 P4-01 内先提交共享模型、同步 Protocol 和错误语义，其他成员确认后并行开发，不另拆第五项任务。下表是本阶段默认契约；具体字段和数值上限由首批契约冻结，落地后在本节补充交接，不让成员各自猜测。

| 实体或入口 | 本阶段默认约定 |
| --- | --- |
| PaperBriefingInput | 有界的服务端 Mock 数据集标识、筛选规则参数和收件人；不接受任意抓取 URL、客户端审批状态、operation_id 或策略决策 |
| PaperSummary / PreparedBriefing | 类型化的论文标识、标题、确定性摘要，以及简报主题、正文和统计；正文与单篇摘要分别设置边界，不沿用旧 TaskResult 的 2000 字符限制拼接后静默截断 |
| PaperBriefingResult | 明确区分 MOCK_SENT、REJECTED、NO_NEW_ITEMS；包含筛选、处理、重复和 BUSY 数量，适用时关联 approval_id/operation_id。MOCK_SENT 仅表示 Mock 工具成功，不表示真实邮件送达 |
| BriefingService.prepare | 读取固定样例、筛选、规范化、调用 Memory 并整理新论文摘要；返回准备结果，不发送、不审批、不更新 Task 生命周期 |
| MockMailArguments / MockMailResult | 发送参数为类型化的收件人、主题、正文；执行结果为类型化 Mock 回执。参数摘要绑定全部发送字段，不用一个任意 text 字段代替正式邮件契约 |
| ApprovalPreview | 关联原 approval_id、operation_id、request_digest 及冻结的类型化发送参数，让审批人能在决定前查看具体收件人和内容；预览不授予执行权限 |
| AuditEvent | event_id、稳定 event_key、event_type、task_id、thread_id、适用的 trigger_id/schedule_id/approval_id/operation_id、事件时间、actor、受限的结构化详情；查询另带数据库递增序号 seq |
| AuditRepository / AuditService | 事务内追加、幂等校验和只读查询；相同 event_key 与相同内容复用，相同键但绑定/内容改变拒绝，不能覆盖原事件 |

仍使用 frozen、extra-forbid、明确输入/结果联合、严格整数和 UTC 时间。新增 task_type 未注册或依赖不完整时，在 CREATED 落库前以配置错误拒绝。旧 `demo_echo`、`demo_tool`、`demo_memory` 请求、结果及已有审批恢复保持兼容。

### 论文筛选、摘要与业务完成位置

固定样例至少包含网络安全相关与无关论文、等价 DOI/URL、无外部标识的内容哈希回退，以及全部重复和无筛选命中场景。采用可复现的关键词/分类规则，明确匹配字段、大小写、排序及数量上限；摘要由输入内容和固定模板生成，不调用外网，也不把标题原样返回宣称为摘要。超出摘要长度时采用明确、可测试的截取规则；不得静默丢掉待审批正文。

沿用现有 DOI/URL/内容身份规则及 identity_version，不重新发明论文键。为避免阶段三“只处理标题”的旧记录阻止真实简报处理，新工作流使用独立处理 scope `paper_briefing:v1`，原 `papers` scope 保持旧语义。该 scope 表示固定筛选/摘要处理版本；同一版本跨任务、计划和重启共享，不按 task_id 随机建 scope。将来改变处理语义需显式升级版本，不覆盖旧记录。

B 扩展现有 Memory 模型、Protocol 和存储的 scope 与类型化结果，使新 scope 保存 PaperSummary，旧 scope 继续保存 TaskResult；两者不能串用。`GET /processed-items` 增加可选 scope 筛选，默认仍为 `papers`，保留旧接口行为。复用原子认领和终结机制，不再复制一套防重表。新旧 scope 即使使用相同 item_key，也不应互相压制。

1. 筛选后按稳定顺序去重；一篇规范论文在本次简报中最多出现一次。只有原子认领成功者执行摘要处理，摘要结果提交后才为 PROCESSED。
2. 本任务新处理成功的摘要进入简报。其他任务已处理的记录计作 DUPLICATE，不再次摘要、不再次加入新简报；当前任务重入时，可复用自己已提交的摘要恢复同一准备结果，不能把它误当作另一任务处理后全部清空。
3. PROCESSING 计为 BUSY，跳过且不认领；FAILED 保持安全失败且不自动重试。BUSY 与已处理重复分别统计，不能把未完成记录宣称为已完成。
4. 没有可发送的新摘要时，不创建发送审批、不调用邮件工具，以 NO_NEW_ITEMS 结束，并用统计说明是无匹配、全重复还是含 BUSY。存在部分新摘要与 BUSY 时可生成包含新摘要的简报，结果必须保留未处理数量，不宣称整批全部处理完成。
5. **PROCESSED 的完成位置是“摘要结果已保存”，不是“邮件已发送”。** 审批拒绝、后续发送失败或跨库保存失败都不回滚摘要记录；后续新任务也不会自动补发这些论文。本阶段不提供可靠投递或补发保证，排查时联合查看原 Task、Approval、ToolOperation 与审计记录。

### 简报图、邮件治理与原线程恢复

完整图至少分离“收集/筛选与准备简报”和“请求发送”节点。进入发送节点前，已准备的收件人、主题、正文、论文键和处理统计应保存在图状态中；中断节点重入时不得再次抓取数据、重新摘要或变更待发送正文。

- 新邮件工具使用独立工具名 `mock_send_mail`，默认服务端策略为 CONFIRM。旧演示工具的 ALLOW/CONFIRM/DENY 继续回归；客户端不能通过任务输入改成 ALLOW 或自行指定批准状态。
- 同一 Task 的逻辑发送使用固定 call_key，例如 `briefing_send`。沿用已有 operation_id/approval_id 生成规则，规范请求摘要覆盖工具名、收件人、主题和完整正文；新参数联合和结果联合由 A/C 一起冻结。
- Governance 持久化并复用操作和审批，图再 interrupt。Mock 发送前必须校验持久化决定和完整绑定，并原子取得 EXECUTING；不在 interrupt 前执行发送副作用。
- 新邮件 ToolOperation 同时保存不可变的类型化参数快照，创建时验证其摘要，供审批预览与恢复复核使用。旧操作允许没有该新增快照，旧恢复逻辑继续兼容；新邮件缺快照或快照与摘要不符必须拒绝，不能只展示一个哈希让审批人盲目批准。
- 提交审批决定只保存决定，不自动执行。恢复仍走原 API，Runtime 通过 WAITING_APPROVAL → RUNNING 条件更新取得资格，使用原 task_id/thread_id 和原 Checkpoint。
- 当前 Adapter 将恢复校验写死为 demo_tool 的节点与状态。C 需增加按任务类型的明确恢复校验：通过公开 snapshot API 校验本图预期节点、中断、原输入、冻结简报及发送绑定；不能仅把 task_type 放宽后跳过正文或 Checkpoint 校验，也不能解析 Checkpointer 内部表。
- 批准后仅执行一次逻辑发送并保存回执；拒绝后进入安全结束分支，Task 可为 SUCCEEDED，但结果必须为 REJECTED、executed=false，Mock 调用次数为零。没有新摘要时不进入审批分支。
- SUCCEEDED 的 ToolOperation 复用已存回执；EXECUTING 表示不确定，FAILED 保留失败，均不重发。不能通过换 operation_id、新 Task 或审计补记来声称同一邮件被可靠补发。

Mock 邮件执行器提供线程安全的独立调用快照，能断言实际接收到的收件人、主题、正文及调用次数；它不访问 SMTP，也不以日志行数量充当发送次数。

### 持久化审计与故障边界

审计表与 Task、Trigger、Approval、ToolOperation、ProcessedItem 共用业务库，Checkpoint 继续独立。事件只追加，不提供编辑、删除或任意客户端写入接口；本阶段不实现防篡改签名或企业审计合规能力。

| 事件范围 | 至少覆盖的事实 | 接入责任 |
| --- | --- | --- |
| Task 与触发 | task_created、task_started、workflow_interrupted、workflow_resumed、task_succeeded/task_failed、trigger_accepted | A；普通创建和 Trigger 原子建任务都不能漏掉 task_created |
| 论文处理 | item_claimed、item_processed、item_failed、duplicate_item_skipped、item_busy、briefing_prepared、briefing_skipped | B；重复/占用记录关联当前观察任务和原 owner_task_id |
| 治理与审批 | tool_policy_allowed/confirmation_required/denied、approval_requested、approval_approved/rejected | C；保留已保存的操作者与决定，不信任客户端提供的授权结论 |
| 工具执行 | tool_operation_started、tool_operation_succeeded/failed、tool_operation_reused | C；成功事件仅在回执已提交时出现 |

关键规则如下：

- **同一业务库内，状态变更与对应事实事件在同一事务提交。** A 提供可复用的 connection 级追加方法，不自行 commit；B/C 在各自 Repository 事务中接入。Task/Trigger 原子创建也必须包含创建事件，不能先提交状态再单独调用独立连接“尽力记日志”。
- 创建/等待/开始/终结等事实事件使用稳定 event_key，并对键建立唯一约束。首次执行与审批后恢复是不同转换，不能都仅以 `task_id + RUNNING` 为键；使用明确转换原因及 approval_id 等稳定业务身份。时间戳、随机重试值不作为幂等身份。
- 策略判断、重复观察和简报准备等没有状态写入的事件，通过显式业务入口追加；同一任务、对象、逻辑步骤的节点重入复用同一身份，不重复堆积事件。新的任务观察同一论文时应有自己的事件，不能只归到原处理任务。
- 工具调用前的 EXECUTING 与 started 事件先提交，之后释放事务再调用工具；结果与 succeeded/failed 再以同一事务提交。审计写入失败传播安全 TaskStorageError，不吞掉后继续副作用，不为修补审计重跑工具。
- SQLite 事务不跨图执行、Mock 处理或邮件调用持锁；业务库提交与 Checkpoint 之间仍不原子。结果保存失败时只展示已提交状态，不伪造成功事件；提交确认丢失则读取实际已存记录，不换身份重做业务。
- seq 表示审计入库顺序，不能被解释成跨线程的真实因果时钟，也不要求连续无缺号；event_time 为带时区 UTC。查询用 seq 排序，避免同时间戳事件顺序漂移。
- 详情使用类型化字段或事件类型对应的允许字段表，保存安全原因码、计数、摘要和标识关联。邮件正文、完整收件地址、原始 DOI/URL 查询串、原始异常及密钥不进入审计详情；论文关联采用 item_key 摘要和 owner_task_id。业务数据仍通过原 Task/处理记录查看。
- 旧库初始化采用兼容性扩展，不清表、不重建现有任务。旧任务没有历史审计时返回空列表，不凭当前快照伪造过去事件；README 明确审计从升级后开始记录。

### 查询 API 与兼容性

| 接口 | 职责与响应 |
| --- | --- |
| `POST /api/v1/tasks` | 原入口新增 paper_briefing，仍返回 201 和 Task；可能等待审批，也可能因无新内容直接完成，HTTP 状态不代替业务状态 |
| 原审批查询、决定及任务 resume 接口 | 支持新工作流，不新增绕过治理的“直接发送”接口；复用 200/404/409/422/503 约定 |
| `GET /api/v1/approvals/{approval_id}/preview` | 只读查询新邮件审批绑定的收件人、主题、正文及摘要，来自业务库的不可变操作快照；原审批列表响应不变 |
| `GET /api/v1/tasks/{task_id}/events` | 查询任务审计，支持可选 event_type、after_seq 和 limit；筛选取交集，按 seq 升序，返回明确的 items 与续查位置 |
| `GET /api/v1/processed-items` | 增加可选 scope；省略仍查 papers，可显式查询 paper_briefing:v1，继续支持 item_key/status/limit |

事件列表 limit 默认 50、范围 1–100；after_seq 为非负十进制整数，非法枚举或参数返回 422。存在 Task 但没有匹配事件返回 200 空列表，Task 不存在为 404，存储不可用为安全 503。续查位置定义为本页最后一条 seq，空页不推进；调用方可继续读到空页，不能因 limit 截断而声称已返回全量时间线。

查询只读，不触发图、发送、恢复或补记事件。API 不直接写 SQLite，也不从 Checkpoint 内部拼审计记录。新增依赖只在必要时由 A 统一锁定，本阶段默认不需要接入外部 SDK。

审批预览不存在为 404，旧工具无邮件预览为 409，新邮件快照损坏或存储不可用为安全 503。
正文返回范围沿用 P4-01 冻结的 PaperBriefingResult 共享模型：等待审批时 Task.result
为 null，审批预览用于查看待发送的冻结收件人、主题和正文；正常结束后，resume 响应及
`GET /api/v1/tasks/{task_id}` 的 result.prepared.mail 返回同一份冻结参数，包含正文，
MOCK_SENT 和 REJECTED 均适用。NO_NEW_ITEMS 的 prepared.mail 为 null。
原审批列表不增加邮件参数；审计详情不复制正文或完整地址。D 接入预览和事件路由时
应保持此响应契约，若要限制任务详情中的正文，须与 A 另行修改共享响应模型及兼容策略。
当前接口用于可信的本地小组演示，decision_by 是提交者声明而非经过认证的身份；
本阶段不把该记录宣传为真实用户身份认证或访问控制。

### P4-01 已落地的交接契约

共享模型位于 `agentos/models.py`，同步 Protocol 和 AuditConflictError/ApprovalPreviewUnavailableError 位于 `agentos/contracts.py`。本次只交付基础能力与后续模块契约，不提前提供论文处理、邮件执行、预览或事件 HTTP 路由。

| 使用方 | 直接使用的模型或入口 | 已冻结的约定 |
| --- | --- | --- |
| B/C/D | PaperBriefingInput | dataset 为 security_demo/security_rejected/security_empty，默认 security_demo；recipient 为有界单地址，keywords 为 1–10 个非空词，默认 security/cybersecurity/privacy；max_papers 严格整数 1–20，默认 10。B 提供同名离线数据集，匹配算法由 B 落地并交接 |
| B | PaperSummary / BriefingStats | 摘要含 item_key、title、summary，摘要上限 4000 字符；fetched/matched/filtered/duplicates/busy 为 0–100，processed 为 0–20。fetched=matched+filtered，matched=processed+duplicates+busy；未命中或因 max_papers 未入选的项目归 filtered，同批等价项归 duplicates |
| B/C | PreparedBriefing / BriefingService.prepare | 参数为 input_data 与关键字 task_id，返回 stats、唯一 summaries 及可空 mail；summaries 数量等于 processed，非空时必须有 mail。新处理或本任务自己已处理的摘要计 processed，另一任务持有的 PROCESSED 计 duplicates |
| B/D | MemoryScope / BriefingMemoryOutcome | 新 scope 固定 paper_briefing:v1，结果必须为匹配 item_key 的 PaperSummary；旧 papers 仍只允许 TaskResult。BriefingMemoryService.process 返回 PROCESSED/DUPLICATE/BUSY、原 task_id 及摘要，BUSY 无结果。P4-01 当时对未实现的新 scope 提前拒绝；P4-02 的具体实现交接见下文 |
| C | MockMailArguments / MockMailResult / MailExecutionResult | 参数为 recipient、subject、body；subject 上限 200 且禁止行内控制字符，body 上限 100000；回执含 message_id 与 mock=true。治理结果区分 executed 与可空回执/拒绝原因，不能用 TaskResult 代替邮件回执 |
| C | ToolCall / ToolOperation / ApprovalPreview | 新邮件 arguments 为 MockMailArguments，ToolOperation 必须有同类型 arguments_snapshot，模型验证完整摘要；旧工具无快照。P4-03 负责业务表兼容迁移及快照读写，不把新增参数直接传给旧 SQL。预览含原绑定、approval_id 与 arguments，校验邮件类型及摘要 |
| C | tool_request_digest / operation_id_for / approval_id_for | 规范摘要函数位于 agentos.core.tool_identity，对 tool_name 和 arguments 的完整规范 JSON 做 SHA-256，旧工具摘要保持不变。发送 call_key 用 briefing_send；C 继续沿用已有 UUID5 操作及审批规则 |
| C | PaperBriefingResult | status 为 MOCK_SENT/REJECTED/NO_NEW_ITEMS，含 prepared、executed、适用的审批/操作 ID、回执或原因；无新内容不允许发送绑定，拒绝必须无执行且有原因。Task 成功结果的收件人必须与原输入一致 |
| B/C | make_audit_event / append_audit_event | 分别位于 agentos.audit 与 agentos.storage.audit。工厂按 event_key 生成 UUID5；事务追加方法要求调用方已 BEGIN，不开新连接、不提交。既有 Repository.initialize 已准备审计表；B/C 在自己的状态写入事务内追加相应事实 |
| B/C/D | AuditDetails / AuditEventType | 24 类事件，详情按事件类型限制允许字段；论文记录 scope/item_sha256/owner_task_id，简报记录 stats，工具记录 tool_name/request_digest/安全原因码。审批操作者可记录 decision_by_sha256，原始声明仍查 Approval；不把正文、原地址或异常文字放入审计 |
| D | app.state.audit_service.list_events | 参数为 task_id，以及可选 event_type、after_seq=0、limit=50。返回 AuditEventPage(items,next_after_seq)，筛选取交集、seq 升序；limit 1–100，after_seq 严格整数 0–9223372036854775807。空页游标不推进，Task 缺失抛 TaskNotFoundError，存储错误保持 TaskStorageError |

事件身份使用 `UUID5(NAMESPACE_URL, "agentos:v1:audit:{event_key}")`。event_key 为 1–512 个字母、数字、冒号、下划线或短横线，禁止放入原论文键或邮件内容；观察事件可用当前任务、步骤和论文键 SHA-256 组合。重复追加比较除 event_time/seq 外的全部内容，返回首次时间及序号；载荷或绑定改变抛 AuditConflictError，不覆盖。Task 创建使用 `task:{task_id}:created`，状态事件使用 task_id、事件类型，等待/恢复另加原 approval_id，避免把首次开始与审批恢复混为同一事件。

P4-01 已在普通创建及 Trigger 原子创建中追加 task_created，Trigger 接收另有 trigger_accepted；状态转换记录 task_started、workflow_interrupted、workflow_resumed、task_succeeded/task_failed，等待和恢复含原 approval_id/operation_id。旧快照初始化不生成历史事件。服务初始化在调度启动和接收请求之前完成，退出时移除 audit_service 引用。

Adapter 已能为 paper_briefing 图传递原 task_id/thread_id/input 并解析类型化结果。
P4-03 已在默认应用注册完整图，并同时扩展 Runtime 与 Adapter 的恢复绑定校验；
缺少准备、治理、操作仓库或冻结快照校验依赖的 Adapter 仍不注册新图，在落库前拒绝。
P4-02/P4-03 使用上述工厂与事务函数接入自己模块的事件，P4-04 已提供正式 HTTP 查询和预览。

### P4-02 已落地的论文处理交接

`agentos.memory.BriefingService.prepare(input_data, task_id=...)` 已装配为
`app.state.briefing_service`，对应的 Memory 服务为 briefing_memory_service。
提供 Task Repository 时，在处理前核对已保存的 paper_briefing 任务及完整输入，
不允许用同一任务更换数据集、筛选参数或收件人。服务不修改 Task 状态，也不发送或审批。

- 数据集由 `load_briefing_dataset` 提供，固定顺序且不可变。security_demo 为 9 条，
  默认关键词下有 4 个唯一相关对象、2 条等价 DOI/URL 镜像和 3 条无关数据；
  security_rejected 为 3 个全新相关对象，供拒绝路径独立演示；security_empty 为
  2 条默认关键词无命中的数据。关键词可配置，因此 empty 表示默认规则下无命中，
  不是强制空输入。原阶段三样例仍可验证 papers 与新 scope 的隔离。
- 匹配为 title 与 abstract 拼接后的小写子串任一命中，不宣称语义分类。
  按源顺序与原论文规范键去除同批等价项，记录每个候选的出现次数。
  **max_papers 限制本次新摘要数**：已处理或 BUSY 的候选不占摘要名额，
  继续寻找后面的新论文；名额耗尽后的未选条目（含其镜像）归 filtered。
  同任务自己已完成的摘要计 processed 并占原名额，以便重入复用原结果。
- 默认 security_demo 空库首批统计为 fetched=9/matched=6/filtered=3/
  processed=4/duplicates=2/busy=0；新任务再跑为 processed=0/duplicates=6，mail=None。
  设置 max_papers=1 时，连续四个新任务可依次生成四篇不同论文的简报，第五个无新内容，
  不会因前面已处理对象一直占据候选上限而饿死后续论文。
- `summarize_paper` 使用规范空白后的标题与摘要模板，无摘要时明确说明只依据标题；
  超过 4000 字符用末尾省略号显式截断。`MockSummaryProcessor` 的线程安全 calls
  快照独立记录摘要调用；默认应用暴露 `app.state.summary_processor`，退出时移除。
  输出在认领后的业务失败边界内重新校验，错误标识或非法摘要保存安全 FAILED，
  不写 PROCESSED，也不重试。StorageError 仍表示基础设施不确定性。
- SQLiteMemoryRepository 复用原表，按 scope 解析和校验结果；get/finish/list 支持两个
  scope，list 和 PaperMemoryService.list_items 默认仍为 papers。claim/finish 的
  可选 event 与状态同事务提交，并检查事件类型、任务、原 owner、scope 和论文键摘要
  与实际记录一致。无关事件不能搭载到另一个对象的状态变更中。
- 认领、完成和失败为事务内事实；跨任务重复和 BUSY 为当前任务的只读观察事件。
  同批镜像使用 SAME_BATCH_DUPLICATE 原因码及稳定事件键，能定位实际论文摘要和 owner；
  `observe_batch_duplicate` 只记录跳过，不再调用处理器。事件不含原 DOI/URL、论文文本
  或邮件地址。同任务重入不重复追加同一事实，原论文 owner 始终保留。

`PreparedBriefing` 返回唯一 summaries、校验后的统计和可空 mail，邮件包含全部入选摘要
及重复/BUSY 数量；无新摘要时只记录 briefing_skipped，区分 NO_MATCHES、NO_NEW_ITEMS
和 BUSY。**C 必须将准备结果放入图状态，在发送节点使用原快照**，不在中断节点重新调用
prepare：准备服务不承担 Checkpoint 缓存或投递重试。PROCESSING/FAILED 不抢占重跑；
不同 Task 与重启后仍按原认领记录防重。审批拒绝或后续发送失败不回滚已存摘要，亦不补发。

P4-03 已使用上述服务注册完整图并扩展原线程恢复；P4-04 已将 scope 参数接入 HTTP，
并完成正式事件查询与端到端演示。

### P4-03 已落地的邮件与工作流交接

- `agentos.governance.build_mail_call(task_id, thread_id, arguments)` 使用固定
  call_key=`briefing_send`、工具 `mock_send_mail` 和原 UUID5 算法；完整的
  recipient/subject/body 经 `tool_request_digest` 计算摘要，不能用 text 代替正文。
- `ToolGovernanceService` 原构造参数不变，新增可选 `mail_executor=` 和 `audit=`。
  默认邮件策略固定 CONFIRM，旧工具策略与结果保持兼容。邮件执行返回
  MailExecutionResult，ToolOperation.result 保存 MockMailResult，不能与 TaskResult 串用。
  execute 重新读取决定和快照，提交 claim 后才调用邮件；认领竞争时只重读状态，
  复用已存成功回执、抛出安全失败或保留冲突，不再次认领。
- `MockMailExecutor.calls` 是线程安全的不可变 ToolCall 快照，可独立断言完整邮件参数
  及调用次数；回执 message_id 由 operation_id 稳定生成、mock=true，不接 SMTP。
  默认应用暴露 `app.state.mail_executor`，旧 `tool_executor` 仍只记录旧工具。
- `SQLiteToolOperationRepository.initialize` 在原表上增加可空
  arguments_snapshot_json，旧行读取为 None，不改写旧回执或补造历史审计。
  新邮件必须保存模型校验通过的完整参数快照，复用时比较不可变快照；缺失、损坏或
  摘要不匹配作为 TaskStorageError 处理。重复初始化不会重复添加列。
- Approval 的请求/决定与对应事件，以及操作 EXECUTING/终态与 started/succeeded/failed
  事件，均由 Repository 在原业务写事务内追加。事件键为
  `tool:{operation_id}:{event_type}`，相同决定保留首次人员、原因、时间和事件。
  策略与成功复用为独立观察事件；节点重入复用同一事件，不堆积重复记录。
  审计仅包含工具名、请求摘要、安全原因码、操作者声明摘要及原 ID 关联，不含邮件内容。

真实 `paper_briefing` 图位于 `agentos.workflows.briefing`，节点为 prepare → send。
prepare 调用 B 的服务并将完整 PreparedBriefing 写入图状态；无新邮件直接以
NO_NEW_ITEMS 结束。send 使用原 prepared 快照准备治理记录和 interrupt；
恢复仅重入 send，不重新调用 prepare、数据源或摘要器，也不使用客户端恢复值授权。
批准结果为 MOCK_SENT；拒绝为 REJECTED/executed=false，工具零调用。

`BriefingSnapshotValidator(tasks, memory, audit)` 只读检查原任务、已存准备事件统计、
完整准备结果指纹、本任务已提交的 PaperSummary 和原收件人。B 的准备服务在
briefing_prepared/briefing_skipped 事件中保存 prepared_digest，只保存 SHA-256，
不把邮件内容复制到审计。函数 `agentos.memory.briefing.prepared_briefing_digest`
使用整个 PreparedBriefing 的 JSON（字段排序、UTF-8、紧凑分隔符、禁止 NaN），
加固定前缀 `agentos:v1:prepared-briefing:` 后计算摘要；统计、摘要列表顺序及
完整收件人/主题/正文都参与绑定。读取旧审计仍允许该字段为空，但新简报执行或
恢复缺失/不匹配指纹时拒绝，不从待校验 Checkpoint 反向补造证明。
仅 prepare 节点调用 validate_preparation
检查新生成邮件与当前模板的一致性。发送节点重入和恢复不调用当前模板；恢复以
Checkpoint 中的冻结邮件、业务库不可变操作快照和审批摘要为准，部署后模板变化
不会替换旧邮件或阻断原审批，新任务仍使用新模板。
Adapter 新增 briefing、operations、briefing_validator 构造依赖；恢复通过公开
StateSnapshot 校验原 ID、原 input、唯一 send 中断、冻结 prepared、审批绑定和操作快照。
不读 Checkpointer 内部表，不通过再次 prepare 伪装恢复，也不只放宽 task_type。
Runtime 负责通用任务/审批/操作关联与 WAITING_APPROVAL → RUNNING 的 CAS，
按任务类型的上下文验证由 Adapter 执行，原 demo_tool 仍保持原节点/输入校验。

D 的预览业务入口为 `app.state.approval_preview_service.get_preview(approval_id)`，
与原 ApprovalDecisionService 为同一对象，也实现 ApprovalPreviewService Protocol。
预览读取业务库不可变参数，不依赖运行中的 Checkpoint，不追加事件或执行工具。
不存在为 ApprovalNotFoundError；旧工具为 ApprovalPreviewUnavailableError；
快照或保存绑定不一致为 TaskStorageError。P4-04 已接入 HTTP 路由和安全错误映射。
原审批列表、决定及 resume HTTP 已能承载新任务，不增加直接发送接口。

发送后回执/审计失败保留 EXECUTING，不记录成功；回执已提交但确认丢失时读取
SUCCEEDED 和原事件，不重发。Checkpoint/Task 终态保存失败保留已提交回执及审计，
Task 可能仍为 RUNNING，原 resume API 拒绝盲目重放。摘要记录不回滚、不自动补发；
排查须联合原任务、审批、操作和事件，不能把 Mock 回执解释为真实投递。

治理层会重新验证工具返回值，包括通过 model_construct/model_copy 构造的模型实例，
非法回执保存安全 FAILED；Repository 也重新校验结果，避免写入无法再读取的成功记录。
此校验同时覆盖旧工具。创建任务时发现业务绑定或准备结果冲突，HTTP 返回安全 409，
不裸抛异常或继续创建审批；存储故障仍为 503。实际定时器、同槽重复触发与审批恢复
已联合验证，摘要和邮件均以独立调用记录核对次数；正式预览及事件 HTTP 接入已由 P4-04 完成。

### P4-04 已落地的接口与阶段验收交接

- 新增 `GET /api/v1/tasks/{task_id}/events`，返回 AuditEventPage，按 seq 升序及
  event_type/after_seq/limit 取交集，读到空页才算读完，空页保留游标。Task 不存在为
  404，非法参数为 422，存储或事件损坏为安全 503；查询不补记事件或执行图。
- 新增 `GET /api/v1/approvals/{approval_id}/preview`，只读业务库的冻结参数，
  不依赖 Checkpoint。审批缺失为 404、旧工具无邮件快照为 409、非法 UUID 为 422、
  快照损坏或存储失败为安全 503。原审批列表不增加邮件参数，完成任务仍返回原冻结邮件。
- `GET /api/v1/processed-items` 已接受 scope，省略仍为 papers；可显式读取
  paper_briefing:v1，与 item_key/status/limit 组合筛选。路由始终显式传递 scope，
  与共享 MemoryService Protocol 一致，旧请求的结果和默认范围保持兼容。
- 共享整数校验 reject_coercion 按参数名报告错误；after_seq 接受非负十进制整数，
  上限 9223372036854775807，limit 默认 50、范围 1–100。正常整数文本会转换为 int，
  浮点、布尔文本及其他强制转换形式在 HTTP 层拒绝，不传入严格存储接口。
- 重复统计按输入出现次数，事件按当前任务、唯一论文和逻辑步骤记录。默认第二次
  运行的 duplicates=6 对应 4 个唯一论文的重复观察事件；镜像已属于同一业务重复，
  不再另记同批跳过。事件身份含当前 task_id，不复用前一任务的事件，也不要求
  统计条数与审计条数一一对应。

验收覆盖真实 HTTP、图、调度器、两类数据库、等待期间重启、竞争恢复、存储故障及
独立调用记录。旧库升级使用没有审计表和邮件快照列的阶段三表结构及已处理论文，
验证新列兼容加入、旧数据可读且不补造历史。损坏快照/审计的查询只返回安全错误，
不修复数据、不重发；正常查询不读取或执行工作流。审计一页只读取一次任务归属，
同时逐条校验事件线程，避免页面大小带来的重复数据库查询。

README 的独立 PowerShell 演示包含新数据库启动、游标续查、审批前预览、批准恢复、
跨任务去重和 scope 查询；两段演示各用空库，不删除原数据库。冻结邮件按收件人、
主题、正文逐字段区分大小写比较，不能用两次反序列化对象的引用相等来验证内容。
阶段四四项能力已接齐；仍使用离线源、Mock 摘要和 Mock 邮件，不引入真实外部服务。

## 4 开发任务

### P4-01 统一契约并建立审计基础与 Runtime 接入

- **负责人：A；评审：B、C，D 确认查询契约。依赖：阶段三 main。**
- 首批交付新任务、摘要、邮件、Memory scope/result 和审计模型、同步 Protocol、异常及查询响应，组织 B/C/D 确认完成位置、绑定规则和数值边界。
- 实现审计表、唯一事件键、connection 级事务内追加及有界序号查询，完成旧库兼容初始化和安全详情校验；明确启动顺序，审计就绪后再接收任务或启动调度。
- 在普通 Task 创建、Trigger 原子建任务、状态变化、中断和恢复处接入审计，保留 Runtime 通用性；向 B/C 交接事务方法及幂等键示例。
- 统一应用装配与资源关闭，协调 Adapter 新类型入口、依赖预检及已有 API 的兼容行为；不在本项代做整张论文图。
- **验收：** 同库事实与事件原子提交，竞争和重入不重复记账，审计失败不启动业务副作用；旧库和原测试兼容，其他成员有可直接使用的契约与事务入口。

### P4-02 实现论文处理、Memory 扩展与简报准备

- **负责人：B；评审：A、C。依赖：P4-01 首批共享契约。**
- 提供固定离线数据集和确定性的相关性筛选、排序、摘要及简报模板，给出样例预期数量与正文，不依赖真实 LLM。
- 扩展既有 Memory 的版本 scope 和类型化结果，保持 papers 旧语义，落实新 scope 的原子认领、结果复用、BUSY/FAILED 边界及新旧记录隔离。
- 实现 BriefingService.prepare，明确同任务重入与另一任务重复的区别，输出冻结的简报及统计；无新内容不产生待发送调用。
- 接入本模块的事实及观察事件；向 C/D 交接可运行的服务、样例和调用计数，测试摘要失败、批次部分完成与结果提交不确定性。
- **验收：** 同一处理版本跨任务/计划/重启防重，新旧 scope 不互相压制；筛选和摘要有实际可解释结果，未完成不计成功，重复不再次摘要，准备过程不发送邮件。

### P4-03 实现受控邮件与完整审批恢复工作流

- **负责人：C；评审：A、B，D 参与恢复及副作用测试评审。依赖：P4-01 契约，真实联调依赖 P4-02。**
- 扩展受控工具的参数/结果模型和摘要绑定，保存不可变邮件参数快照并提供审批预览服务，完成 mock_send_mail 的服务端 CONFIRM 策略、执行器及独立调用记录，保留原工具行为。
- 组织真实 paper_briefing StateGraph，分离准备与发送节点，持久化冻结简报；复用 Governance、Approval 和 ToolOperation，不在论文图内另建审批/幂等系统。
- 扩展 Adapter 的输入、结果、中断和按类型恢复校验，保持原 ID；校验原 Checkpoint、审批关联与完整发送参数，批准后执行，拒绝后安全结束。
- 接入策略、审批及工具操作审计；覆盖决定幂等、竞争恢复、篡改正文、重启恢复、工具失败、回执保存失败及提交确认丢失。
- **验收：** 默认发送前必等待审批，批准仅一次 Mock 调用且参数与审批一致；拒绝和无新内容零调用，重复/不确定操作不重发，旧 demo_tool 恢复链路不退化。

### P4-04 完成审计接口与阶段联调交付

- **负责人：D；评审：A，B/C 参与对应集成测试评审。依赖：P4-01 查询契约，真实验收依赖 P4-01 至 P4-03。**
- 实现任务审计查询、审批发送预览及 processed-items 的 scope 参数，仅调用业务服务；验证有界查询、序号续查、筛选、缺失任务和安全错误映射。
- 组织真实 HTTP、APScheduler、LangGraph、业务库与 Checkpoint 库联调，覆盖第 7 节矩阵；使用独立摘要及邮件调用记录证明防重，不只检查 Task 最终状态。
- 验证审计与事实事务一致、故障后没有虚假成功、旧任务无伪造历史，检查事件详情无邮件正文/地址或原始异常泄漏。
- 更新 README 的新任务输入、完整 PowerShell 演示、审计续查、重启及失败核对路径；各成员修复自己的模块问题，不另建过程报告。
- **验收：** 全流程可离线复现，审计能解释任务与工具实际行为；全量测试、Ruff 和 CI 通过，原三阶段能力保持兼容。

## 5 开发顺序与排期

具体日期由负责人统一发布，按以下顺序交付，不为每个节点单独排期。

| 推进阶段 | 主要工作 | 可检查结果 |
| --- | --- | --- |
| 契约基线 | A 在 P4-01 首批冻结新任务/工具、Memory 版本和审计事务接口；B/C/D 确认 | 分支可导入同一契约，完成位置和失败边界无歧义 |
| 并行实现 | A 完成审计/Runtime；B 开发论文与 Memory；C 开发邮件及恢复校验；D 编写查询与验收测试 | 各自模块可独立验证，替身遵循同一契约 |
| 首条闭环 | 合入依赖，C 接上 B 的服务，D 连接 API，先手动跑通批准/拒绝 | 新摘要 → 冻结简报 → 等待 → 原线程恢复 → Mock 回执与审计可查 |
| 调度与故障交付 | 接入计划触发，验证重复、重启、提交失败和确认丢失，完善 README | 自动及手动路径共用能力，验收矩阵与 CI 通过 |

契约首批仍计入 P4-01。D 可提前写路由契约测试，C 可先用准备服务替身；最终成功链路必须使用真实 Repository、图和两类数据库，不能以全量 Mock 交付。

## 6 分支与 PR 要求

| 成员 | 任务 | 开发分支 | 主要评审人 |
| --- | --- | --- | --- |
| A | P4-01 契约与审计基础 | `feature/p4-01-a-audit-runtime` | B、C，D 确认接口 |
| B | P4-02 论文处理与简报准备 | `feature/p4-02-b-paper-briefing` | A、C |
| C | P4-03 邮件治理与工作流 | `feature/p4-03-c-mail-workflow` | A、B，D 参与测试评审 |
| D | P4-04 审计 API 与联调 | `feature/p4-04-d-api-tests` | A，B/C 参与集成测试评审 |

每人确认工作区干净后，从最新 main 新建自己的任务分支，不共用分支，不直接向 main 推送业务改动。以 B 为例：

```powershell
git switch main
git pull --ff-only origin main
git switch -c feature/p4-02-b-paper-briefing
git push -u origin feature/p4-02-b-paper-briefing
```

依赖 PR 合并后，在干净的任务分支执行 `git fetch origin` 和 `git merge origin/main`，处理冲突并重跑受影响检查。每项可分批提交小 PR，标题和提交信息包含任务编号，目标分支为 main。

PR 写明实现范围、依赖、共享模型/数据库/API/配置变更、实际检查结果和限制；未完成联调时使用 Draft，准备好后指定评审人。评审既检查正确性，也检查是否体现项目价值：是否复用了平台能力，审计是否解释真实事实，去重是否有独立证据，失败语义是否诚实。

至少一名非作者批准、依赖已合并、意见已处理且 CI 通过后，由 A 执行 Squash merge；A 自己的实现同样需要评审，负责人另有明确指示时按指示执行。合并后删除任务分支，新任务重新建分支。

请求评审前执行第 8 节检查并核对暂存内容。数据库、邮件演示输出、密钥、虚拟环境和测试临时文件不入库，不为本阶段增加验收签字或过程报告。

## 7 验收用例

| 场景 | 验收结果 |
| --- | --- |
| 离线简报主链路 | 固定数据经过真实筛选、规范化、摘要和简报节点；Task 为 WAITING_APPROVAL，摘要已存而邮件调用为零 |
| 批准并恢复 | 审批前可预览具体发送内容，查询与提交决定本身零发送；显式恢复使用原 Task/thread，Mock 发送一次，收件人/主题/正文与预览及审批绑定一致，可查询成功回执 |
| 拒绝与无新内容 | 拒绝恢复结果为 REJECTED，零发送；全重复/无命中返回 NO_NEW_ITEMS，不创建发送审批；BUSY 单独统计 |
| 触发与跨任务去重 | 同槽 manual/timer 竞争只建一项 Task；下一槽建新 Task，但已摘要论文不再摘要或进入新邮件；独立调用记录与统计一致 |
| Memory 版本及重入 | 先运行 demo_memory 不压制 paper_briefing，两个 scope 可分别查询；同任务准备重入复用原摘要，同批等价论文不重复入简报 |
| 等待期间重启 | 重新装配应用后可查询原 Task/Approval/简报状态；批准/拒绝后原线程恢复，不重新收集、摘要或换正文 |
| 绑定与权限校验 | 未决定审批、错任务/线程、篡改收件人或正文、伪造批准及错误 Checkpoint 均不能发送，原 demo_tool 校验保持有效 |
| 重复与并发恢复 | 决定重提、节点重入和竞争恢复不重复发送、不重复关键事实事件；EXECUTING/FAILED 不自动重放 |
| 审计事务与确认丢失 | Task/Trigger/Memory/Approval/ToolOperation 的状态与事件同时提交或回滚；提交后返回失败按原身份查询，不补做副作用或伪造成功 |
| 跨库及工具结果失败 | 业务处理或 Mock 发送后 Checkpoint/Task 保存失败时保留实际已存事实；回执未落库不记录发送成功，移除故障后也不盲目重发 |
| 审计查询与安全详情 | 当前 Task 能关联触发、原论文 owner、审批和操作；筛选/limit/续查稳定，重启保留；事件不含正文、完整地址或原始异常 |
| 升级与资源回归 | 阶段三数据库可兼容初始化，旧任务无事件时为空；旧 API/结果兼容，关闭先停调度再释放图资源，全量测试通过 |

集成测试必须进入 lifespan，使用临时业务库及 Checkpoint 库。成功链路使用真实图、存储、治理和审计，仅论文源、摘要器与邮件本身使用规定的离线 Mock；另外保留有界等待的真实计时触发测试。竞争使用同步事件与明确超时，故障通过 SQLite 触发器、连接/依赖替换和受控测试节点构造，不添加正式 API 故障开关。

## 8 完成标准与演示

阶段交付前实际执行以下命令，并在 PR 中写明结果：

```powershell
uv sync --locked --dev
uv lock --check
uv run --locked pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
```

README 演示先保持自动调度关闭，创建已启用的 paper_briefing 计划，手动 fire 一个合法到期槽，查询冻结简报、等待状态、审批和事件；批准后显式恢复，展示一次 Mock 发送及原参数。重复提交同槽展示原任务；下一槽展示业务去重和无新邮件。随后用另一组未处理样例演示拒绝与等待期间重启恢复，最后开启真实计时触发展示同一入口与事件关联。演示数据集顺序必须明确，避免第一次处理后全部重复而无法展示后续审批。

D 提供可直接复制的 PowerShell 请求、预期结果、审计续查和安全排查步骤；A 组织统一验证。README 明确 Mock 与真实能力、PROCESSED 与发送的区别，以及拒绝/失败后不会自动补发。阶段完成以可运行闭环、可信审计和通过测试为准，不以任务书写完或只增加模块目录代替功能完成。
