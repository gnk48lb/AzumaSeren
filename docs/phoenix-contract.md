# Phoenix-Muse 全局接口契约 v2.1

> 日期：2027-01-01（v2.1）。起始代码基线：`AzumaSeren@8cdfa70`。
> v1.1：§19 补充 Windows 本机已知失败。
> v1.2：按 S1-2 对账修订 §4–§6、§8–§12、§14、§15，改动处标〔v1.2〕。
> v1.3：按 S1-3 计划评审修订 §4、§8、§10–§13，改动处标〔v1.3〕。
> v1.4：按 S1-4 对账修订 §4、§12、§13，改动处标〔v1.4〕。
> v1.5：按 S1-5 对账修订 §15，改动处标〔v1.5〕。
> v1.6：按 S1-6 计划评审修订 §4、§6、§14、§15，改动处标〔v1.6〕。
> v1.7：按 S1-6 对账修订 §6、§14，改动处标〔v1.7〕。
> v1.8：按 S1-7 实测修订 §6、§14、§20，改动处标〔v1.8〕。
> v1.9：修订 §6、§13、§14，新增 §21（第 2 步接口），改动处标〔v1.9〕。
> v2.0：按 S2-1 实测修订 §21（链接匹配、`rag` 短资料整篇、地点解析、线路方向），改动处标〔v2.0〕。
> v2.1：重写 §20（原第 3–6 步的取舍与剩余工作），修订 §14、§16、§21，改动处标〔v2.1〕。
> 地位：重构期间唯一的接口基线。与方向稿、补充说明、Muse 参考冲突时，以本文为准；任务卡与本文冲突时也以本文为准，并停下汇报。
> 修改权：coding agent 不改本文。必须偏离时写进完成汇报的“偏差”一节，由架构师修订。

## 0. 已定范围

- 只保留 cloud 形态（QQ + Web）。desktop / owner 本机路径删除。不设新旧双路径开关；回滚 = 切回旧仓库部署。
- owner 与 member 同一张图、同一套工具，区别只在管理命令。配额按同一套默认值。
- 不做按请求动态组装工具；子 agent 不嵌套。
- 第 1 步只把 Code 能力改为异步 job。Knowledge / Media / Map 暂时仍走同步 `task`。〔v1.9〕第 2 步起见 §21。
- 同一会话最多 1 个沙箱 job 在跑，后来的排队，前一个结束后自动开始。

## 1. 术语

| 词 | 含义 |
| --- | --- |
| 主管回合 | 用户消息触发的一轮主 agent 运行（现有 `wake()` 路径） |
| job | 后台异步任务，独立的 agent 运行，跨回合存活 |
| 回执 | 由代码生成的固定短句（不依赖模型复述） |
| 交付 | 把 job 的文字、图片、文件送到 QQ 或 Web |

## 2. 模块与分层

| 文件 | 层 | 职责 |
| --- | --- | --- |
| `app/infra/job_store.py` | L1 | SQLite：job、收件箱、投递记录、文件落盘、变更监听 |
| `app/runtime/turn_info.py` | L1 | 主管回合的 ContextVar：用户原话、回执 |
| `app/runtime/job_context.py` | L1 | job 运行的 ContextVar：job 身份、汇报槽位 |
| `app/tools/job_tools.py` | L3 | 主管侧 `spawn_job / send_to_job / stop_job / list_jobs` |
| `app/tools/job_report_tools.py` | L3 | job 侧 `submit_report / share_now` |
| `app/agents/job_agent.py` | L4 | job agent 装配、`JobInboxMiddleware` |
| `app/agents/running_jobs.py` | L4 | `RunningJobsMiddleware`（主管看到运行中任务） |
| `app/services/job_service.py` | L5 | 调度、运行、超时、取消、恢复、停机 |
| `app/services/job_delivery.py` | L5 | 投递循环、Web 事件发布、投递适配器协议 |

接线方式沿用定时任务现有模式：**工具只写 `job_store`，服务层监听变更后执行**。L3 不得 import L5；`runtime` 与 `infra` 互不 import。新模块加入 `pyproject.toml` 的 `[tool.mypy] files` 并保持 0 错误。

## 3. 不变量

1. 主会话 checkpoint 只由主管回合写（持用户锁）。job 和投递不写主会话 checkpoint。
2. 任何比本回合活得久的后台任务，必须用 `asyncio.create_task(coro, context=contextvars.Context())` 启动，再显式绑定它需要的上下文。回合内禁止裸 `create_task` 或 `TaskGroup` 启动这类任务。
3. 权限靠“不装配”实现：主管没有任何沙箱执行工具；定时只读图没有派活工具。
4. 不静默：派活、排队、拒绝、转达、吸收、没吸收、停止、超时、出错、重启中断、投递失败，都有代码生成的回执或状态。
5. job 状态单向推进，终态不可变；所有状态转换用带前置状态条件的 `UPDATE`。
6. 同一 `(user_id, session_id)` 同时最多 1 个沙箱 job。
7. 记忆提取只看用户原话，job 结果不进记忆。
8. 汇报里的汇总、最值、排名等数字结论，必须由代码算出并打印后再引用，禁止心算。

## 4. 数据模型（`job_store`）

