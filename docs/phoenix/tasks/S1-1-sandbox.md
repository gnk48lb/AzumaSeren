# S1-1 沙箱前置改造：分锁、钉住、产物轮转

仓库 `gnk48lb/AzumaSeren`，前置：S0-3 已合入（`5dae650`）。开工前读 `AGENTS.md`（注意 modal 模块的结构约束和静态扫描）、`docs/phoenix-contract.md` §16、§17。
本卡即已确认的计划，可直接实施。用户可见行为不变。

## 开工前顺手清理（单独一个提交）

`main.py` 已删，文档里还有让人运行它的说明：

- `deploy/cloud/README.md` 第 7 节“影子验证”：改成用测试机器人（另一套 AppID / Secret 的 `.env`）启动 `bot.py` 演练；两处 `pgrep -af 'bot.py|main.py'` 改成 `'bot.py|rebuild_knowledge.py'`。
- `README.md`：删掉 `main.py --run-scheduler` 那段命令行说明，日志装配一节里关于 `main.py` 的表述一并改。
- `.env.example` 里“python main.py = cli”的注释。

## 背景（已核实）

- `app/infra/modal_box.py` 的 `ModalSandbox` 用一把 `RLock` 串行 `run_python / execute / upload_files / download_files / collect_new_outputs`。以后长命令跑着时用户传文件会被这把锁卡住，而上传在 `file_staging` 的在途闸门里，后续文字消息也跟着卡。
- `app/infra/modal_sandbox.py` 的池只靠 `busy` 计数防驱逐，它只覆盖单次操作；两次命令之间的沙箱会被别的会话挤掉。

## 要做

1. **分锁**：状态锁保护沙箱实例的创建、失效标记和产物指纹；执行锁串行命令与产物扫描。上传下载只在确保沙箱存在时持状态锁，读写本身不持执行锁。任何情况下不得持状态锁执行命令。`interrupt / close` 的现有无锁语义不变。
2. **钉住**：`modal_sandbox.pin_session(user_id, session_id)` 返回释放函数（幂等、可嵌套计数）。被钉住的键不参与 `_oldest_idle` 驱逐；沙箱还没创建时钉住也有效。
3. **产物轮转**：`modal_sandbox.rotate_session_outputs(user_id, session_id, label)`：把 `/work/outputs` 下的全部内容挪到 `/work/history/<label>/`，清空交付指纹，记审计。`label` 只允许 `[A-Za-z0-9_-]`。沙箱不存在或已失效时什么都不做，**不得因此创建沙箱**。
4. 默认值：`MODAL_MAX_SANDBOXES_PER_USER` 2 → 4，`MODAL_MAX_SANDBOXES_TOTAL` 8 → 10；同步 `.env.example`。

## 测试（用 `tests/_fake_modal.py`）

- 一个命令阻塞中，同会话上传能完成。
- 两个命令仍然互斥。
- 到达上限时钉住的沙箱不被驱逐，未钉住的会；释放后可驱逐。
- 轮转后再收集产物为空；文件出现在历史目录；无沙箱时调用不创建。
- 现有 `smoke_modal` 全部通过。

## 验收与汇报

全量检查全绿。汇报 commit hash、检查数字、偏差、遗留问题（特别是你认为 Modal 真机上文件接口与 `exec` 并发可能出问题的地方）。
