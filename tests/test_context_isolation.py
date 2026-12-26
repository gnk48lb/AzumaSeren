"""上下文隔离与默认 recursion_limit 回归测试（原生 pytest，共享道）。

记录并锁住两个与后台 job 架构直接相关的框架行为（见 docs/phoenix-contract.md §3、§7）：
  1. 在 LangGraph 节点里裸 asyncio.create_task() 会继承父回合的全部 ContextVar 与
     var_child_runnable_config；传 context=contextvars.Context() 时全部回到默认值且为 None。
  2. langchain.agents.create_agent 编译出的图自带 recursion_limit >= 1000，显式传入的值会覆盖它。
"""

import asyncio
import contextvars
from typing import Any, TypedDict

from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from app.runtime import outbox, progress, steering, trace_recorder
from app.services import chat_state
from app.utils import context, logctx


class _ParentState(TypedDict):
    done: bool


def _project_context_vars() -> list[tuple[str, contextvars.ContextVar[Any], Any, Any]]:
    """app/ 里全部 ContextVar：(名称, 对象, 默认值, 哨兵值)。"""
    return [
        ("outbox._outbox", outbox._outbox, None, [{"sentinel": "image"}]),
        ("outbox._file_outbox", outbox._file_outbox, None, {"a.txt": {"name": "a.txt"}}),
        ("progress._sink", progress._sink, None, object()),
        ("progress._channel", progress._channel, None, object()),
        ("steering._current", steering._current, None, object()),
        ("trace_recorder._current_trace", trace_recorder._current_trace, None, object()),
        ("chat_state._turn_source", chat_state._turn_source, "chat", "web"),
        ("chat_state._artifact_sink", chat_state._artifact_sink, None, object()),
        (
            "context._current",
            context._current,
            None,
            context.RequestContext(user_id="u-parent", session_id="s-parent", is_owner=True, raw_id="raw-parent"),
        ),
        ("logctx._session_id", logctx._session_id, None, "sid-parent"),
        ("logctx._user_id", logctx._user_id, None, "uid-parent"),
        ("logctx._turn", logctx._turn, None, "tparent"),
    ]


async def test_create_task_context_isolation_in_langgraph_node():
    specs = _project_context_vars()
    assert len(specs) == 12
    captured: dict[str, dict[str, Any]] = {}

    async def _snapshot(label: str) -> None:
        captured[label] = {
            "vars": {name: var.get() for name, var, _default, _sentinel in specs},
            "child_cfg": var_child_runnable_config.get(),
        }

    async def _parent_node(_state: _ParentState) -> dict[str, bool]:
        bare_task = asyncio.create_task(_snapshot("bare"))
        isolated_task = asyncio.create_task(_snapshot("isolated"), context=contextvars.Context())
        await asyncio.gather(bare_task, isolated_task)
        return {"done": True}

    builder = StateGraph(_ParentState)
    builder.add_node("spawn", _parent_node)
    builder.add_edge(START, "spawn")
    builder.add_edge("spawn", END)
    graph = builder.compile(checkpointer=InMemorySaver())

    tokens: list[tuple[contextvars.ContextVar[Any], contextvars.Token[Any]]] = []
    try:
        for _name, var, _default, sentinel in specs:
            tokens.append((var, var.set(sentinel)))
        await graph.ainvoke({"done": False}, config={"configurable": {"thread_id": "parent-thread-1"}})
    finally:
        for var, token in reversed(tokens):
            var.reset(token)

    bare = captured["bare"]
    isolated = captured["isolated"]

    # 裸 create_task 会继承父回合的全部 ContextVar 与 LangGraph 子运行配置
    for name, _var, _default, sentinel in specs:
        assert bare["vars"][name] is sentinel, f"裸任务应继承 {name}"
    assert bare["child_cfg"] is not None
    assert bare["child_cfg"].get("configurable", {}).get("thread_id") == "parent-thread-1"

    # 空 Context 启动的任务：全部项目 ContextVar 为默认值，且无父级 child config
    for name, _var, default, _sentinel in specs:
        assert isolated["vars"][name] == default, f"隔离任务中 {name} 应为默认值 {default!r}"
    assert isolated["child_cfg"] is None


class _OneToolThenDoneModel(BaseChatModel):
    called: bool = False

    @property
    def _llm_type(self) -> str:
        return "one-tool-then-done"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if not self.called:
            self.called = True
            msg = AIMessage(content="", tool_calls=[{"name": "inspect_limit", "args": {}, "id": "tc-1"}])
        else:
            msg = AIMessage(content="done")
        return ChatResult(generations=[ChatGeneration(message=msg)])


async def test_create_agent_default_recursion_limit_and_explicit_override():
    seen_limits: list[int | None] = []

    @tool
    def inspect_limit() -> str:
        """读取当前调用的 recursion_limit。"""
        cfg = var_child_runnable_config.get()
        seen_limits.append(cfg.get("recursion_limit") if cfg is not None else None)
        return "ok"

    default_graph = create_agent(_OneToolThenDoneModel(), tools=[inspect_limit])
    assert default_graph.config is not None
    assert default_graph.config["recursion_limit"] >= 1000
    await default_graph.ainvoke({"messages": [HumanMessage(content="check default")]})

    # 显式传入的值会覆盖图自带的默认值（后续 job 不能复用聊天路径的 60 步配置）
    override_graph = create_agent(_OneToolThenDoneModel(), tools=[inspect_limit])
    await override_graph.ainvoke(
        {"messages": [HumanMessage(content="check override")]},
        config={"recursion_limit": 60},
    )

    assert len(seen_limits) == 2
    assert seen_limits[0] is not None and seen_limits[0] >= 1000
    assert seen_limits[1] == 60