数据库 `JOBS_DB_PATH`（默认 `storage/jobs.db`），写法与 `schedule_store` 同构（复用 `sqlite_base.SqliteStore`，写事务用 `BEGIN IMMEDIATE`）。

```sql
CREATE TABLE jobs (
  id TEXT PRIMARY KEY,               -- "job_" + uuid4().hex[:12]；同时用作 checkpoint thread_id 和日志 turn id
  user_id TEXT NOT NULL,
  number INTEGER NOT NULL,           -- 用户内递增编号，对用户显示 #n
  session_id TEXT NOT NULL,
  channel TEXT NOT NULL,             -- 'chat'（QQ）| 'web'
  target_id TEXT NOT NULL DEFAULT '',-- QQ openid；web 任务为空串
  is_owner INTEGER NOT NULL DEFAULT 0,
  parent_turn TEXT NOT NULL DEFAULT '',
  spawn_seq INTEGER NOT NULL DEFAULT 0, -- 派活时会话事件日志的最大 seq
  kind TEXT NOT NULL,                -- 第 1 步只有 'code'
  title TEXT NOT NULL,               -- 代码截到 40 字
  request_text TEXT NOT NULL,        -- 用户本回合原话（代码附带，原样保留，上限 20000 字）〔v1.6〕
  brief TEXT NOT NULL DEFAULT '',    -- 主管补充说明（截到 4000 字）〔v1.2〕
  status TEXT NOT NULL,              -- queued | running | succeeded | failed | cancelled
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  error_code TEXT,                   -- 见 §11
  error_detail TEXT,                 -- 脱敏、截断
  report_json TEXT,
  last_step TEXT NOT NULL DEFAULT '',-- 最近一次工具名
  tool_calls INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL, started_at REAL, finished_at REAL,
  context_consumed_at REAL,          -- 结果已注入会话上下文的时间
  UNIQUE(user_id, number)
);
CREATE TABLE job_inbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
  text TEXT NOT NULL, created_at REAL NOT NULL, absorbed_at REAL
);
CREATE TABLE job_deliveries (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
  dedupe_key TEXT NOT NULL,          -- 'report' | 'notice:<code>[:n]' | 'file:<name>:<sha256>' | 'image:<sha256>'
  kind TEXT NOT NULL,                -- text | image | file
  text TEXT, blob_path TEXT, filename TEXT, mime TEXT, size INTEGER,
  status TEXT NOT NULL,              -- pending | sent | failed | held
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL DEFAULT 0,
  error TEXT, created_at REAL NOT NULL, sent_at REAL,
  reminded_at REAL,                  -- 这条失败已经提醒过用户〔v1.4〕
  UNIQUE(job_id, dedupe_key)
);
```

- 二进制内容落盘到 `JOB_FILES_DIR/<job_id>/<sha256 前 16 位>`，库里只存路径。超过 `JOB_RETENTION_DAYS` 的终态 job 连同文件清理。
- 〔v1.2〕`number` 单调递增，清理过期任务后也不回退：计数器存 `meta['job_number:<user_id>']`，取 `max(计数器, MAX(number)) + 1`，同一事务内回写。
- 〔v1.2〕收件箱写入是原子的条件写：job 处于 `queued/running`、未请求取消、未吸收项少于 `JOB_MAX_INBOX` 时才写入，否则返回拒绝原因（`ended` / `full`）。不能在事务外先查再写。
- 〔v1.3〕job 进入终态与取走未吸收项在同一事务里完成（`finish_job`）。分两步做，夹在中间写入的补充既进不了结果也不会被拒。
- 〔v1.4〕自 S1-4 起生产环境会生成 `jobs.db`，之后改表结构必须带迁移（`ALTER TABLE`）并把 `schema_version` 加一。
- 状态机：`queued → running | cancelled`；`running → succeeded | failed | cancelled`。
- 变更监听 `add_change_listener(cb)`：提交后回调，回调可能来自工作线程。
- 关键操作：建 job（事务内分配 `number`）、CAS 转换状态、请求取消、写收件箱、原子取走未吸收项、幂等写投递、取到期投递、取未消费结果、标记已消费、重启恢复。

## 5. 回合上下文

`turn_info`（每个主管回合一个）：

```python
@dataclass
class TurnInfo:
    turn_id: str
    channel: str                  # "chat" | "web"
    inputs: list[str]             # 本回合用户原话，含被并入的插话
    receipts: list[str]           # 回合结束时追加到回复末尾
    forwarded: dict[str, int]     # job_id -> 已转发到 inputs 的下标
```

- 〔v1.2〕建立位置：`chat_service` / `chat_steering` 在 `_run_cancellable` 建子任务之前调用 `turn_info.begin`，超时或异常回到外层时回执才还在；`wake()` 只在 `current()` 为空时自建。
- 插话并入当前回合时，同时追加到 `inputs`。
- 回复收尾（含超时、失败回复）把 `receipts` 逐行追加。模型正文为空但有回执时，回复就是回执，不出“没有生成回复”的占位。

`RequestContext` 末尾追加两个带默认值的字段：`channel: str = "chat"`、`job_id: str = ""`。`wake()` 按回合来源设置 `channel`。

## 6. 派活工具（主管侧）

仅在云端代码能力可用时挂到主管上；定时只读图不挂。

