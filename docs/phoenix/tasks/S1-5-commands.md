# S1-5 命令、停机与启动接线

仓库 `gnk48lb/AzumaSeren`，前置：S1-4 已合入。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` §7、§11、§15。
本卡即已确认的计划，可直接实施。还没有派活入口，所以线上行为应当只多出 `/jobs` 命令。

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

## 测试

- 各命令对运行中、排队中、已结束 job 的行为；只能操作本用户的 job。
- `/reset` 先取消再重置；`/new`、`/switch` 不影响。
- 有任务在跑时 `/reset`：任务先到终态，下一条消息的上下文里没有 `<job_results>`。
- 停机时运行中的 job 被标记并产生通知；重启后残留 job 被标记。

## 验收与汇报

全量检查全绿。汇报 commit hash、检查数字、偏差、遗留问题。
