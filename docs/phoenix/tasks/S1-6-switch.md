# S1-6 切换：主管接入派活

仓库 `gnk48lb/AzumaSeren`，前置：S1-5 已合入。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` §3、§6、§13–§16。

**本卡要求先交实施计划**（含提示词改动的完整前后对照），确认后再动代码。这是唯一改变用户可见行为的卡。

## S1-5 对账带来的要求（计划里逐条回应）

1. `stop_job` 必须是协程工具，在事件循环线程上调用 `cancel_job_status`。同步工具跑在工作线程，拿到的永远是 `cancelled`，对收尾中的任务会误发“已停止”。
2. job agent 装配失败按“代码能力不可用”处理：CodeAgent 和派活工具都不挂（装配要排在建主图之前）。调度器没起来时 `spawn_job` 直接拒绝并给回执。否则任务会一直排队。
3. 网页停止按钮按契约 §15〔v1.5〕改成只停当前回合。按钮和输入框里的 `/stop` 怎么区分，在计划里说明；同步更新 `web_api_v1.md` 和前端（改前端要本地跑 npm 检查）。「要做」第 6 项删掉沙箱中断后，停回合才不会打断 job 的命令。
4. `/jobs resend` 不重发过程回执（契约 §15〔v1.5〕）。
5. 清理：删 `claim_unreminded_failed_jobs` 及其测试、`publish_job_result_event` 里不再使用的 `loop` 参数、`QQDeliveryAdapter` 过时的 docstring。
6. 偶发测试：`smoke_lite_paths.py::test_l5_real_lite` 要等 Lite 目录稳定后再取快照（索引目录偶尔在取完快照之后才出现）。

## 要做

1. `app/tools/job_tools.py`：`spawn_job / send_to_job / stop_job / list_jobs`（契约 §6 的行为与拒绝条件，回执写进 `turn_info`）。注意〔v1.2〕的重复判定、写收件箱被拒时的回执、`brief` 超长拒绝。`stop_job` 对已在收尾的任务不发“已停止”回执（区分方式见 S1-5）。
2. `app/agents/orchestrator.py`：
   - 成员代码能力可用时：从同步 `task` 子 agent 里移除 CodeAgent，给主管挂 job 工具；不可用时两者都不挂；
   - 启动断言改为覆盖新结构：同步子 agent 只能是 Knowledge / Media / Map；主管没有任何沙箱执行工具；定时图没有 job 工具；工作台断言施加在 job agent 上；
   - 不要给主图加 `before_* / after_*` 中间件。
3. `app/agents/running_jobs.py`：`RunningJobsMiddleware`（只用 wrap 类钩子，不写 state），挂到聊天图。
4. 主管提示词：代码能力分支里把委派 CodeAgent 的段落换成契约 §14 的规则。尽量只改该分支，无代码能力的版本不动；别漏掉 §14 第 8 条（图片内容抄进 `brief`）；更新 `tests/test_prompt_baselines.py` 里对应的哈希并注明原因，其余哈希不得变化。
5. `grep -rn "CodeAgent" app plugins`：凡是模型或用户会看到、指向同步委派的措辞（上传文件提示块、工具说明等）改为派活的说法。
6. 删掉主管回合超时、出错、`/stop` 路径上的沙箱中断（契约 §15）。
7. 调整依赖旧结构的测试（如按下标断言中间件的用例），`README.md`、`AGENTS.md` 更新架构描述。

## 端到端离线测试（假模型 + FakeModal + 假适配器）

| 场景 | 断言 |
| --- | --- |
| 派活 | 回合立即返回，回复末尾有回执；job 随后完成并投递 |
| 长任务中聊天 | 第二条消息在 job 结束前得到回复 |
| 插话（Q04） | `send_to_job` 后两条回执齐全，job 收到原话 |
| 长任务中建提醒（Q06） | 定时任务建成，job 不受影响 |
| 重发同一句（Q02） | 只有一个 job（分别测：上一回合已结束；重发被并进当前回合） |
| 一句话拆两个任务 | 两个 job 都建成 |
| 任务刚结束时插话 | 回执说明没转成，不会无声无息 |
| 先交可用版（W10） | `share_now` 的文件先投递，更新后的同名文件能再投递 |
| 追问结果 | 下一回合上下文里有 `<job_results>`，且只注入一次 |
| `/stop` | job 停止，沙箱命令被中断 |
| 网页停止按钮 | 只停回合，job 继续跑并交付 |
| job agent 装配失败 | 主管没有派活工具 |
| 模型实际看到的工具名 | 与期望集合相等（用生产同款 provider 标识的假模型记录） |

## 验收与汇报

全量检查全绿。汇报 commit hash、检查数字、提示词改动、偏差、遗留问题。