| 工具 | 行为 |
| --- | --- |
| `spawn_job(title, brief="")` | 代码附带本回合用户原话，建 `queued` job。立即返回，不等执行 |
| `send_to_job(job_number, note="")` | 代码把本回合**尚未转发过的用户原话**写入该 job 收件箱，`note` 是可选的主管备注或任务要补充的数据（≤4000 字〔v1.7〕）。〔v1.2〕写入被拒（已结束或已满）时如实返回给模型，并按 §11 写回执 |
| `stop_job(job_number)` | 置 `cancel_requested` |
| `list_jobs()` | 本用户运行中、排队中和最近 5 个已结束的 job（含状态、用时、失败原因） |

`spawn_job` 的拒绝条件（按顺序检查，返回文字给模型）：

1. 重复〔v1.2〕：本会话有 `queued/running` 的 job，其 `request_text` 与本回合的相同，且满足任一条 → 不建新 job，回执“任务 #n 已经在处理中”：
   - 那个 job 是别的回合派的，且 `brief` 也相同；`request_text` 合并空白后不足 8 个字时还要 `title` 相同〔v1.7〕（原话相同不等于需求相同：“好”、纯图片消息、换了上传文件）；
   - 是本回合派的，派出之后又并入了用户消息，且这些消息全都和派活前的某条相同（重发被并进了当前回合）；
   - 是本回合派的，`title`、`brief` 也完全相同（模型重复调用）。

   其余情况允许：派出后没有新消息、`title/brief` 不同的第二次 `spawn_job`，是模型在拆任务。〔v1.6〕`request_text` = 本回合各条原话**原样保留**（只去首尾空白，换行和缩进不动，用户贴的代码和表格照原样交给 job），内容相同的消息只留一条（比较时合并空白），多条之间空一行。超过 20000 字时截断，末尾注明后面部分没带上（含注明不超上限）。判重时两边都先合并空白再比较。派活时把 `turn_info.forwarded[job_id]` 记为当时的 `len(inputs)`。
2. 排队满：该用户进行中（`queued + running`）的 job 数 ≥ 用户并发实际值（§17）+ `JOB_MAX_QUEUED_PER_USER`。按总数判断，不受调度时机影响。
3. 每日分钟数：`JOB_DAILY_MINUTES_PER_MEMBER > 0` 且成员今日累计已达上限（默认 0，即不限制）。
4. 〔v1.8〕上传文件核对（建任务前，先等本用户在途的下载）：模型还没在清单里看到过（本轮送入的最后一条消息之后才落地）、`brief` 也没提到的文件 → 拒绝一次并给出路径；`brief` 提到的已上传文件早于上次 `/reset` 或沙箱代次不符 → 拒绝，让用户重发。“提到”按磁盘文件名是否出现在 `brief` 里判断，不从 `brief` 里抽路径〔v1.9〕。（QQ 同时发文件和文字时，文字常常先到。）

所有 job 工具只能操作本用户的 job。

〔v1.6〕同一条回复里的多个工具调用是并发执行的：`spawn_job` 的判重、配额检查与建任务，`send_to_job` 的取未转发原话、写收件箱与记账，对同一用户必须串行。写进收件箱的原话同样原样保留。

〔v1.2〕`brief` 超过 4000 字时 `spawn_job` 拒绝并让模型缩短，不静默截断。

## 7. Job 启动协议

已实测：在回合内裸起任务会继承全部 12 个项目 `ContextVar` 和 LangGraph 的父级 config。

调度循环在服务启动时用空 `Context` 创建；每个 job 再用 `create_task(..., context=contextvars.Context())` 启动。job 协程开头按顺序绑定：

1. `set_request_context(RequestContext(user_id, session_id, is_owner, raw_id=target_id, is_scheduled=False, channel=job.channel, job_id=job.id))`。缺了它沙箱会 fail-closed。
2. `logctx.log_scope`：用户、会话、**独立的 turn id = job.id**。绝不复用父回合 turn id（`trace_recorder` 的活动轨迹是模块级字典，会串进父回合）。
3. `outbox.begin()`：job 自己的出站箱。
4. `job_context.bind(JobRun(...))`。
5. `trace_recorder.start_turn(channel="job")`，记录 `parent_turn`、`job_number`。
6. 钉住沙箱（§16）。

不绑定：steering 会话、进度通道、网页产物通道。

LangGraph 调用配置：

```python
{"configurable": {"thread_id": job.id},
 "metadata": {"user_id": job.user_id},
 "callbacks": [CLIDebugCallbackHandler(), TraceCallbackHandler()],
 "recursion_limit": 10 * config.JOB_MAX_TOOL_CALLS + 50}
```

**不要复用 `chat_service._run_config`**：它传 `AGENT_RECURSION_LIMIT=60`，实测 20 次工具调用就会 `GraphRecursionError`（每轮工具调用占 5 个 superstep，加收件箱中间件为 6）。

job 结束后删除该 `thread_id` 的 checkpoint（做法同定时任务的临时线程）。取消用 job 注册表里的 task 句柄显式 `cancel()`，父回合的取消不会波及 job。

## 8. Job agent 装配

复用现有成员版代码工作台（`build_member_code_agent_runnable`），扩出参数追加工具和中间件：

