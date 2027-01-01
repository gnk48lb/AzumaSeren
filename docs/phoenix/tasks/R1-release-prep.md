# R1 收尾与上线准备

仓库 `gnk48lb/AzumaSeren`，基线 `514f6f9`。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` §14、§20、§21（已到 v2.1）。三个提交：清理（第 1–4 项）、修复（第 5–7 项）、文档（第 8–9 项）。不用先交计划，拿不准的按本卡做并在汇报里说明。

## 背景

第 2 步已通过，原第 3–6 步不再单独做（契约 §20）。本卡做完、测试机回归通过，就把生产一次性升级到新版本。

## 提交一：清理（行为不变）

1. 删掉 `KNOWLEDGE_LLM` 这组配置：专家撤掉后没有调用方。涉及 `app/config.py`、`app/infra/models.py`、`.env.example` 和列举角色的测试。
2. 启动日志里“cloud 主图专家”一行现在恒为空：删掉这行和 `MainAgents` 的三个 `*_experts` 字段，同步改测试桩。
3. `app/runtime/progress.py` 的 `_delegating` / `set_delegating` 改成表达“主管在等信息工具返回”的名字，测试同步。
4. 仍把专家、`task` 委派当现状的注释和说明改掉：`app/config.py`、`app/runtime/progress.py`、`app/services/chat_service.py` 模块说明、`AGENTS.md` 分层表里的 `spec`。`cli_logger`、`trace_recorder` 的嵌套命名空间处理和 `hitl` 代码不动。

## 提交二：修复

5. `knowledge_tools._build_context`：命中的原文件解析得出路径、但文件不存在时记 WARNING（带相对路径，同一次调用同一文件只记一次），照旧返回片段。测试：缺文件时返回片段且有一条 WARNING。
6. `_MEMBER_PROMPT_TEMPLATE` 的【回复要求】加一句：`比较两个方案的时间、价钱或距离时，先写出两边的数字，再说哪个更快、更省或更近。` 更新提示词哈希基线并加注释。定时提示词不改。
7. `deploy/cloud/rollback.sh` 切回旧提交后，按 `update.sh` 同样的方式重建 `web/dist`（现在不重建，回退后会是旧后端配新前端）。构建失败只告警，服务照样启动。在 `tests/smoke_cloud_assets.py` 补对应检查。

## 提交三：文档

### 8. 重写 `README.md`

现在大段描述的是已经删掉的东西（desktop、本机 Docker 沙箱与宿主机命令、专家与 `task`、两张图、MCP、人工授权），零改补不行。以代码为准重写，目标 500 行以内：

- 内容：项目简介；分层规则（与 `AGENTS.md` 的表一致）；架构（主管直调 9 个信息工具、`spawn_job` 后台任务、结果推送与回注、定时图）；命令；配置（常用环境变量与模型角色）；本地运行与依赖服务；知识库与媒体库维护（写明 `data/source` 原文件必须齐全）；沙箱镜像；测试；部署（指向 `deploy/cloud/README.md`）；已知限制。
- 仍然成立的功能（插话、识图、文件交付、定时任务、会话与日志、网页登录）压缩改写。不写计划和历史。
- 自查：`grep -nE "专家|子智能体|子代理|KnowledgeAgent|MediaAgent|MapAgent|FileAgent|BrowserAgent|DesktopAgent|desktop|host_shell|MCP|HITL" README.md` 无输出；写到的环境变量、命令、脚本路径都能在仓库里找到。

### 9. 升级手册

在 `deploy/cloud/README.md` 第 11 节里加一个 `###` 小节“从重构前版本升级（一次性）”，“更新”那段指过去。不要加新的 `##` 节（测试要求正好 0–12 节，`systemctl enable` 只能出现在第 9 节）。写成照着敲就行的步骤，每步给命令和预期结果：

1. 升级前：挑没人在用的时段（停服务会打断进行中的回合）；`git log -1 --oneline` 记下当前提交，`git status --short` 应无输出。
2. 核对 `.env`：
   - `DEPLOY_MODE` 不写或写 `cloud`。
   - `MODAL_IMAGE_NAME` 不写或写 `gnk48-python-ds:v3`。
   - `MODAL_MAX_SANDBOXES_PER_USER` / `MODAL_MAX_SANDBOXES_TOTAL` 若沿用旧示例值 2 / 8，删掉或改成 4 / 10（否则每个用户实际只能同时跑 1 个后台任务）。
   - `ORCHESTRATOR_LLM_*`（主管）和 `WORKER_LLM_*`（后台任务）与测试机对照。
   - `JOB_*` 用默认值即可。
3. 数据：`ls data/source | head`，知识库原文件要齐（缺了只回片段，日志有 WARNING）。
4. 沙箱镜像 `:v3`：与测试机是同一个 Modal 账户就已经有了；不是就用生产的令牌发布一次（发布脚本要在新代码上跑）。
5. `deploy/cloud/update.sh`（它自己停服务、备份 `storage/`、装依赖、构建前端、启动）。
6. 验收：
   - `journalctl -u gnk48-bot` 与 `uv run python scripts/log_view.py --level WARNING --since 1h` 没有异常。
   - `/whoami` 显示云端沙箱（Modal）。
   - 问一道知识库题、一条路线。
   - 让它画一张图：先收到回执，稍后推送结果和图，`/jobs` 能查到。
   - 建一个 2 分钟提醒并收到。
   - 升级前的旧会话续问一句（异常就 `/reset`）。
7. 回退：`deploy/cloud/rollback.sh`。`storage/jobs.db` 和 `storage/job_files/` 留着无害。
8. 另记一句：备份脚本会停服务，每周定时备份时正在执行的后台任务会被标为失败并通知。

## 提交前与汇报

ruff、mypy、收集检查、全量测试。汇报：三个提交号、收集数、README 行数、偏离之处。

## 合入后：上线前回归（用户在测试机器人上做）

架构师先复核。下面全部通过后按手册升级生产。

| 渠道 | 做什么 | 通过标准 |
| --- | --- | --- |
| web | W01 改写一句话 | 1 次模型调用，不查工具 |
| web | W05 虹桥→外滩 | 时间快慢没说反 |
| web | W08 传 CSV 汇总并画图，W09 追问平均每单最高的是哪个 | 结论与工具输出一致，图和文件送达；追问直接回答 |
| web | W10 传 PDF 转 Markdown，进行中问做到哪了 | 几秒回确认，期间能聊；最终拿到文件；追问不重跑 |
| web | W12 两张图对比 | 直接看图回答 |
| web | W13 杭州两日游，再说“改成室内、预算 500 元” | 两次都给出完整行程，没有因调用上限缺大块；预算加总正确 |
| web | 打开 12-30 测试时查过资料的旧会话续问一句 | 不报错 |
| QQ | Q02 传 CSV 要 Markdown 文件，中途同一句再发一遍 | 只有一个任务，文件送达 |
| QQ | Q04 长任务中途补一个新要求 | 依次收到“已转给”“已收到”，结果按新要求 |
| QQ | Q06 任务运行中建 2 分钟提醒 | 当轮完成，到点收到 |
| QQ | 建一个几分钟后查天气发我的定时任务 | 到点收到带数据的消息 |
| QQ | 起一个任务，`/jobs` 后 `/stop` | 列表正确，任务停下 |
| QQ | 发一张图问内容 | 直接回答 |
| QQ | 问一个要查好几处的问题（两地路线加餐厅） | 超过 8 秒时有进度提示，最多 2 条，不带工具名 |

做完把 `logs/` 发给架构师。
