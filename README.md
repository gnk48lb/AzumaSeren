# GNK48-Agent

基于 **deepagents** 与 **LangGraph** 构建的个人助理系统，提供 QQ 私聊（C2C）与网页聊天两个入口。当前仅以 `cloud` 形态运行：主 Agent 直接调用 9 个只读信息工具查资料、媒体与地图，把计算、数据分析、绘图和文件处理交给独立的 Modal 云端异步后台任务。

---

## 1. 项目简介

核心能力：

- **直调只读查询**：知识库（Milvus）、全网搜索（Tavily）、网页正文读取、媒体图谱（Neo4j）、只读数据库查询（MySQL）以及高德复合地图工具（搜索、路线、天气、详情）。
- **后台异步任务**：代码执行、数据处理、画图、文档转换与文件产出通过 `spawn_job` 派到后台独立任务运行，立即返回回执，完成后主动推送文字、图片和文件。
- **多用户隔离**：按身份区分管理员（`owner`）与普通成员（`member`），会话、长期记忆、定时任务和后台任务按用户隔离；共用同一张主图与云端沙箱路径。
- **交互增强**：运行中插话合并、主管原生识图、慢查询进度提示、QQ 文件接收与成品交付。
- **定时任务**：用自然语言创建一次性提醒或定时查询，由独立的只读定时图执行并经 QQ 主动推送。
- **网页聊天**：React + Vite + TypeScript 前端，通过 QQ 发送 `/web` 领取一次性登录码登录。

---

## 2. 架构与分层

### 2.1 分层规则（只能向下 import）

| 层 | 目录 | 职责 |
| --- | --- | --- |
| L5 Services | `app/services/` | 业务流程：`startup` / `chat_service`（门面）及拆出的 `chat_types` / `chat_state` / `chat_commands` / `chat_scheduled` / `chat_round` / `chat_steering` / `session_log` / `scheduler_service` / `task_commands` / `job_service` / `job_delivery` / `job_commands` / `web_auth` / `web_chat` / `web_artifacts` / `web_hub` / `web_contract` / `image_intake` / `file_staging` |
| L4 Agents | `app/agents/` | 编排与工作台：`prompts` / `orchestrator` / `budget` / `skills` / `job_agent` / `running_jobs` / `experts/code_agent` |
| L3 Tools | `app/tools/` | `*_tools.py`（含 `job_tools` / `job_report_tools`）工具与适配器、`amap/` |
| L2 Knowledge & Memory | `app/knowledge/`、`app/memory/` | 知识库检索与构建；跨会话长期记忆 |
| L1 Runtime & Infra | `app/runtime/`、`app/infra/` | 运行时辅助（`outbox` / `hitl` / `steering` / `progress` / `image_stash` / `turn_info` / `job_context` / `cli_logger` / `trace_recorder`）；基础设施（`models` / `sandbox_types` / `modal_sandbox`（门面与池）及拆出的 `modal_support` / `modal_box` / `session_store` / `schedule_store` / `job_store` / `web_store` / `sqlite_base` / `checkpointer` / `browser_service`（仅保留网页抓取）） |
| L0 Config & Utils | `app/config.py`、`app/utils/` | 全局配置；纯工具函数 |

补充约束（由 `tests/smoke_architecture.py` 校验）：

- 任何层均可导入 `app.config`，但只能写 `import app.config`；禁止 `from app.config import X`、裸 `import config` 与相对导入。
- 同层平级子包互不 import（`runtime` ↔ `infra`、`knowledge` ↔ `memory`）；`app/tools/*_tools.py` 之间、`app/agents/experts/*` 之间互不 import。
- `app/` 内部禁止 import `app.bootstrap` 与 `app.logging_config`；二者只在顶层入口（`bot.py`、运维脚本）调用，业务模块统一使用 `logging.getLogger(__name__)` 和 `app/utils/logctx.py` 的 `log_scope`。
- 除 `app/tools/amap/__init__.py` 外，子包 `__init__.py` 必须为空。

### 2.2 主图与 9 个只读信息工具

启动时只编译一张主图（`owner` 与 `member` 共用），不挂载任何同步委派工具或宿主机操作工具。

