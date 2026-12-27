# S0-3 删除 desktop / owner 本机路径

仓库 `gnk48lb/AzumaSeren`，前置：S0-2 已合入（`57dc162`）。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` §0、§19。

> 实施计划已审，批复见 `S0-3-plan-review.md`。与本卡冲突处以批复为准。

**本卡要求先交实施计划**：列出要删和要改的文件、要删改的测试及等价断言、验证步骤。计划贴给用户转架构师确认后再动代码。

## 目标

仓库只剩 cloud 形态。对 cloud 下的 QQ、Web 用户，行为完全不变。这是一次删除，不做顺手重构。

## 顺手收尾（单独一个提交，与删除分开）

`app/runtime/trace_recorder.py` 的 `_is_error_content`：
- 只有 `error` 值非空（不是 `None`、`""`、`False`）才算出错；
- 删掉 `ast.literal_eval` 回退（真实工具返回字典时内容是 JSON 字符串）；
- 测试里的 `dict_err` 用例换成 `{"result": 1, "error": null}` 应判为 `success`。

## 删除清单（以实际引用为准，删前逐个 grep）

- 专家：`app/agents/experts/{browser_agent,desktop_agent,file_agent}.py`
- 工具：`app/tools/{browser_tools,markitdown_tool}.py`
- 基础设施：`app/infra/{host_shell,mcp_service}.py`
- `app/infra/sandbox.py`：云端还在用里面的数据类（`modal_box.py` 引用 `OutputsResult, RunResult, SandboxFile, SandboxImage, SandboxUnavailable, StreamingBuffer`，`code_tools.py` 引用 `SandboxUnavailable`）。先挪到 `app/infra/sandbox_types.py`，再删掉 Docker 实现。
- `app/infra/browser_service.py`：`knowledge_tools.read_webpage_content` 还在用它的 Tavily 网页抓取。只保留云端用到的部分。
- `app/agents/experts/code_agent.py`、`app/tools/code_tools.py`：只留成员/云端工作台，删本机 Docker 版。
- `app/agents/orchestrator.py`、`app/services/chat_service.py`：删 owner 图、desktop 成员路径、MCP 初始化与关闭、本机沙箱和 host_shell 的中断/清理分支、desktop 专用启动断言。云端图的安全断言全部保留。
- 目录与文件：`mcp_servers/`、`mcp_servers.json`、`skills/`、`main.py`、`scripts/login_setup.py`、`deploy/sandbox/Dockerfile`。
- 依赖：`browser-use`、`docker`、`playwright`、`pyautogui`、`pyperclip`、`mcp`、`langchain-mcp-adapters`（确认没有其他引用）。`uv lock` 后应当只有移除，没有版本升级。
- 配置：desktop 专用项。`is_cloud_mode()` 的分支全部收掉；轨迹等处需要的字段保留常量 `"cloud"`；环境变量 `DEPLOY_MODE` 设成别的值时启动打一条警告。
- 提示词：删掉不再被引用的 owner / desktop 常量及其哈希基线；`CLOUD_*` 的文本一个字节都不改。
- 文档：`AGENTS.md`、`README.md`、`.env.example` 里失效的内容。README 只删改失效段落，不重写。

## 明确保留

- `deploy/sandbox/delivery/`、`requirements.txt`、`matplotlibrc`（Modal 镜像构建用）。
- HITL 审批管线、定时服务里的 CLI 分支（第 6 步再清）。
- `cli_logger`（它是全局日志助手，不只服务命令行）。
- `deploy/docker-compose.yml`、`deploy/cloud/`。

## 测试

- `tests/conftest.py` 目前把 `DEPLOY_MODE` 钉为 `desktop`，改为 cloud。架构师在 `57dc162` 上试跑过：只改这一行，共享道 11 个失败加 17 个错误（`smoke_orchestrator` 17 个错误；`smoke_cloud_mode` 6、`smoke_modal` 4、`smoke_delivery_tools` 1 个失败），隔离道全过。可据此估算工作量。
- 只测 owner 本机能力的用例删除；测到云端共用逻辑的用例改写保留。特别留意 `smoke_sandbox.py` 里是否有测数据类的用例。
- 每删一条结构或权限断言，写明由哪条云端断言覆盖；没有覆盖就补。
- 同步 `tests/_lanes.py` 的 `EXPECTED_CASES` 并注明原因。

## 验收

- 全量检查全绿；`grep -rn "is_cloud_mode\|host_shell\|mcp_service" app plugins` 无残留。
- 提交按“挪数据类 → 删代码与依赖 → 测试 → 文档”分开。

## 汇报

commit hash、删除的行数和依赖数、删掉的用例清单与对应的等价断言、偏差、遗留问题。