- 模型：与现成员 CodeAgent 相同。
- 工具：现有 8 个沙箱工具 + `submit_report` + `share_now`，恰好 10 个。启动断言做集合相等比较；后端与路由沿用 `_assert_vetted_code_build` 的检查。
- 中间件：现有顺序不变，`JobInboxMiddleware` 放在两个预算中间件之后〔v1.3〕；工具预算 `JOB_MAX_TOOL_CALLS`，模型调用硬停 = 该值 + 8〔v1.3〕。
  - `before_model` 按列表顺序执行。放在预算前面，撞到模型上限时补充会被取走却没发给模型。
  - `share_now` 和被退回的 `submit_report` 不占工具预算，但占模型调用次数，原来的 +2 不够。
- 〔v1.2〕`submit_report` 与 `share_now` 不计入工具预算、也不会被拦（`ToolCallLimitMiddleware` 子类覆盖 `_matches_tool_filter`）。否则预算一用完，汇报本身就交不出来（实测）。
- 〔v1.2〕job 里的产物要到任务结束或 `share_now` 才发出，所以沙箱工具结果里的“已向用户发送 / 交付”改成“已放进交付箱”。用参数区分，同步 CodeAgent 的文字逐字不变。
- 〔v1.3〕job 里的图片按来源文件名只交付最新版（和文件的同名覆盖一致）；同步 CodeAgent 不变。
- checkpointer：与主图共用同一个。
- 系统提示词：新常量 `JOB_CODE_PROMPT`，由现成员云端代码提示词改造。要求：含且仅含一次“你是 CodeAgent”（`cli_logger` 识别用）；不含 `WORKER_BASE_PROMPT` 的内部汇报格式；现有沙箱纪律保留。〔v1.3〕写明任务中不能向用户提问：信息不足按最合理的理解做并在回复里说明假设，实在做不了就以 `failed` 汇报缺什么。

任务输入是一条 `HumanMessage`，只放非空块：

```text
<job>任务 #n：标题</job>
<channel_context>…（仅 web，复用现有网页渠道说明）</channel_context>
<user_request>用户原话</user_request>
<brief>主管补充</brief>
<recent_conversation>派活时刻之前的最近 8 条用户/助手/任务结果，单条 ≤800 字，总计 ≤4000 字，不含触发本次派活的原话</recent_conversation>
<uploaded_files>本会话仍在当前沙箱里的上传文件清单</uploaded_files>
<previous_jobs>本会话最近 3 个已结束 job：状态、回复摘要、/work/history/job-n/ 下的文件</previous_jobs>
```

〔v1.2〕`recent_conversation` 和 `previous_jobs` 只取本会话最近一次 `session_reset` 之后的内容。`/work/history/` 随沙箱回收丢失，`previous_jobs` 里要写明“文件可能已不在，用前先 ls”。

输入在 job **开始执行时**组装（排队的 job 能看到前一个的结果）。文件名和历史内容按数据对待，不当指令。

## 9. Job 侧工具

```python
submit_report(user_reply: str,
              status: Literal["done", "partial", "failed"] = "done",
              key_points: list[str] | None = None,   # ≤10 条，每条 ≤200 字，给后续对话用
              unverified: list[str] | None = None)   # ≤5 条，非空时代码在回复后附“未核实：…”
share_now(note: str = "")                            # 立即交付已产出的文件/图片，每个 job 最多 2 次
```

- `user_reply` 是用户直接看到的内容，代码截到 `JOB_REPORT_MAX_CHARS`。QQ 用纯文本；Web 可用 Markdown。不写沙箱路径，不写内部过程。
- 提交前检查收件箱：有未吸收的补充就不接收提交，把内容返回给模型先处理（同时按“已吸收”记）。
- 提交成功后图直接结束：`JobInboxMiddleware` 的 `before_model` 用 `jump_to="end"`（`hook_config(can_jump_to=["end"])`），不再多调一次模型。
- 模型没调用 `submit_report` 就结束时，用最后一条正文当 `user_reply`。
- 〔v1.2〕工具和中间件不直接发布任何东西。`JobRun` 上带 `job_service` 注入的两个回调（发布一批产物、发过程回执），由服务层按渠道决定写投递记录还是写网页事件。

## 10. 插话收件箱

- `JobInboxMiddleware.abefore_model`：原子取走未吸收项，注入 `HumanMessage("<user_update>任务进行中用户补充（按此调整，与原要求冲突时以此为准）：…</user_update>")`，并为该批次写一条“已收到”通知。〔v1.3〕chat 渠道写投递记录（`notice:inbox_received:<n>`），Web 渠道由 S1-4 接事件。
- 〔v1.2〕job 结束时仍有未吸收项：把“没用上”那句追加在结果文字末尾（两个渠道一样），不另起任务。被用户停止的任务不发回复，也就不追加。
- 每个 job 未吸收项上限 `JOB_MAX_INBOX`，满了 `send_to_job` 返回失败说明。
- 吸收发生在步边界；长命令执行中可能几分钟后才吸收，所以“已转给”和“已收到”是两条回执。

## 11. 结束路径

