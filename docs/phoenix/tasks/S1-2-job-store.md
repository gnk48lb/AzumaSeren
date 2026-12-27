# S1-2 job 存储、配置与回合信息

仓库 `gnk48lb/AzumaSeren`，前置：S1-1 已合入（`38f28e1`）。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` §2–§6、§17、§19。
本卡即已确认的计划，可直接实施。用户可见行为不变（新代码没有调用方）。

## 开工前顺手（单独一个提交）

`tests/smoke_session_archive.py::test_c10b_switch_output_unchanged` 偶发失败：用例里随机生成的会话 id 可能以 `ab` 开头，撞上固定前缀。把随机建的会话改成固定 id。

## 要做

1. `app/infra/job_store.py`（L1）：按契约 §4 建表、状态机和操作；`Job` 数据类；`get_job_store()` 单例、关闭与测试重置的写法照 `schedule_store`；变更监听 `add_change_listener / remove_change_listener`。文件落盘与按 `JOB_RETENTION_DAYS` 清理也在这里。
2. `app/config.py`：契约 §17 表里的 `JOB_*`、`JOBS_DB_PATH`、`JOB_FILES_DIR`（沙箱上限两项 S1-1 已改）。沿用现有的环境变量解析与钳制写法。写进 `.env.example` 和 README 配置节。`tests/conftest.py` 把两个路径指到临时目录。
3. `app/utils/context.py`：`RequestContext` 末尾追加 `channel: str = "chat"`、`job_id: str = ""`。
4. `app/services/chat_round.py` 的 `wake()`：按回合来源设置 `channel`。
5. `app/runtime/turn_info.py`（L1）：按契约 §5。`wake()` 建立；插话并入时（`SteeringMiddleware` 一路）把原话追加进 `inputs`；回复收尾（含超时、失败回复）追加 `receipts`，正文为空且有回执时回复只含回执。此时还没有任何地方产生回执，所以行为不变。
6. 新模块加进 `[tool.mypy] files`。

## 测试

- 状态机：非法转换被拒；终态不可变。
- 多线程并发建 job，`number` 不重复。
- 收件箱只能取走一次；投递按 `dedupe_key` 幂等。
- 重启恢复：`queued / running` → `failed(process_restart)`。
- 清理只删过期的终态 job 和它的文件。
- `turn_info`：并入的插话进 `inputs`；回执出现在正常回复和失败回复末尾。
- web 回合的 `RequestContext.channel == "web"`。

## 验收与汇报

全量检查全绿。汇报 commit hash、检查数字、偏差、遗留问题。
