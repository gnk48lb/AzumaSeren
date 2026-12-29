# S1-5 命令、停机与启动接线

仓库 `gnk48lb/AzumaSeren`，前置：S1-4 已合入。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` §7、§11–§13、§15。
本卡即已确认的计划，可直接实施。还没有派活入口，所以线上行为应当只多出 `/jobs` 命令。

## 先修（单独一个提交，S1-4 对账结论）

每项补一个在旧代码上会失败的用例。

1. **派活回合的等待挡住了所有投递**：`_wait_parent_turn` 在唯一的投递循环里原地睡。改成：回合还在进行的 job 本轮跳过（从第一次发现起最多等 60 秒，用注入的时钟计时），继续处理别的 job；有被推迟的项时短间隔复查。用例：两个任务，一个的派活回合进行中，另一个的结果立即发出。
2. **网页“正在保存生成结果…”常驻**：`job_delivery` 不再广播 `artifact` 事件（删 `_broadcast_artifacts`），产物由 `job_result` 消息带出。`test_job_delivery` 里 `assert "artifact" in received_events` 改成断言没有。
3. **三类推送错误原样重试**：按契约 §12〔v1.4〕处理，改写规则照 `scheduler_service._push_with_policy`。
4. **送达说明**：`<job_results>` 按契约 §13〔v1.4〕从投递记录算，不再一律写“已经发给用户”。
5. **失败提醒认领过早**：回合开始时只读出要提醒的任务，回复（含等授权提示）生成后才写 `reminded_at`。用例：回合抛异常后，下一回合仍提醒。
6. **挂起回合不标记已消费**：`_finalize_round` 的等授权分支也要标记。

## 要做

1. 接线：`init_service` 里按成员代码能力是否可用构建 job agent 并 `job_service.configure`（checkpointer 与主图共用，构建和 configure 都要传）；`plugins/chat.py` 的启动钩子在 `init_service` 之后依次做重启恢复、`job_service.start()`、`job_delivery.start(adapter)`；`shutdown_service` 里在沙箱池关闭**之前**停 job 和投递。启动失败只记日志并降级，不能拖垮机器人。
2. 命令（契约 §15）：`/jobs`、`/jobs resend n`、`/stop`、`/stop n`（兼容 `#n`），`/reset`、归档、`/block` 联动取消。更新命令帮助文字。
   - `/reset` 和归档要先等 job 收尾（总时限 10 秒）再重置沙箱；`/reset` 之后把本会话未消费的结果标记为已消费（契约 §15〔v1.2〕）。
   - `job_service` 还没有“等本会话任务收尾完”的接口，本卡新增。
   - `cancel_job` 对已进入收尾的任务也返回 True，但结果照常交付。让它能区分两种情况，后者回“任务 #n 已经在收尾，结果马上发出”，不要回“已停止”。
3. `/stop` 在没有进行中的主管回合、但有 job 时，不能再回“当前没有正在运行的任务”。
4. `/stop` 丢弃排队插话时，回复里说明有几条没有生效。
5. Web 停止接口与 `/stop` 语义一致。
6. 主管回合超时、出错、`/stop` 时的沙箱中断**本卡不动**（同步 CodeAgent 还在回合里执行命令，S1-6 再解除）。
7. 网页 `/jobs resend`：同一任务第二次取回时页面上不会多出东西（事件幂等），回复要说明文件已经在对话里。
8. job agent 更新进度时顺带发网页 `job` 事件（现在只在状态变化时发，任务列表的最近步骤不会动）。

## 测试

- 各命令对运行中、排队中、已结束 job 的行为；只能操作本用户的 job。
- `/reset` 先取消再重置；`/new`、`/switch` 不影响。
- 有任务在跑时 `/reset`：任务先到终态，下一条消息的上下文里没有 `<job_results>`。
- 停机时运行中的 job 被标记并产生通知；重启后残留 job 被标记。

## 验收与汇报

全量检查全绿。汇报 commit hash、检查数字、偏差、遗留问题。