| 原因 | status | error_code | 交付 |
| --- | --- | --- | --- |
| 提交 done / partial | succeeded | — | 回复 → 图片 → 文件 |
| 提交 failed | failed | model_reported | 回复 → 已有文件 |
| 模型调用上限用尽且没有汇报〔v1.2〕 | failed | budget | 通知 + 已收集产物 |
| 超过 `JOB_TIMEOUT_SECONDS` | failed | timeout | 通知 + 已收集产物 |
| 沙箱不可用 | failed | sandbox_unavailable | 通知 |
| 其他异常 | failed | exception | 通知 + 已收集产物 |
| 用户停止 | cancelled | cancelled_by_user | 不发回复；产物记 `held`，可 `/jobs resend` 取回 |
| 服务停机 | failed | shutdown | 通知 |
| 进程重启后发现未完成 | failed | process_restart | 通知 |

〔v1.2〕agent 自己跑完时（不是被取消、超时或抛异常），结局按顺序判定：① 有已接收的 `submit_report` → 按它的 `status`（即使随后撞到模型调用上限，这种情况实测会发生）；② 否则末条是框架的 `Model call limits exceeded` → `failed(budget)`；③ 否则用最后一条正文，记 `succeeded`（本次运行撞过工具预算，即消息里有框架的 `Tool call limit exceeded` 错误时，按 `partial` 记，抬头用“部分完成”）；正文为空且没有任何产物 → `failed(exception)`。

〔v1.2〕收尾只执行一次，进入收尾后再来的取消请求只记标志、不打断。停机路径不收产物，只中断、标记、写通知，总时限 5 秒。

〔v1.3〕收尾细则：

- 结果文字由代码拼：抬头 + `user_reply`（+“未核实：…”）（+“没用上”）；失败类用下表文案。
- 收尾各步单独兜异常，任何一步失败都不能挡住释放钉住和腾出并发名额。名额到轮转、释放做完才算空出。
- `cancel_job` 线程安全（S1-6 的工具可能在线程里调）：“是否已进入收尾”的判断和 `cancel()` 一起在事件循环线程上做。停机也一样，正在收尾的 job 只等不打断。
- 停机路径也不做轮转，残留产物由下一个 job 开始前的轮转挪走；`queued` 的 job 不处理，留给重启恢复。
- 被停止的任务（含排队中被停的）也写 `job_result` 事件，`text` 为空。

超时和异常路径：先 `interrupt` 沙箱，再尝试收一次产物（≤30 秒）。无论哪条路径，收尾都要：写状态 → 写 `job_result` 事件 → 写投递记录 → 把 `/work/outputs` 挪进历史目录 → 释放沙箱钉住 → 结束轨迹 → 删 checkpoint 线程。重启恢复包括 `queued` 的 job，一律标失败，不自动续跑。

### 回执文案

| 时机 | 文案 |
| --- | --- |
| 已开始 | 📋 任务 #n「标题」已开始处理，做完直接发给你。 |
| 排队 | 📋 任务 #n「标题」已排队，前面的任务做完后自动开始。 |
| 重复 | 任务 #n「标题」已经在处理中，没有重复开始。 |
| 已转给 | ↪️ 已把你的补充转给任务 #n。 |
| 已收到 | ✅ 任务 #n 已收到你的补充。 |
| 没用上 | ⚠️ 任务 #n 已经结束，你后来补充的内容没有用上；需要的话回复我接着改。 |
| 没转成（已结束）〔v1.2〕 | ⚠️ 任务 #n 已经结束，这条补充没有转给它。 |
| 没转成（已满）〔v1.2〕 | ⚠️ 任务 #n 积压的补充太多，这条没有转达。 |
| 模型停止任务 | ⏹️ 已停止任务 #n「标题」。 |
| 成功抬头 | ✅ 任务 #n「标题」完成：（partial 用“部分完成”，下接 `user_reply`） |
| 预算用尽 | ⚠️ 任务 #n「标题」步数用完还没做完，先把已有结果发给你。 |
| 超时 | ⚠️ 任务 #n「标题」超时已停止，先把已有结果发给你。 |
| 出错 | ❌ 任务 #n「标题」执行出错，没有完成。 |
| 模型报告失败〔v1.3〕 | ❌ 任务 #n「标题」没有完成：（下接 `user_reply`） |
| 沙箱不可用〔v1.3〕 | ❌ 任务 #n「标题」没有完成：代码沙箱暂时不可用，请稍后再试。 |
| 重启 | ⚠️ 服务重启，任务 #n「标题」被中断，需要的话请重新发一次。 |
| 停机〔v1.3〕 | 与“重启”同一句（这条通知实际要到重启后才发得出去） |

由命令发起的取消（`/stop`、`/reset`、归档、拉黑）只在命令回复里列出，不另发通知。

## 12. 交付

**投递循环**（`job_delivery`，单个后台任务，空 `Context` 启动）按 `(job_id, id)` 顺序处理到期的 `pending`，同一用户串行。派活回合还没结束时，这个 job 的投递先放着（最多 60 秒）〔v1.4：只推迟自己，不能在循环里原地睡，别的 job 照常发〕。〔v1.2〕同一 job 内严格按 id 顺序：前面有还在退避的 `pending`，后面的不发，否则文件会跑到正文前面。瞬时错误按 5 / 30 / 120 秒退避重试 3 次后记 `failed`；永久错误直接 `failed`。〔v1.4〕`dedupe` / `too_long` / `url_rejected` 不能原样重试：文字按定时任务同一套规则改一次后立即重发（加时间 / 截断 / 去链接），仍失败记 `failed`；图片和文件直接记 `failed`。Web 来源的 job 不建投递记录（通知走事件），`held` 文件除外。