- **9 个只读信息工具**（主图与定时图均挂载）：
  - 资料组：`rag`（Milvus 检索，只回文字不附原图；命中原文件 ≤ 3000 字时返回整篇并去重，超长或缺失时退回片段）、`web_search`（Tavily 搜索）、`read_webpage_content`（只读网页正文；仅放行用户原话里发过的完整链接，定时任务仅看任务内容）。
  - 资料库组：`av_graph_rag`（Neo4j 媒体图谱）、`execute_sql`（MySQL 只读 `SELECT`）。
  - 地图组（高德 4 个复合工具，`app/tools/amap/composite.py`）：`search_places`、`plan_route`（公交自动取城市并规范线路方向）、`weather`、`place_detail`。返回紧凑 JSON，地点有歧义时返回 `ambiguous_place` 与候选。
- **主图其余工具**：`get_current_time`、会话回溯（`get_session_events` / `search_session_history`）；Modal 可用时加后台派活工具（`spawn_job` / `send_to_job` / `stop_job` / `list_jobs`）；`SCHEDULER_ENABLED=true` 时加定时管理工具（`create_scheduled_task` / `list_scheduled_tasks` / `cancel_scheduled_task`）。
- **预算与上下文保护**：`DirectToolLimitMiddleware`（`app/agents/budget.py`）在单节点里限制 9 个信息工具的单工具软上限与总计 12 次软上限；`OldToolResultTruncationMiddleware` 在发给模型的请求副本里截断已结束问答中的长工具结果，不写 state。启动断言校验编译后的工具集合。

### 2.3 后台异步任务（`spawn_job`）

代码执行、数据处理、画图、用户文件处理与成品生成由 `app/services/job_service.py`、`app/agents/job_agent.py` 和 `app/infra/job_store.py` 承担（接口细则见 `docs/phoenix-contract.md`）：

- **工作台与工具**：`job_agent` 复用 `app/agents/experts/code_agent.py` 装配，工具恰好 10 个（7 个沙箱文件工具（不含 `delete`）+ `execute_python_code` + `submit_report` + `share_now`）。模型调用 `JOB_MAX_TOOL_CALLS`（`submit_report` / `share_now` 不计入工具预算），模型硬停余量 `+8`。只读技能路由 `/skills/` 指向物理分离的 `skills_member/`。
- **隔离与串行**：每个后台任务以空 `contextvars.Context()` 启动并绑定独立 `turn_id = job.id`、`outbox`、`job_context` 和独立 `thread_id`。同一 `(user_id, session_id)` 同时最多运行 1 个沙箱任务，后来的排队执行；任务运行期间会钉住会话沙箱，防止被 LRU 驱逐。
- **中途补充**：用户补充要求时，主管调用 `send_to_job` 原子写入 `job_inbox`，`JobInboxMiddleware` 在步边界吸收并回执“已收到”。任务结束仍有未吸收补充时在结果末尾提示。
- **状态与交付**：任务状态保存在 `storage/jobs.db`，产物二进制保存在 `storage/job_files/`。`job_delivery` 单个后台循环按 `(job_id, id)` 顺序推送文字、图片和文件（QQ 走无 `msg_id` 主动推送，带按 openid ≥ 0.5 秒节流与退避重试；Web 写入持久事件 `job_result` 与临时 SSE 事件 `job`）。
- **回注与重启**：每次主图模型调用通过 `RunningJobsMiddleware` 在请求副本末尾附加 `<running_jobs>`；下一条用户消息到达时，把尚未消费的终态任务拼成 `<job_results>` 惰性注入。进程重启时，未完成的 `queued` / `running` 任务一律标为 `failed`（`process_restart`）并写通知，不自动续跑。

### 2.4 定时图与主动推送

`SCHEDULER_ENABLED=true` 时额外编译无人值守的定时任务图（工具恰好为 9 个信息工具 + `get_current_time`，无派活、回溯与定时管理工具），由 `app/services/scheduler_service.py` 调度并持久化在 `storage/schedules.db`。

- 支持 `reminder`（固定文案）与 `agent`（到点执行查询）两种模式，时间支持 `in_minutes`、`run_at` 与 5 段 `cron`。
- 业务时区由 `DEFAULT_TIMEZONE` 指定（默认 `Asia/Taipei`），时间计算见 `app/utils/schedule_time.py`。
- 连续失败达 `SCHEDULER_MAX_CONSECUTIVE_FAILURES` 后自动暂停；推送失败时按错误类型决定退避重试、改写重发或永久失败。

