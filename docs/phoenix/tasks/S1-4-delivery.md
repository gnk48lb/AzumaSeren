# S1-4 结果交付与上下文回注

仓库 `gnk48lb/AzumaSeren`，前置：S1-3 已合入。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` §11–§13、§15。
本卡即已确认的计划，可直接实施。用户可见行为不变（还没有 job 产生）。

## 要做

1. `app/services/job_delivery.py`：投递循环、`DeliveryAdapter` 协议、重试退避、派活回合未结束时等待（≤60 秒）、Web 事件与网页产物发布、SSE `job` 事件。空 `Context` 启动，提供 `start(adapter)` / `shutdown()`。同一 job 内按 id 顺序发：`list_due_deliveries` 现在会在正文退避时照样返回后面的文件，需要挡住（契约 §12〔v1.2〕）。
2. `plugins/chat.py`：实现适配器（契约 §12），但本卡只定义不接启动流程。
   - 文字走 `_qq_push`，先用 `defang_file_names` 处理本次涉及的文件名；
   - 图片 `send_to_c2c(openid, MessageSegment.file_image(...))`；
   - 文件复用现有上传与 zip 重试逻辑，再发 `msg_type=7`，不带 `msg_id`；现有被动发送路径的行为不变（`tests/smoke_session_archive.py` 里的适配器契约用例必须通过）；
   - 三个主动推送出口（含现有 `_qq_push`）加按 openid 的节流，间隔 ≥0.5 秒。
3. Web：`DisplayEventType` 与展示白名单加 `job_result`；`map_event_to_message` 映射（`role=assistant`，`title` 为任务标题，带产物引用）；SSE 事件 `job`；`hello` / state 带进行中任务；更新 `scripts/export_web_schema.py` 产出的两份 schema、`web/src/types/api.ts`、`useSessionStream.ts`、`MessageList.tsx`、`docs/web_api_v1.md`。前端只做最小呈现：结果消息带任务标题标签，进行中任务一行状态。
   - 网页产物：`web_chat.py` 的 `_persist_output_items`、`_emit_and_describe_artifacts` 挪到独立模块（行为不变），job 发布时落盘，`artifacts` 写进 `job_result`，事件写入后 `bind_artifact_event_seq`；历史接口要能带出它们。
   - `text` 和 `artifacts` 都为空的 `job_result`（被停止的任务）不渲染成回复气泡。
4. 上下文回注（契约 §13）：和 `<scheduled_push_context>` 同处注入 `<job_results>`，用 `context_consumed_at` 游标，回合成功收尾后标记。被停止的任务注明“用户已停止，没有发送结果”。
5. `session_log` 导出、`session_tools` 检索与事件渲染包含 `job_result`；`trace_view` 的上下文标签正则加 `job_results`、`running_jobs`。
6. 有 `failed` 投递且尚未提醒时，在用户下一条回复末尾追加一次提醒（用 `turn_info` 回执）。“是否提醒过”给 `job_deliveries` 加 `reminded_at` 列（库还没部署过，直接改建表语句）。
7. 在 `chat_round` 的回合开始和收尾（含超时、失败、停止路径）调用 `job_service.turn_started / turn_finished`，投递循环据此等待派活回合。
8. 提供“把 `held` 文件作为带产物的 `job_result` 事件发布”的函数（键 `job:<id>:held`），给 S1-5 的 `/jobs resend` 用。
9. 过程回执回调的 Web 分支接现有 `notice` 事件（chat 的投递记录 S1-3 已写）；过程回执发不出去不提醒。

## 测试（假适配器 + 手工造的 job 记录）

- 顺序为文字 → 图片 → 文件；同一 `dedupe_key` 不重发。
- 瞬时错误按退避重试，3 次后 `failed`；永久错误直接 `failed`。
- 节流间隔生效；文件名脱敏生效。
- 正文在退避时，同一 job 的图片和文件不抢先。
- 同一条失败提醒只出现一次。
- 被停止的任务不在网页上产生空气泡。
- `job_result` 在网页历史和 SSE 里出现；重复写入不产生第二条。
- 结果只注入一次；注入的回合失败时下次还会注入；两个结果之间插过话也不丢。
- 前端：`npm ci && npm run typecheck && npm test && npm run build`（以 `web/package.json` 里实际脚本名为准）。

## 验收与汇报

全量检查全绿。汇报 commit hash、检查数字、前端检查结果、偏差、遗留问题。
