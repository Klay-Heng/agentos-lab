# AgentOS 两层调度设计与实验

## 执行边界

APScheduler 继续负责周期、时间槽合并、迟到容忍和同一计划回调互斥。Trigger 按计划与 UTC 槽去重。
运行时在 FastAPI lifespan 中创建固定数量的专用线程，所有工作流入口都交给它执行。
当定时回调返回时，任务可以仍在排队。一个计划先前产生的任务等待审批期间，后续时间槽仍可提交。

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> READY: 提交
    READY --> RUNNING: Worker 条件认领
    RUNNING --> WAITING_RESOURCE: 该类执行名额已满
    WAITING_RESOURCE --> READY: 资源释放或启动重查
    RUNNING --> WAITING_APPROVAL: 图中断并保存上下文
    WAITING_APPROVAL --> READY: 已决定且显式请求恢复
    RUNNING --> SUCCEEDED
    RUNNING --> FAILED
```

- 入口见 [ScheduledRuntime](../agentos/runtime/scheduler.py)。同步调用等待 Future，异步调用立刻读取快照。HTTP 线程和定时线程均不调用图。基础 RuntimeService 保留给单元测试和不带调度器的嵌入式调用。
- [ReadyQueue](../agentos/runtime/queue.py) 用 SQLite 保存调度序号、优先级、恢复绑定、Worker 及异常标记。任务状态仍以 tasks 为准。阻塞集合由任务状态查询得到，无需维护第二份易失列表。
- 每个空闲 Worker 才会取一个任务。条件变量用于通知，数据库事务和条件更新负责互斥。执行图、调用外部服务及同步等待时均不持有调度器锁。线程池限制同时进入工作流的数量，底层图引擎可以创建自己的内部线程。
- FCFS 按 ticket 升序。priority 先按优先级降序，同级按 ticket 升序。优先级不抢占已运行任务，也没有老化，持续的高优先级负载可能使低优先级任务饥饿。审批恢复继承原优先级并领取新 ticket，资源唤醒保留原 ticket。并发完成顺序不保证等于分配顺序。
- 当工作流类型的配额不足，当前调度尝试在调用图之前转入 WAITING_RESOURCE，释放 Worker。完成、异常或审批中断释放名额时，按策略唤醒该类型的一个等待者。默认限制 paper_research 为 1，其他类型只受全局上限约束。这个限制覆盖该类任务的整段运行，包括恢复。模型日预算、结果不确定的占用、论文去重仍由原有业务规则处理。

## 数据与故障

普通任务在同一事务插入任务和 READY 记录。触发任务沿用原有的接受事务，先提交 Trigger 与 CREATED，
收到成功确认后才提交 READY。两次提交间若出现故障，遗留 CREATED 仅供诊断，重复触发不会越权启动。
恢复时先校验原审批和检查点，再用条件更新将 WAITING_APPROVAL 变为 READY。执行时再次检查绑定。
调度日志 runtime_events 独立记录排队、资源阻塞及分配，工作流事件仍写入 audit_events。
默认优先级不写入序列化请求，保证旧计划与触发摘要兼容。

| 情形 | 动作 |
| --- | --- |
| 正常停止 | 先停定时回调，再停止领取新任务，等待运行中的 Worker 返回，最后关闭 Checkpointer |
| 重启 | 接管 READY，重新检查 WAITING_RESOURCE，保留 WAITING_APPROVAL；旧库无调度记录的任务不补造执行历史 |
| 进程在图执行期间退出 | 清除遗留 Worker 归属，保留 RUNNING 快照并标记 OUTCOME_UNKNOWN，人工核查工具或模型账本，禁止自动重放 |
| 认领事务失败或确认丢失 | 不调用图，尽可能标记 CLAIM_ERROR 并隔离。此类 READY 不再参与选择 |
| 工作流抛出 SystemExit 等异常 | 尝试保存 FAILED，释放槽并继续处理后续任务。已发送外部请求的结果仍须单独核查 |

同一业务库只允许一个调度进程。旁路文件 `<业务库>.runtime.sqlite3` 仅用于独占锁，进程退出后由操作系统释放。
不要在服务运行时删除锁文件。工作流上下文仍保存到原 Checkpoint 库，重启时需使用匹配的两个数据库和配置。
SQLite 与 Checkpoint 之间没有跨库事务，系统也没有强杀挂死线程或自动重发外部操作的能力。

## 实验步骤

1. 使用 README 中的启动命令。新建任务时选择优先级，勾选「提交后立即查看运行队列」。也可以在任务详情展开调度轨迹。
2. 创建通知审批任务。等待审批时观察执行槽释放，批准后确认任务不会自动运行，再显式恢复。查看同一任务的第二次入队和分配记录。
3. 运行 `uv run --locked --offline python scripts/demo_dispatch.py`。脚本先准备 50 条已批准的通知。在工作流入口设置仅用于实验的同步屏障，依次通过定时来源的 100 个历史槽、50 个恢复请求、20 个普通请求制造同时积压。读到 4 个执行槽和 166 个就绪任务后放行。核验 170 个不同任务各执行一次，Mock 通知 50 次。该实验没有等待 100 次真实时钟回调，也不衡量自然负载吞吐率。
4. 运行 `uv run --locked --offline pytest tests/test_runtime_queue.py -q`。单 Worker 实验用同一批等待任务比较 FCFS 与优先级选择。双 Worker 实验限制回显名额为 1，确认其他工作流可越过资源等待者执行。

接口 `GET /api/v1/workbench` 的 runtime 字段返回运行队列和最近 100 条调度事件，队列展示最多 100 项。通过
`GET /api/v1/workbench/tasks/{task_id}` 查询单个任务的全部调度事件。业务审计仍由原任务 events 接口提供。