### 2.5 多用户与斜杠命令

- **身份**：QQ 官方私聊只提供 `user_openid`。命中 `.env` 中 `OWNER_USER_IDS` 的账号归一为 `owner`，其余为用户自己的 openid；角色不落库、每次现算，无法解析时按无权限处理。
- **通用命令**：`/new [标题]`、`/sessions [N]`、`/switch <序号|id前缀>`、`/archive [序号|id前缀]`（软删除并清理 checkpoint 与沙箱）、`/export [序号|id前缀]`（导出 `.md`）、`/reset`（清上下文、停本会话任务、销毁本会话沙箱）、`/stop`（停当前回合与本用户全部后台任务）、`/stop <编号>`（仅停指定任务）、`/whoami`、`/jobs`、`/jobs resend <编号>`、`/tasks [all|rm|del|pause|resume ...]`、`/web`、`/web off`。
- **管理员命令**（仅 `owner`）：`/users`、`/label <序号> <备注>`、`/block <序号|id>`、`/unblock <序号|id>`。

### 2.6 插话、识图、进度、文件、会话、日志与网页

- **运行中插话**（`app/runtime/steering.py`，`STEERING_ENABLED`）：同一用户上一条普通消息还在处理时，新普通消息写入事件日志并排队，由在途回合在步边界或发前复查并入，合并回复。
- **原生识图**（`app/services/image_intake.py`、`app/runtime/image_stash.py`）：图片下载后校验、按 EXIF 转正、缩放重编码为 JPEG，仅存进程内存（不进 SQLite），发给主管模型的一瞬间还原。
- **慢查询进度提示**（`app/runtime/progress.py`，`PROGRESS_ENABLED`）：仅由 9 个信息工具触发；经过 `PROGRESS_DELAY_SECONDS` 且主管仍在等待工具返回时才发送，提前结束或转入最终回答则撤销。
- **文件接收与交付**（`app/services/file_staging.py`、`app/utils/delivery.py`）：用户发来的文件直传 `(user_id, session_id)` 的 Modal 沙箱 `/work/uploads/`，宿主机不落盘；任务输出到 `/work/outputs/` 的图片与白名单文件自动收集交付，结束后轮转到 `/work/history/job-<n>/`。
- **会话与记忆**：会话、事件日志与挂起态存 `storage/sessions.db`，LangGraph checkpoint 存 `storage/checkpoints.db`。长期记忆按用户分 collection 存 Milvus（`owner` 用 `user_memory_v2`，其他用户带哈希后缀），只从用户原话抽取，任务结果不进记忆。
- **应用日志与轨迹**（`app/logging_config.py`、`app/runtime/trace_recorder.py`）：`bot.py` 默认写 `logs/bot.log`（按天切分，保留 30 天、总量 200 MB），每条带 `sid=` / `uid=` / `turn=`。结构化轨迹写 `logs/traces/YYYY-MM-DD/HHMMSS-<turn>.jsonl`（默认开启，含主回合与 `channel="job"` 后台任务）。查询工具：`scripts/log_view.py` 与 `scripts/trace_view.py`。
- **网页聊天**（`plugins/web.py`、`plugins/_web_app.py`、`app/services/web_*.py`、`web/`）：接口契约见 `docs/web_api_v1.md`。QQ 发 `/web` 签发 8 位一次性登录码（5 分钟有效），兑换 HttpOnly 会话 Cookie（默认 `__Host-gnk48_web`，30 天有效）。网页端“停止当前回合”按钮（`POST /api/stop`）只停当前回合及排队插话，不影响后台任务；输入框发 `/stop` 或 `/stop n` 与 QQ 一致。

---

## 3. 目录结构

```text
AzumaSeren/
├── bot.py                 # 生产入口（QQ + Web）
├── app/                   # 业务代码（L0–L5，见 2.1）
├── plugins/               # NoneBot2 接入层（chat.py / web.py / _web_app.py）
├── web/                   # 网页前端（React + Vite + TypeScript + Tailwind CSS）
├── scripts/               # 运维脚本（建库、校验、日志/轨迹查看、沙箱与镜像管理）
├── deploy/                # 部署与云端沙箱资产（deploy/cloud/、deploy/sandbox/）
├── skills_member/         # 云端沙箱只读技能（data-analysis / file-delivery / matplotlib-chart / pdf-toolbox）
├── tests/                 # 离线测试套件（shared + isolated）与 live_*.py
├── docs/                  # 接口文档（docs/web_api_v1.md 等）
└── data/ storage/ logs/   # 运行时数据与日志（均被 git 忽略）
```