**适配器协议**（由 `plugins/chat.py` 在启动时注入）：

```python
class DeliveryAdapter(Protocol):
    async def push_text(self, openid: str, text: str) -> None: ...
    async def push_image(self, openid: str, data: bytes) -> None: ...
    async def push_file(self, openid: str, filename: str, data: bytes, mime: str) -> None: ...
```

失败统一抛 `scheduler_service.PushError`（带 `kind`）。QQ 实现：

- 文字走现有 `_qq_push`（已去链接）；传入前用 `defang_file_names` 把本 job 的文件名脱敏。
- 图片用 `bot.send_to_c2c(openid, MessageSegment.file_image(data))`，不带 `msg_id`。
- 文件复用现有上传与 zip 重试，再发 `msg_type=7`，不带 `msg_id`。
- 所有主动推送（含进度和定时任务）经过同一个按 openid 的节流：间隔 ≥0.5 秒。

**Web**：新增持久事件类型 `job_result`（`share_now` 用幂等键 `job:<id>:share:<n>`，终态用 `job:<id>:result`），负载含 `job_id, number, title, status, text, file_names, artifacts`。映射成 `role=assistant, type=job_result, title=任务标题` 的消息。新增临时 SSE 事件 `job`（`session_id, job_id, number, title, status, last_step`），`hello` / state 带进行中的 job 列表。过程性回执用现有 `notice` 事件。QQ 来源的 job 同样写 `job_result`，网页可见。

〔v1.2〕网页产物沿用现有落盘逻辑：把 `web_chat` 里的落盘与广播函数挪到独立模块供两处使用，事件写入后回填 `event_seq`。

〔v1.4〕job 产物不发临时 `artifact` 事件：`job_result` 消息本身带产物描述符，而回合之外的 `artifact` 事件会让网页一直显示“正在保存生成结果…”。

〔v1.3〕`text` 和 `artifacts` 都为空的 `job_result`（被停止的任务）不渲染成回复气泡。

**发不出去时**：用户下次发消息时，回复末尾追加一次“有任务结果之前没能发出，发送 /jobs resend n 重新获取”。平台可能返回成功却没送达（关闭主动消息的情形未实测），这时靠 `/jobs resend` 手动取。〔v1.3〕过程回执（`notice:inbox_received:*`）发不出去不提醒。〔v1.4〕回复（含等授权提示）生成出来后才记为已提醒；回合失败或被停止，下一次照样提醒。

## 13. 结果回到会话上下文

- **惰性注入**：下一条用户消息进来时，把本会话 `context_consumed_at IS NULL` 的终态 job 拼成 `<job_results>` 块，放进该 `HumanMessage`（做法同 `<scheduled_push_context>`）。内容：编号、标题、状态、`user_reply`、`key_points`、文件名，并注明结果有没有到用户手里〔v1.4〕：QQ 任务按投递记录写（已发给用户 / 还在发送 / 有内容没发出，可发 `/jobs resend n`，成功的任务另注明结果还在、不要因此重做〔v1.9〕；过程回执不算），网页任务写“已显示在网页对话里”，被停止的任务写“用户已停止，没有发送结果”。回合成功收尾后标记已消费，挂起等授权也算〔v1.4〕。不用事件日志边界推断，只用这个游标。
- **运行中清单**：`RunningJobsMiddleware` 在每次模型调用时，把 `<running_jobs>`（编号、状态、标题、已用时、最近步骤）拼到请求副本里最后一条 `HumanMessage` 上，**不写进 state**。只能用 `wrap_model_call` 类钩子；`before_* / after_*` 会新增图节点，挤占主图 60 步上限。
- `trace_view` 剥离上下文标签的正则加上 `job_results`、`running_jobs`。
- 会话导出与历史检索包含 `job_result` 事件。

## 14. 主管提示词要点

1. 需要计算、数据处理、画图、处理用户文件或产出文件时用 `spawn_job`，自己不推算。
2. `brief` 只写原话里没有的必要约束，不扩写需求、不写实现步骤；原话和近期对话会自动带给任务。
3. 派活后只回一句简短确认，回执由系统追加；不自编任务编号、进度或完成时间，回复里不提工具名〔v1.7〕。
4. 有任务在跑时的新消息：改需求或加约束 → `send_to_job`（任务要用的新数据抄进 `note`〔v1.7〕）；无关问题 → 直接答；分不清 → 问一句。同一需求不重复派。
5. 问进度、问为什么失败或没做完 → 依据 `<running_jobs>`、`<job_results>`、`list_jobs` 回答；用户没要求就不重做。
6. 对任务结果做简单算术可以直接算，说明依据的数字。
7. 用户要停某个任务 → `stop_job`。
8. 〔v1.2，v1.6 扩充〕job 只看得到本回合原话、`brief`、最近几条对话（长消息只留开头）和上传文件清单；看不到聊天里发的图片〔v1.8〕、长期记忆、主管本回合用工具查到的内容〔v1.9〕，也没有搜索和读网页的工具。任务要用的数据不在本回合原话里时，主管先拿到，再把要用的部分如实抄进 `brief`（这不算扩写需求）；放不下就只抄关键数据，或请用户以文件发送。要先查资料再算的任务分两步：先查，后 `spawn_job`。〔v1.8〕用户以文件方式上传的图片 job 能直接看，`brief` 不指定识别方法。
9. 〔v1.6〕job 工具返回拒绝或失败时，如实说没有开始或没有转达。
10. 〔v1.8〕本条消息没有上传清单、又看不出指哪个文件时问一句，不从更早的历史里挑文件顶替。
11. 〔v2.1〕比较两个方案的时间、价钱或距离时，先写出两边的数字，再下结论。

