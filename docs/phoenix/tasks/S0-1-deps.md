# S0-1 隔离回归测试 + 依赖保守升级

仓库 `gnk48lb/AzumaSeren`，基线 `8cdfa70`。开工前读 `AGENTS.md` 和 `docs/phoenix-contract.md` §3、§7、§19。
本卡即已确认的计划，可直接实施；与代码现状冲突或需要超出范围时停下汇报。

## 第 1 步：先加回归测试（升级前就应通过）

新建 `tests/test_context_isolation.py`，不依赖网络和真实模型：

1. 用一个两节点内的 LangGraph 父图（带 `thread_id` 配置），在节点里启动子任务：
   - 裸 `asyncio.create_task()`：子任务能读到父回合设置的 ContextVar，且 `langchain_core.runnables.config.var_child_runnable_config.get()` 非 None（记录框架现状）。
   - `asyncio.create_task(coro, context=contextvars.Context())`：`app/` 里全部 ContextVar 都是默认值（用 `grep -rn "ContextVar(" app` 找全，当前 12 个），且 `var_child_runnable_config.get()` 为 None。
2. `langchain.agents.create_agent` 编译出的图自带 `recursion_limit >= 1000`；显式传入的值会覆盖它（提醒后续 job 不能复用聊天路径的 60 步配置）。

## 第 2 步：升级

```bash
uv lock -P langchain==1.6.0 -P langchain-core==1.9.4 -P langgraph==1.3.2 \
  -P langgraph-checkpoint==4.3.2 -P langgraph-checkpoint-sqlite==3.2.0 -P modal==1.7.0
uv sync --locked --group test
```

锁文件里应当只有这些变化：certifi、langchain、langchain-core、langchain-protocol、langgraph、langgraph-checkpoint、langgraph-checkpoint-sqlite、langgraph-prebuilt、langgraph-sdk、langsmith、modal，新增 meteorjson。
如果 deepagents、openai、anthropic、google-genai、mcp、browser-use、nonebot-adapter-qq 发生变化，停下汇报。`pyproject.toml` 不用改。

## 第 3 步：处理两个已知的上游行为变化

架构师已在本地验证过改法：

1. `tests/_fake_modal.py`：`Sandbox.create` 的允许参数名单里删掉 `network_file_systems`（modal 1.7.0 已移除；应用代码没有传它）。
2. `tests/test_trace_recorder.py::test_timeout_and_next_turn_repaired_tool_message_in_traces`：被取消的工具现在会记 `tool_error`（`error_type="CancelledError"`），所以 `turn_end.unended` 为空。断言改为：`slow_tool` 和 `task` 各有一条该类型的 `tool_error`。

顺带改 `scripts/trace_view.py`：`error_type == "CancelledError"` 不算“出错”（用户停止的回合不应被标红，超时回合已有 outcome 标记）。补一个对应用例。

## 验收

- `ruff check`、`ruff format --check`、`mypy`、`run_tests.py --check-collection`、`run_tests.py` 全绿。
- 两个提交：`test(context): …` 和 `chore(deps): …`。

## 汇报

commit hash、锁文件实际变化、全量检查数字、偏差、遗留问题。