---

## 4. 常用命令与配置

### 4.1 常用命令

```bash
uv sync --locked --group test                                # 同步依赖（生产部署去掉 --group test）
uv run python bot.py                                         # 启动 QQ + Web 服务
uv run --group test python tests/run_tests.py                # 跑全部离线测试（共享道 + 隔离道）
uv run --group test python tests/run_tests.py --cov          # 带语句覆盖率统计跑全量测试
uv run --group test python tests/run_tests.py --check-collection  # 核对旧 smoke 用例收集数
uvx ruff@0.17.7 check app plugins scripts tests bot.py       # Lint 检查
uvx ruff@0.17.7 format .                                     # 代码格式化（line-length 120）
uv run --group test --with mypy==2.4.1 mypy                  # 白名单类型检查
uv run python scripts/log_view.py --level WARNING --since 1h # 查看应用告警日志
uv run python scripts/trace_view.py list --since 1d          # 查看结构化轨迹列表
```

网页前端构建（需要 Node.js 24+，构建产物在 `web/dist/`）：

```bash
cd web && npm ci --ignore-scripts && npm run build
```

### 4.2 常用环境变量与模型角色

完整列表、默认值与取值范围见 `.env.example`（`tests/test_env_example.py` 确保与 `app/config.py` 同步）。

| 分类 | 变量 | 默认值 / 说明 |
| --- | --- | --- |
| 运行形态 | `DEPLOY_MODE` | 固定为 `cloud`（留空即可） |
| Magpie 网关 | `MAGPIE_BASE_URL` / `MAGPIE_API_KEY` / `MAGPIE_MODEL` | `http://127.0.0.1:3425` / `local` / `minimax-code/MiniMax-M3.1-Flash` |
| 可迁移角色 | `ORCHESTRATOR_LLM_*`、`WORKER_LLM_*`、`INGESTION_VLM_*` | `*_PROVIDER` 支持 `magpie` 或 `gemini`；分别用于主管图、后台任务工作台、知识库入库识图 |
| 固定 Gemini 角色 | `GEMINI_API_KEY`、`UTILITY_LLM_MODEL`、`EXTRACTOR_LLM_MODEL` | 轻量调用与记忆抽取固定 Gemini（默认 `gemini-3.5-flash-lite`） |
| 搜索与地图 | `AMAP_API_KEY`、`TAVILY_API_KEY`、`SILICON_FLOW_API_KEY` | 高德、Tavily 搜索与网页抓取、Embedding/Rerank 相关 |
| 数据服务 | `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` | `bolt://localhost:7687` / `neo4j` / `password`（生产用 `127.0.0.1`） |
| | `MYSQL_HOST` / `MYSQL_PORT` / `MYSQL_USER` / `MYSQL_PASSWORD` / `MYSQL_DATABASE` | `localhost` / `8964` / `root` / `8964` / `av_db`（生产建议只读账号） |
| | `MILVUS_DB_PATH` | `storage/gnk48_agent_collection.db` |
| 身份与并发 | `OWNER_USER_IDS`、`MAX_CONCURRENT_MEMBER_TURNS` | 逗号分隔的管理员 QQ openid；默认 `3` |
| Modal 沙箱 | `MODAL_DISABLED`、`MODAL_TOKEN_ID`、`MODAL_TOKEN_SECRET`、`MODAL_IMAGE_NAME` | 默认启用（需令牌）；镜像默认 `gnk48-python-ds:v3` |
| | `MODAL_MAX_SANDBOXES_PER_USER` / `MODAL_MAX_SANDBOXES_TOTAL` | 默认 `4` / `10`（至少留 1 个名额给其他会话上传文件） |
| | `MODAL_BLOCK_NETWORK`、`MODAL_INTERRUPT_MODE` | `false` / `soft`（可选 `terminate`） |
| 后台任务 | `JOB_MAX_RUNNING_PER_USER` / `JOB_MAX_QUEUED_PER_USER` / `JOB_MAX_RUNNING_GLOBAL` | `3` / `5` / `8`（实际并发受沙箱上限减 1 约束） |
| | `JOB_MAX_TOOL_CALLS` / `JOB_TIMEOUT_SECONDS` / `JOB_MAX_INBOX` / `JOB_REPORT_MAX_CHARS` | `40` / `1800` / `10` / `1500` |
| | `JOB_DAILY_MINUTES_PER_MEMBER` / `JOB_RETENTION_DAYS` / `JOBS_DB_PATH` / `JOB_FILES_DIR` | `0`（不限） / `14` / `storage/jobs.db` / `storage/job_files` |
| 定时与交互 | `SCHEDULER_ENABLED`、`DEFAULT_TIMEZONE`、`STEERING_ENABLED`、`PROGRESS_ENABLED` | `false`、`Asia/Taipei`、`true`、`true` |
| 文件与识图 | `CLOUD_FILE_DELIVERY_ENABLED`、`DELIVERY_MAX_FILE_MB`、`QQ_PASSIVE_REPLY_LIMIT`、`QQ_FILE_MAX_MB_OWNER`、`QQ_FILE_MAX_MB_MEMBER`、`QQ_IMAGE_MAX_MB` | `true`、`5`、`4`、`20`、`10`、`10` |
| 网页端 | `WEB_ENABLED`、`WEB_COOKIE_SECURE`、`WEB_TRUST_PROXY`、`WEB_DB_PATH` | `false`、`true`、`false`、`storage/web.db` |
| 日志与轨迹 | `APP_LOG_LEVEL`、`APP_LOG_FILE`、`APP_LOG_DIR`、`APP_LOG_RETENTION_DAYS`、`APP_LOG_MAX_TOTAL_MB`、`APP_LOG_THINKING`、`APP_TRACE` | 默认 `server` 为 `INFO` 落盘 `logs/bot.log`、30 天 / 200 MB、轨迹开启 |

