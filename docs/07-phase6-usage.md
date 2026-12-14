# 阶段六：真实论文、DeepSeek 与快照回放使用说明

阶段六新增 `paper_research`，原来的四类工作流和阶段五离线演示继续使用。研究依据是作者摘要，邮件仍为 Mock。真实 DeepSeek 付费联调暂缓，按负责人 2026-12-13 的决定，先完成开发与离线验证。

## 1 选择运行方式

| 模式 | 论文来源 | 分析方式 | 需要联网或密钥 |
| --- | --- | --- | --- |
| `disabled` | 不接受新研究任务 | 原等待任务可恢复 | 默认模式，无模型调用 |
| `fake` | 明确标记的合成样例 | Fake 摘录 | 无网络、无密钥 |
| `source` | arXiv 或指定的真实论文快照 | Fake 摘录 | 实时 arXiv 需要网络；快照不需要 |
| `online` | arXiv 或指定的真实论文快照 | DeepSeek / OpenAI 兼容 API | 需要模型密钥，可能计费 |

Fake 输出不代表模型理解能力。快照回放会保存并展示 `retrieval_mode=replay`、原始来源查询与采集时间，不宣称数据来自当场检索。相同实例首次加载后固定使用该快照，替换文件后重启才能用于新的任务；原审批恢复继续使用已持久化的内容。

## 2 无网络演示

```powershell
uv sync --locked --dev
uv run --locked --offline python scripts/demo_phase6.py --mode fake
```

演示经过真实 HTTP、LangGraph、SQLite、独立服务进程及重启，验证原任务暂停、同槽重复触发、审批决定与恢复分离、冻结正文一致性和只读诊断。它不请求外部论文或模型接口。

结果以 JSON 写到标准输出，日志和独立双库保存在 `.runs/phase6/<本轮目录>/`。结束时受管服务已关闭。重复触发测试复用同一个 Schedule slot，不创建额外付费研究任务；新任务的业务去重与订阅隔离由测试覆盖。

## 3 采集真实论文与离线回放

联网时采集公开元数据，工具只做一次 arXiv GET，不创建任务、不调用模型；目标文件必须不存在：

```powershell
uv run --locked python scripts/capture_papers.py --category cs.CR --max-results 20 --output .runs/phase6/arxiv-snapshot.json
```

采集文件是版本化的 `ResearchSourceSnapshot`，包含原始分类查询、采集时间、结果总数和至多 50 篇论文的标识、标题、作者、摘要与版本。它不包含模型密钥或论文 PDF。公开链接不等于任意再分发授权；本地论文快照保存在已忽略的 `.runs/`，不随仓库提交。

随后可断网回放真实论文，仍使用 Fake 分析：

```powershell
uv run --locked --offline python scripts/demo_phase6.py --mode source --replay-file .runs/phase6/arxiv-snapshot.json --keyword security --category cs.CR --lookback-hours 720 --max-papers 1
```

回放仅在已有样本上按本次关键词、分类和时间范围筛选，不能补出快照没有收录的论文。`total_results` 属于原始来源查询；`truncated=true` 明确表示候选集被截断，不代表本次主题检索完整。可通过 `--lookback-hours` 调整本次筛选窗口。

不提供 `--replay-file` 时，`--mode source` 使用实时 arXiv 组合检索。遇到超时或损坏响应，任务记录来源失败，不能返回“零篇论文”的成功结果。

## 4 配置 DeepSeek 与其他兼容接口

将以下配置写入本机 `.env`，密钥不进入任务 JSON、Git、Checkpoint 或审计：

```dotenv
AGENTOS_MODEL_PROVIDER=deepseek
AGENTOS_MODEL_BASE_URL=https://api.deepseek.com
AGENTOS_MODEL_NAME=deepseek-flash
AGENTOS_MODEL_API_KEY=填入本机密钥
```

