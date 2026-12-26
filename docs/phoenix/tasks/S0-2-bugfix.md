# S0-2 四个小 bug

仓库 `gnk48lb/AzumaSeren`，前置：S0-1 已合入（`ad2ebd8`）。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` §19，缺陷线索见 `docs/phoenix/baseline.md`。
本卡即已确认的计划，可直接实施。每个 bug 一个提交，各带一条能在改动前失败的测试。

## 开工前顺手清理（单独一个提交）

- `git rm phoenix-docs.zip`（交付包误提交到了仓库根目录）。
- `tests/_fake_modal.py` 顶部注释里的 `modal 1.6.4` 改成 `1.7.0`。

## A. 知识库来源被当成可读文件

现象：`app/tools/knowledge_tools.py` 把原始 `source_path`（Windows 反斜杠路径）拼进返回给模型的上下文，专家随后用 `read_file` 读它，连续失败。
根因：专家的虚拟文件系统里**根本没有知识库文件**，只改斜杠没用。

改法：
- 模型可见处的标签改成 `[来源：<文件名>]`：先把 `\` 换成 `/`，再取最后一段。同一返回值里其他出现完整路径的地方一并处理。打开文件用的内部路径（`_data_file`）不动。
- `rag` 工具说明加一句：来源文件名只用于说明出处，正文已在结果里；它不是可以用 `read_file` 打开的路径。
- 测试：带反斜杠路径的文档，输出里没有 `\` 和目录段。

## B. PDF 转 Markdown 的成品没有交付

`skills_member/pdf-toolbox/SKILL.md` 已写明默认输出到 `/work/tmp`，模型仍漏掉参数。把这条提到 `to-md` 小节开头，写成硬性要求：用户要的是 Markdown 文件时必须加 `--out-dir /work/outputs`，否则用户收不到。
只改 SKILL.md；不改 `deploy/sandbox/delivery/` 脚本（改它要重建 Modal 镜像）。

## C. 工具报错在轨迹里仍记 success

`app/runtime/trace_recorder.py` 的 `tool_end` 状态判定（`_unwrap_tool_output` 一带）改为：
- `error`：`ToolMessage.status == "error"`；或内容是带顶层 `error` 键的 dict（含能解析成这种 dict 的 JSON 字符串）；或字符串以 `Error:` 开头。
- `nonzero_exit`：`ToolMessage.artifact` 里有非 0 的 `exit_code`（deepagents 的 `execute` 带它），同时记录 `exit_code`。
- 其余仍为 `success`。

`scripts/trace_view.py` 显示退出码；“出错”标记只认 `error`，非 0 退出是写代码时的常态，不标红。

## D. `trace_view` 把正常回合判成“未结束”

根因：`app/services/chat_round.py` 在回合内 `create_task` 启动记忆提取，任务继承了本回合的轨迹上下文，它的模型调用被记进本回合，回合收尾时还没结束。

改法：
- 记忆提取改为 `asyncio.create_task(..., context=contextvars.Context())`，协程内只绑定日志用的 `user_id`，不绑定 turn id。保留现有的后台任务跟踪集合。
- `trace_view` 兼容旧轨迹：`unended` 里 `agent == "MemoryExtractor"` 的项忽略，它的调用不计入 LLM 次数。
- 测试：用慢速假提取器跑一个回合，该回合轨迹的 `unended` 和事件里都没有 `MemoryExtractor`。

## 验收与汇报

全量检查全绿（Windows 本机的已知失败见契约 §19，除此之外不得有失败）。汇报 commit hash、检查数字、偏差、遗留问题。
