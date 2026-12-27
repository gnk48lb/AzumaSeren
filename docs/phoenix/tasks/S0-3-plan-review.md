# S0-3 实施计划批复

结论：**按下面的修改批准实施**。与 `S0-3-remove-desktop.md` 或原计划冲突处，以本批复为准。以下结论在 `57dc162` 上核实过。

## 一、必须改

### 1. 保留知识库重建入口（任务卡的错误）

`main.py --rebuild` 是唯一能把 `config.REFRESH_COLLECTION` 置为 `True` 的地方（`config.py` 里写死 `False`）。删掉 `main.py` 就无法重建知识库和媒体库索引。

- 新增 `scripts/rebuild_knowledge.py`，写法照 `scripts/rebuild_av_graph.py`：`bootstrap.apply()`、脚本日志、置 `REFRESH_COLLECTION = True`、调用 `startup.run_global_database_init()`。
- `deploy/cloud/README.md`：“大鸡上永远不要运行 `main.py --rebuild`”改指新脚本；其他“先关掉 `main.py`”改成“先关掉会打开 Milvus Lite 的脚本”。
- `tests/smoke_cloud_assets.py` 里对应的断言同步改。
- `scripts/fix_lite_paths.py`、`scripts/verify_cloud_data.py` 里提到 `main.py` 的提示文本一并改。

### 2. 依赖：三个包只靠被删依赖带进来

| 包 | 原来源 | 缺了会怎样 | 处理 |
| --- | --- | --- | --- |
| `python-multipart` | `mcp` | `plugins/_web_app.py` 顶层导入它，Web 起不来 | 加为直接依赖 |
| `python-docx` | `browser-use` | `smoke_delivery_tools` 两个 docx 用例静默跳过 | 加进 `test` 依赖组 |
| `pypdf` | `browser-use` | 同一批用例需要 | 加进 `test` 依赖组 |

锁定时固定版本，否则 `pypdf` 会从 6 升到 7：

```bash
uv lock -P python-multipart==0.0.28 -P pypdf==6.9.1 -P lxml==6.1.0
```

实测结果应为只移除 221 个包，没有任何版本变化。之后按根目录 `requirements.txt` 文件头的命令重新生成它（计划漏了这个文件）。

### 3. 删东西之前，先给生产提示词加哈希钉

现有哈希只钉住 desktop 常量和不带 `web_read` 的版本。`CLOUD_*` 没有任何哈希，目前只靠和 `MEMBER_*` 做相对比对，删掉 `MEMBER_*` 后就没有字节级保护了。原计划“由 C5/C11 覆盖”不成立。

- 单独一个提交，放在删除之前：给 7 个 `CLOUD_*` 主提示词、`code_agent.CLOUD_CODE_PROMPT`、`code_agent.MEMBER_PROMPT` 钉 sha256，值从未改动的代码算出。受 `MODAL_BLOCK_NETWORK` 影响的两种取值都钉（照现有 `_patched` 写法）。
- `_PRE_SCHEDULED_SHA256`、`_PRE_SCHED_SECTION_SHA256` 保留。
- `SCHEDULED_MAIN_AGENT_PROMPT` 不改名。

### 4. 提交边界

原提交 3 和 4 合并：删代码和对应的测试改动放在一起，保证每个提交单独全绿。任务卡里的顺序会留下一个红提交，是卡的问题。

## 二、补进清单的遗漏

- `tests/live_magpie.py`：删掉导入 `browser_use` 的那一段。
- `tests/smoke_scheduled_agent.py`、`tests/smoke_lite_paths.py`：仍把 `DEPLOY_MODE` 钉为 `desktop`。改成 cloud 后实测 12 个用例全过。
- `tests/test_plugin_logging.py`：第 4 节测的是 `main.py`，删。
- `tests/_support.py`、`tests/test_logging_config.py`、`tests/test_cli_logger_logging.py`、`app/logging_config.py`：清掉关于导入 `main.py` 的注释和桩。
- `code_tools._run_code` 的 `workspace_hint`：只有被删的 Docker 版传 `True`，形参和分支一起删，改 `tests/smoke_file_delivery.py` 里那处调用（计划写的 `test_tools_logging.py` 不对）。

## 三、对待确认项的答复

1. `_is_error_content`：用 `bool(content.get("error"))`，`0`、空列表、空对象都算成功。计划里的 `not in (None, "", False)` 和另一种写法对 `0` 结果相反（`0 == False`）。
2. `DEPLOY_MODE` 警告与 `.env.example`：按计划。
3. 保留项：同意。`require_owner()` 删完后已没有调用方，保留可以，第 6 步再清。`knowledge_agent.SPEC` 保留。

## 四、流程

先推到分支 `s0-3`，CI 对分支推送也会跑，全绿后再合入 `main`。