模型名按 2026-12-13 核对的 [DeepSeek 官方入口](https://api-docs.deepseek.com/)填写，后续可修改配置。代码使用非流式 Chat Completions，DeepSeek 分支显式关闭 thinking，使用 `response_format={"type":"json_object"}` 并要求 JSON 示例；本地再做结构、业务与引文定位校验。空输出和截断不被视为有效分析。[DeepSeek JSON Output](https://api-docs.deepseek.com/guides/json_mode/)

接入其他 OpenAI 兼容服务时设置：

```dotenv
AGENTOS_MODEL_PROVIDER=openai_compatible
AGENTOS_MODEL_BASE_URL=https://模型服务地址/v1
AGENTOS_MODEL_NAME=该服务的实际模型名
AGENTOS_MODEL_API_KEY=填入本机密钥
```

base URL 填到 API 前缀，代码在后面添加 `/chat/completions`。支持服务端配置的 HTTPS 地址及本地 HTTP 回环地址；不在任务请求中接受地址和密钥。兼容分支不发送 DeepSeek 专有 thinking 参数。服务需支持非流式 Chat Completions、`json_object` 输出和对应的 token 上限字段；其他 API 协议通过实现 `PaperAnalyzer` 增加适配器。

实现使用标准库 HTTP，不要求安装 OpenAI SDK。模型请求一次发送，无自动重试、自动换模型或接口回退；网络错误或响应丢失时保留结果不确定及未知用量。HTTP 不读取环境代理、不跟随重定向，使用系统 TLS 证书验证。期限覆盖请求发送和响应读取，域名解析仍受操作系统解析器行为影响。

本轮不执行以下付费命令。配置密钥、确认预算后，可先用保存的真实论文隔离验证模型，再做全部在线：

```powershell
uv run --locked python scripts/demo_phase6.py --mode online --replay-file .runs/phase6/arxiv-snapshot.json --max-papers 1
```

该命令最多预留一篇论文的一次模型调用，不自动重试，输出上限默认 1200 tokens。实际费用以供应商用量为准；即使未收到响应也可能计费。受管脚本的 `--mode` 覆盖 `.env` 的模式；常驻 API 则需要另外设置 `AGENTOS_RESEARCH_MODE=online`。

## 5 通过常驻 API 使用

例如启动“真实论文快照＋Fake 分析”的服务：

```powershell
$env:AGENTOS_RESEARCH_MODE = 'source'
$env:AGENTOS_RESEARCH_REPLAY_FILE = (Resolve-Path .runs/phase6/arxiv-snapshot.json).Path
uv run --locked uvicorn agentos.main:create_app --factory --host 127.0.0.1 --port 8000
```

数据库配置和单实例、单 worker 约束沿用 README。另一个终端提交明确检索条件：

```powershell
$body = @{
    task_type = 'paper_research'
    input = @{
        subscription_id = 'security-reading'
        recipient = 'owner@example.org'
        keywords = @('security', 'privacy')
        categories = @('cs.CR')
        window = @{ kind = 'relative'; hours = 720 }
        max_papers = 1
    }
} | ConvertTo-Json -Depth 6
$task = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/tasks' -ContentType 'application/json' -Body $body
$taskId = $task.task_id
```

也支持 `window={"kind":"absolute","start_at":"2026-12-01T00:00:00Z","end_at":"2026-12-12T00:00:00Z"}`。绝对窗口最长 366 天；相对窗口以 Task 创建时间或原 Trigger 的固定 slot 为锚点，执行时不会漂移到当前时间。

`subscription_id` 是业务去重边界，不是登录身份。处理版本默认为 `v1`；普通模型部署升级不会自动重新消费已处理论文。Fake 分析使用独立的 simulation 处理命名空间，不能消耗真实模型的订阅记录。当前未做跨订阅分析缓存复用，不把其他任务拥有的分析冒充成本任务处理结果。

`max_papers` 限制本批新增分析数量，候选上限默认 20、可配置至 50。如果还有未处理候选，下一批可继续处理它们；不能将一次有限批次等同于已经处理整个检索结果集。

## 6 查询、审批与原任务恢复

| GET 路径 | 内容 |
| --- | --- |
| `/api/v1/tasks/{task_id}/research` | 保存事实的摘要、调用账本、订阅处理状态和安全失败码 |
| `.../research/manifest` | 原论文快照、来源查询、范围与采集信息 |
| `.../research/analyses/{analysis_id}` | 原摘要输入、结构化结论、引文范围、模型和报告用量 |
| `.../research/preparation` | 完整冻结简报；等待审批期间也可查看 |

审批仍使用原 `/approvals`、`/decision`、`/resume` 接口：先查看冻结预览，保存批准或拒绝，再显式恢复原任务。恢复不重新检索、不重新分析、不重建正文。已等待任务可以在关闭在线新任务、撤去模型密钥或移走快照文件后恢复。

```powershell
uv run --locked --offline python scripts/inspect_task.py --base-url http://127.0.0.1:8000 --task-id $taskId --json
```

诊断保持 GET-only，关联审计、来源哈希、模型调用、原分析与预览。输出隐藏收件人、论文正文和完整 prompt；引文定位通过只能证明片段来自输入，不能证明结论在语义上正确。

## 7 预算、失败与数据保留

默认单次模型期限 30 秒、整批 120 秒、输入上限 12000 字符、输出上限 1200 tokens、每批至多 5 次调用。日调用预算默认 20，按当前业务库的 UTC 日期原子预留；不是供应商账户的全局账单硬上限。演示脚本独立库的日预算设为本次 `--max-papers`。

同一业务库一次只允许一个未完成的真实模型调用认领。失败和不确定请求仍占已预留日预算；进程退出留下的 STARTED 不会自动清除。超时保存 `OUTCOME_UNKNOWN`，未知 usage 保持 null。收到供应商用量后，即使输出或引文无效，也保存已知用量。

论文认领、模型调用预算和对应审计在同一事务提交，随后才发送请求。若提交前因日预算、单任务额度或并发名额不足被拒绝，当前任务保存 `BUDGET_EXHAUSTED` 失败事实，不留下论文认领或模型调用记录。额度恢复或名额释放后，可显式创建新任务处理该论文；原失败任务保持 FAILED，不自动重试。已提交但确认结果未知的事务仍保留 PROCESSING/STARTED，不能按预算拒绝处理或自动重放；既有失败记录也不会被清除。

首版采用整批失败策略，已经完成的分析仍保留，不自动重跑 FAILED/PROCESSING。处理成功不等于简报已发送；后续任务碰到失败或不确定的订阅项会明确失败，不能悄悄跳过或清空记录。手工重试、部分成功和后台队列属于后续设计。

## 8 验证范围与后续工作

离线验证覆盖共享模型、真实 HTTP 协议、来源解析与错误、证据定位、并发预算、事务故障、订阅隔离、审批/重启恢复、只读诊断和明确标记的快照回放。跨平台 CI 保留阶段五全场景，并新增阶段六 Fake 演示，不使用密钥或外部网络。

实际采集了 20 篇 arXiv 元数据，标识和采集信息见 [质量评估样本清单](phase6-evaluation-samples.json)。清单的 `model_evaluation` 为 null，表示还未执行真实模型质量评估。原始响应和完整本地快照保存在 `.runs/phase6/source-check/`，不提交完整论文内容。

2026-12-14 完成本地 Windows 全量回归，1196 项测试通过，其中研究相关测试 88 项，包含本次预算修复新增的 10 项回归测试；Ruff 检查与 150 个 Python 文件的格式检查通过。README 与本说明的 34 段 PowerShell 示例通过语法解析。预算修复后，合成样例演示和 20 篇真实论文快照的回放演示再次各通过 14 项断言；阶段五五个场景此前也已通过。跨平台结果以当前提交的实际 CI 日志为准。

全量复验中修正了旧慢速 HTTP 用例的启动竞争：将总预算改为 2 秒，并把慢速响应流延长至 10 秒，保留请求确已发出、返回 TIMEOUT 和早于完整响应结束的断言，不依赖亚秒级 CLI 启动速度。

本次带关键词和日期的实时组合检索遇到来源超时，不能当作实时检索全链路成功；已保留失败任务及零模型调用事实。真实模型联调、20 篇样本的语义支持率/中文质量/延迟/实际费用评估，需要分别取得证据后更新，不能用 Fake 结果代替。

PDF 全文、真实邮件、账号权限、可靠后台执行仍按后续阶段实施。