## 15. 生命周期与命令

| 命令 / 事件 | 行为 |
| --- | --- |
| `/jobs` | 列出运行中、排队中、最近 5 个已结束 |
| `/jobs resend n` | 把 #n 的 `failed / held / sent` 投递重置为 `pending`。Web 来源：有 `held` 文件时作为带产物的 `job_result` 事件发布（键 `job:<id>:held`），否则提示结果在对话记录里。〔v1.5〕过程回执（`notice:inbox_received:*`）不重发 |
| `/stop` | 停当前主管回合 **和本用户全部进行中的 job**，回复里列出停了什么；被丢弃的排队插话也要说明 |
| `/stop n`（或 `/stop #n`） | 只停 job #n，不动当前回合 |
| `/reset`、归档会话 | 〔v1.2〕先取消该会话的 job 并等它们收尾（总时限 10 秒），再走原逻辑。`/reset` 还要把本会话未消费的结果标记为已消费，否则清空后的下一条消息又会带上旧任务 |
| `/block` | 取消该用户全部 job |
| `/new`、`/switch` | 不影响 job，结果回到派活时的会话 |
| 网页停止按钮 | 〔v1.5〕只停当前回合（含排队插话），不动后台任务：按钮写的是“停止当前回合”，误点不该丢掉跑了很久的任务。在输入框发 `/stop`、`/stop n` 与 QQ 一致；在哪个会话里发都生效，回复出现在发送它的会话〔v1.6〕 |
| 主管回合超时或出错 | 不再中断沙箱（主管不执行沙箱命令） |
| 停机 | `job_service.shutdown()` 在沙箱池关闭**之前**：取消并标记，通知尽力发送（总时限 5 秒），发不掉的留 `pending` |
| 启动 | 先做重启恢复，再开调度和投递 |

## 16. 沙箱协议（第 1 步）

- **分锁**：命令执行与产物扫描用执行锁；文件上传下载只在确保沙箱存在时短暂持状态锁，不等执行锁。
- **钉住**：`modal_sandbox.pin_session(user_id, session_id) -> release()`。被钉住的沙箱不参与驱逐（现有 `busy` 计数只覆盖单次操作，job 思考间隙会被别的会话挤掉）。
- **产物轮转**：`modal_sandbox.rotate_session_outputs(user_id, session_id, label)` 把 `/work/outputs` 下内容挪到 `/work/history/<label>/` 并清空指纹；沙箱不存在时什么都不做，不得因此创建沙箱。job 开始前（`leftover-<时间戳>`）和结束后（`job-<n>`）各调一次。
- 中断语义不变（软杀会话沙箱内全部命令）。在“同会话单沙箱 job、主管不执行命令”的前提下安全。
- 不做同会话并行〔v2.1〕，软杀和产物目录都不按 job 区分。

## 17. 配额与配置

全部读环境变量、超界钳制、写进 `.env.example`。

| 变量 | 默认 | 范围 | 说明 |
| --- | --- | --- | --- |
| `JOB_MAX_RUNNING_PER_USER` | 3 | 1–8 | 实际值 = min(本值, `MODAL_MAX_SANDBOXES_PER_USER` − 1)，至少 1 |
| `JOB_MAX_QUEUED_PER_USER` | 5 | 0–20 | |
| `JOB_MAX_RUNNING_GLOBAL` | 8 | 1–32 | 实际值 = min(本值, `MODAL_MAX_SANDBOXES_TOTAL` − 1)，至少 1 |
| `JOB_MAX_TOOL_CALLS` | 40 | 5–200 | 防死循环 |
| `JOB_TIMEOUT_SECONDS` | 1800 | 60–3300 | 单 job 墙钟上限（沙箱最长寿命 3600） |
| `JOB_MAX_INBOX` | 10 | 1–30 | |
| `JOB_REPORT_MAX_CHARS` | 1500 | 200–5000 | |
| `JOB_DAILY_MINUTES_PER_MEMBER` | 0 | 0–100000 | 0 = 不限制 |
| `JOB_RETENTION_DAYS` | 14 | 1–90 | |
| `JOBS_DB_PATH` | `storage/jobs.db` | | |
| `JOB_FILES_DIR` | `storage/job_files` | | |
| `MODAL_MAX_SANDBOXES_PER_USER` | 4（原 2） | | 多出的一个名额留给别的会话上传文件 |
| `MODAL_MAX_SANDBOXES_TOTAL` | 10（原 8） | | |

现有的单次命令超时、输出截断、交付文件数上限不变。

## 18. 可观测性