---

## 5. 本地运行与依赖服务

1. **依赖服务**：
   - **Neo4j 5.26**（含 APOC 插件）与 **MySQL 8.4**（参考 `deploy/cloud/docker-compose.yml`；`deploy/docker-compose.yml` 提供本地 Neo4j 与 Milvus Standalone）。
   - **Milvus Lite**：进程内运行，无需单独容器；同一时刻只能有一个进程打开同一 Lite 目录。
   - **Magpie 网关**（可选，若使用 `gemini` provider 可跳过）：提供 Anthropic Messages 协议接口。
   - **Modal**：云端沙箱服务，在 `.env` 配置 `MODAL_TOKEN_ID` 与 `MODAL_TOKEN_SECRET`。
   - **外部 Key**：`GEMINI_API_KEY`、`AMAP_API_KEY`、`TAVILY_API_KEY` 等，以及 NoneBot QQ 配置（`QQ_BOTS`、`QQ_IS_SANDBOX` 等）。
2. **启动**：
   ```bash
   cp .env.example .env   # 填入密钥与连接参数
   uv sync --locked --group test
   uv run python bot.py
   ```
3. **本地开发网页端**：前端位于 `web/`，构建后 `bot.py` 在 `WEB_ENABLED=true` 时提供静态文件与 `/api/*`。本地非 HTTPS 调试需设 `WEB_COOKIE_SECURE=false`。

---

## 6. 知识库与媒体库维护

- **原文件必须齐全**：`data/source/` 下的知识库原文件必须完整保留并与 Milvus 元数据里的相对路径对应。检索命中时，工具会尝试读取原文件以返回短资料整篇或图片完整文字描述；若原文件缺失，只退回向量片段并在日志中打印 `WARNING`（`[knowledge_tools] 知识库原文件不存在，退回片段: ...`）。
- **常用维护脚本**：
  - `uv run python scripts/rebuild_knowledge.py`：强制重建 Milvus 知识库、BM25 与媒体库索引（耗费嵌入调用；云主机日常严禁运行）。
  - `uv run python scripts/migrate_to_mysql.py`：把 `data/graphrag/work.jsonl` 等数据导入 MySQL 三张表（需写权限账号，重复运行用 `INSERT IGNORE`）。
  - `uv run python scripts/rebuild_av_graph.py`：按 `data/graphrag/work.jsonl` 重建 Neo4j 媒体图谱（可重复运行）。
  - `uv run python scripts/fix_lite_paths.py [--db PATH] [--backup-dir DIR --write]`：将 Windows 生成的 Milvus Lite `manifest.json` 里的反斜杠路径转为正斜杠（复制到 Linux 后、任何进程打开前必须运行）。
  - `uv run python scripts/verify_cloud_data.py`：只读核对 `data/`、Milvus Lite、Neo4j、MySQL 与只读账号权限。
  - `uv run python scripts/manage_sessions.py` / `scripts/manage_memory.py` / `scripts/manage_modal_sandboxes.py` / `scripts/export_web_schema.py`：会话归档/恢复/删除、长期记忆管理、遗留沙箱清理、导出 Web API 契约 Schema。

