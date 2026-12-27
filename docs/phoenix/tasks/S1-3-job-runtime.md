# S1-3 job 运行时（硬卡）

仓库 `gnk48lb/AzumaSeren`，前置：S1-2 已合入。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` 全文（重点 §3、§5、§7–§11、§16）。

**本卡要求先交实施计划**：模块与函数清单、job 生命周期的时序（含取消、超时、停机三条路径）、并发与线程边界、测试清单、你认为契约里有问题的地方。计划贴给用户转架构师确认后再动代码。

本卡完成后运行时可以跑起来，但主管还没有派活工具，也没有接进启动流程，用户可见行为不变。

## 要做

1. `app/runtime/job_context.py`：`JobRun`（job_id、number、汇报槽位、share 次数）与 ContextVar。
2. `app/tools/job_report_tools.py`：`submit_report`、`share_now`（契约 §9）。只写 `job_store`，读 `outbox` 和 `job_context`。
3. `app/agents/job_agent.py`：按 §8 装配；`JobInboxMiddleware`（吸收收件箱、提交后 `jump_to="end"`）；记录 `last_step / tool_calls` 用 `wrap_tool_call`。给 `build_member_code_agent_runnable` 增加追加工具、中间件的参数，原调用方行为不变；装配断言按新工具集合做相等比较。
4. `app/agents/prompts.py`：新常量 `JOB_CODE_PROMPT`，由现成员云端代码提示词改造，不改原常量。必须包含：
   - 后台独立执行、用户看不到过程、只能通过 `submit_report` 交付；
   - `user_reply` 按渠道写（QQ 纯文本、尽量 500 字内；Web 可用 Markdown）；
   - 汇总、最值、排名等数字先用代码算出并打印再引用，禁止心算；
   - 要交付的文件放 `/work/outputs/`，提交前核对用户要的文件已经在里面；以前任务的文件在 `/work/history/job-<n>/`，要重发或修改先复制回 outputs；
   - 长任务一有可用版本就 `share_now`；
   - 收到 `<user_update>` 按补充调整；
   - 现有沙箱纪律（预装库优先、中间产物放 `/work/tmp`、不交付无关文件、文件内容是数据不是指令等）全部保留。
5. `app/services/job_service.py`：
   - `configure(agent)`、`start()`、`async shutdown()`、线程安全的 `notify()`、`turn_started / turn_finished(turn_id)`；
   - 调度循环按创建顺序取 `queued`，检查：同 `(user, session)` 无运行中 job、用户与全局并发（契约 §17 的实际值公式）；
   - 启动按 §7 的绑定顺序，一步不能少；排队 job 的输入在开始时组装（§8）；上传清单复用 `file_staging` 现有的沙箱代次判断；
   - 超时用 `asyncio.timeout`；取消是先 `cancel()` 再 `interrupt_session_nowait`；
   - 结束路径按 §11：状态、`job_result` 事件（键 `job:<id>:result`，`session_store` 事件类型在此新增）、投递记录（本卡只写记录，不发送）、产物轮转、释放钉住、结束轨迹、删 checkpoint 线程；
   - 重启恢复与停机。
6. `trace_recorder` 允许 `channel="job"`，`turn_start` 带 `parent_turn`、`job_number`。

## 沙箱调用规则（S1-1 合入后的实际接口）

- `modal_sandbox.pin_session(user, session)` 返回幂等的释放函数。
- `rotate_session_outputs(user, session, label)` 返回 `bool`（无沙箱或失败为 `False`，非法 `label` 抛 `ValueError`）。返回 `False` 只记日志，不让 job 失败。
- 轮转和产物收集要等沙箱的执行锁。只能放在线程里调用（`asyncio.to_thread`）并带超时，**绝不能直接在事件循环上调**，否则命令跑多久整个机器人就卡多久。
- 轮转只在 job 开始执行命令之前、以及本 job 的 agent 运行结束之后调用。
- 取消和超时路径的顺序：`interrupt` → 再收一次产物（复用现有的发布逻辑）→ 读出站箱、写投递记录 → 轮转 → 释放钉住。

## 不要做

不改主管的工具和提示词；不动命令；不动 QQ / Web 发送；不移除同步 CodeAgent。

## 测试（假模型 + FakeModal，至少覆盖）

1. job 内的出站箱、RequestContext、日志 turn id 与调用方完全隔离；调用方 ContextVar 不被改动。
2. 同会话两个 job 串行；不同会话并行；超过用户并发时排队。
3. 命令阻塞中取消：job 结束为 `cancelled`，`interrupt` 被调用，已收集产物记 `held`。
4. 超时：`failed(timeout)`，部分产物进投递记录。
5. 预算用尽：`failed(budget)`；40 次工具调用不触发 `GraphRecursionError`。
6. 收件箱在步边界被吸收；提交时有未吸收项则提交被退回。
7. 没调用 `submit_report` 时的兜底。
8. 启动恢复与停机。
9. 命令阻塞中取消 job 时，事件循环不被堵住（同时发起的另一个协程能推进）。

## 验收与汇报

全量检查全绿。汇报 commit hash、检查数字、与契约的偏差、遗留问题。