- job 轨迹：`channel="job"`，turn id = job id，`turn_start` 带 `parent_turn`、`job_number`；结局沿用现有 outcome 取值。
- 投递、吸收、恢复用常规日志记录，带 job id。
- 主管轨迹里能看到 `spawn_job` 等工具调用。

## 19. 测试与提交规则

- 新测试写成原生 pytest `test_*.py`。
- 删改旧 smoke 用例时同步 `tests/_lanes.py` 的 `EXPECTED_CASES` 并注明原因。删掉的结构断言必须有针对新结构的等价断言。
- 提示词哈希基线只能有意识地更新并加注释。
- 提交前：`ruff check`、`ruff format --check`、`mypy`、`run_tests.py --check-collection`、`run_tests.py` 全绿。
- 一张卡一个或几个聚焦的提交；只 commit 不 push（仓库 `AGENTS.md` 约定）。
- Windows 本机有 15 条已知失败：`smoke_knowledge.py` 5 条、`smoke_memory.py` 10 条（`milvus-lite` 3.0 在 Windows 上报 `WinError 183`）。此外的失败必须处理；是否全绿以 push 后的 Linux CI 为准。

## 20. 后续步骤〔v2.1〕

第 1、2 步（§1–§19、§21）已完成。剩下收尾上线：任务卡 R1 → 测试机回归 → 生产一次性升级（手册在 `deploy/cloud/README.md`）。在此之前生产（VPS）不更新。

原定第 3–6 步的处理：

| 项 | 处理 | 理由 |
| --- | --- | --- |
| 同会话真并行 | 不做 | 用户不需要，排队即可。同会话共享一个沙箱，要做得按 job 分目录、给进程打标、改技能里写死的输出路径和产物归属。不同会话本来就并行 |
| 通用 job 工厂 | 不做 | 没有第二种 job |
| 定时任务改为 job 触发源 | 不做 | 现在走只读图；旧版本的定时任务同样不能跑代码，没有功能倒退 |
| 后台任务的搜索工具 | 暂不加 | 主管先查、抄进 `brief`；上线后不够用再加 |
| 结果回注、投递去重、重启处理、记忆边界 | 第 1 步已做 | 归入回归 |

有新需求另开任务卡，接口补进本文。

## 21. 第 2 步：主管直调〔v1.9〕

- 取消同步子专家与 `task`。9 个信息工具，全部只读：`rag`、`web_search`、`read_webpage_content`、`av_graph_rag`、`execute_sql`、`search_places`、`plan_route`、`weather`、`place_detail`。定时图恰为这 9 个加 `get_current_time`；主图另加会话回溯、派活、定时工具。
- 单回合有软上限。已结束问答里的长工具结果在请求副本里截断，不写 state。
- `read_webpage_content` 只读用户自己发过的链接（定时任务看任务内容）。按整条链接比较：忽略协议头、末尾标点与 `/`、百分号编码差异；加长路径或参数、换域名一律拒绝。〔v2.0〕
- `rag` 只回文字，不附知识库原图。整篇不超过 3000 字的资料命中后返回整篇，更长的返回片段。〔v2.0〕原文件读不到时退回片段并记 WARNING。〔v2.1〕
- 进度提示由信息工具调用触发。

### 地图复合工具

返回紧凑 JSON 字符串；数字用数字类型；高德的空值（含 `[]`）省略；不回折线和照片。地点参数接受名称或 `经度,纬度`，歧义不猜。失败回 `{"error": 原因, "code": …, "candidates"?: […]}`，`code` 取 `ambiguous_place`、`not_found`、`bad_request`、`upstream_error`。

| 工具 | 参数 | 返回 |
| --- | --- | --- |
| `search_places` | `query`、`near=""`、`city=""`、`radius_m=3000`、`limit=5`（上限 10）。有 `near` 走周边搜，否则关键词搜（给了 `city` 就限定） | `center?`、`places[]{id,name,type,address,location,distance_m?,rating?,avg_cost_cny?,tel?,open_hours?}`。评分等从同一次搜索取，不逐个查详情 |
| `plan_route` | `origin`、`destination`、`mode`（transit / driving / walking / bicycling，必填）、`city=""`、`destination_city=""`。公交要的城市从解析结果自动取 | `mode,origin{name,location,district?},destination{name,location,district?},distance_m,duration_s,toll_cny?,fare_cny?,walking_distance_m?,transfers?,steps[]`（≤10 句）`,alternatives?[]`（≤2 句） |
| `weather` | `city` | `city,now?{weather,temp_c,wind,humidity_pct?,reported_at},forecast[]{date,day,night,temp_low_c,temp_high_c}`（≤4 天） |
| `place_detail` | `id` | `id,name,type,address,location,tel?,open_hours?,rating?,avg_cost_cny?,business_area?` |

体积参考：5 条搜索结果不超过 1500 字符，一条路线不超过 1200 字符。

〔v2.0〕地点名（地标、车站、商户、区域）用 POI 关键词搜索取坐标，同名优先；门牌地址、以及 POI 没有结果时才用地理编码；没给城市而候选跨城回 `ambiguous_place`。`weather` 仍用地理编码。`origin` / `destination` / `center` 的 `name` 是匹配到的地点名，有行政区就带 `district`。公交线路名里的（起点--终点）改写成“开往终点方向”。