---

## 7. 云端沙箱镜像

- 默认镜像为 `gnk48-python-ds:v3`（`MODAL_IMAGE_NAME`），依赖清单在 `deploy/sandbox/requirements.txt`，交付辅助脚本在 `deploy/sandbox/delivery/`（`mdconv.py`、`pdftool.py`、`office2md.py`、`safe_unzip.py`、样式与模板生成脚本）。
- 镜像需手动构建发布，运行时只调用 `Image.from_name`，绝不在运行时构建：
  ```bash
  uv run python scripts/build_modal_image.py --name gnk48-python-ds:v3
  uv run python scripts/build_modal_image.py --name gnk48-python-ds:v3 --check-only
  ```
- 若需回退镜像：只退绘图字体依赖可设 `MODAL_IMAGE_NAME=gnk48-python-ds:v2`；退回 `:v1` 时必须同时设 `CLOUD_FILE_DELIVERY_ENABLED=false`。

---

## 8. 测试与检查

- 离线测试分两道，定义在 `tests/_lanes.py`：共享道在同一个 pytest 进程内运行，隔离道每个文件单独起进程。
- 全量执行：`uv run --group test python tests/run_tests.py`；加 `--check-collection` 校验遗留 `smoke_*.py` 用例收集数；加 `--cov` 输出语句覆盖率并生成 `htmlcov/`。
- 单文件执行：`uv run --group test pytest tests/<文件>.py`（`tests/smoke_chat_service.py` 可加 `-n 4`）；隔离道文件需显式传入路径。
- `tests/live_*.py` 会产生真实网络调用、费用或消息发送，不在全量测试中，仅由人工运行。
- CI（`.github/workflows/ci.yml`）依次执行：`uv sync --locked --group test` → `ruff check` → `ruff format --check .` → `mypy` → `run_tests.py --check-collection` → `run_tests.py`。
- Windows 本机已知问题：`milvus-lite` 3.0 在 Windows 下可能报 `WinError 183`，导致 `tests/smoke_knowledge.py`（5 条）与 `tests/smoke_memory.py`（10 条）失败；以 Linux CI 结果为准。

---

## 9. 部署

云主机（Oracle Cloud ARM / Ubuntu 24.04 + Docker + systemd + Cloudflare Tunnel）的完整安装、数据同步、升级、回退与排错步骤见 [deploy/cloud/README.md](deploy/cloud/README.md)。

---

## 10. 已知限制

- 同一会话内后台任务排队串行执行（不同会话并行）；不支持同会话同时跑多个沙箱任务。
- 后台任务只能看到本回合原话、`brief`、近期对话摘要与 `/work/uploads/` 文件清单，看不到聊天直发图片、长期记忆或本回合主管查到的工具结果，也不自带搜索与读网页工具。
- QQ 私聊单条回复不支持 Markdown 渲染且会拒收部分链接，系统会去掉链接并对文件名做脱敏；被动回复条数有限，单轮最多交付 3 个文件、单文件默认上限 5 MiB。
- 云端沙箱不安装 LibreOffice，不支持生成 PPT、OCR 或 Word/PPT 转 PDF；沙箱闲置回收后 `/work/` 内文件丢失。
- 定时任务走只读定时图，不能运行代码或产出文件。
- 进程重启时正在运行或排队的后台任务不会自动续跑，会被标为失败并通知用户；`deploy/cloud/backup.sh` 冷备份时会短暂停服务，正在执行的后台任务同样会因此中断。
- 用户随聊天直接发送的图片仅暂存在进程内存里，服务重启或超时过期后历史消息不再可见原图。
- Milvus Lite 目录同一时刻仅允许一个进程打开，不支持多实例共享挂载。
