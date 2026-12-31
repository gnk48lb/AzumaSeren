"""工具调用预算与旧结果截断中间件 (所在层: L4)

两类保护：
1. 后台 job CodeAgent（build_budget_middleware）：沿用 ToolCallLimitMiddleware + ModelCallLimitMiddleware 两级止损。
2. 主管直调（DirectToolLimitMiddleware）：单个 after_model / aafter_model 节点统一强制 9 个只读信息工具的
   单工具软上限与合计 12 次软上限（exit_behavior="continue"）。
   合并成单个节点而不是 10 个 ToolCallLimitMiddleware 实例，避免每轮工具调用多占 10 个 superstep
   而在 AGENT_RECURSION_LIMIT=60 下第 5 轮就撞 GraphRecursionError（实测 10 个实例 5 轮需 73 步，1 个节点仅需 18 步）。
3. 旧结果截断（OldToolResultTruncationMiddleware）：仅在发给模型的请求副本里（wrap_model_call / awrap_model_call），
   把“最后一条没有 tool_calls 的 AI 消息”之前的长工具结果（9 个信息工具、2 个回溯工具、旧的 task）
   超过 2000 字的截到 1500 字并加尾部说明；不改 state，零额外图节点。

故意直接 import、不做 try/except ImportError 降级：限步保护悄悄失效，比启动失败更危险。
本模块只依赖 langchain 与 app.config，不得 import app.infra.models / app.knowledge / app.memory
（tests/smoke_architecture.py 的轻量导入测试会检查）。
"""

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Annotated, Any, NotRequired

from langchain.agents.middleware import (
    AgentMiddleware,
    AgentState,
    ModelCallLimitMiddleware,
    ModelRequest,
    ModelResponse,
    ToolCallLimitMiddleware,
)
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langgraph.channels.untracked_value import UntrackedValue
from langgraph.runtime import Runtime

from app import config

INFO_TOOL_NAMES = frozenset(
    {
        "rag",
        "web_search",
        "read_webpage_content",
        "av_graph_rag",
        "execute_sql",
        "search_places",
        "plan_route",
        "weather",
        "place_detail",
    }
)

DIRECT_TOOL_RUN_LIMITS: dict[str, int] = {
    "rag": 2,
    "web_search": 4,
    "read_webpage_content": 3,
    "av_graph_rag": 4,
    "execute_sql": 4,
    "search_places": 4,
    "plan_route": 5,
    "weather": 3,
    "place_detail": 5,
}
DIRECT_INFO_TOTAL_LIMIT = 12
_TOTAL_COUNT_KEY = "__info_total__"

OLD_TOOL_RESULT_TRUNCATE_NAMES = INFO_TOOL_NAMES | frozenset({"search_session_history", "get_session_events", "task"})
OLD_RESULT_TRIGGER_CHARS = 2000
OLD_RESULT_KEEP_CHARS = 1500
OLD_RESULT_SUFFIX = "…（旧结果已省略，需要细节请重新查询）"

_SOFT_LIMIT_MSG = (
    "Tool call limit exceeded. Do not call this tool again in this turn; "
    "answer using the results already gathered and note what could not be checked."
)


class DirectToolLimitState(AgentState[Any]):
    """主管直调工具软上限的每回合计数器（UntrackedValue 保证每次 ainvoke 从零开始，不跨回合累计）。"""

    direct_tool_call_count: NotRequired[Annotated[dict[str, int], UntrackedValue, PrivateStateAttr]]


class DirectToolLimitMiddleware(AgentMiddleware[DirectToolLimitState, Any, Any]):
    """单节点执行 9 个信息工具的单工具与合计软上限（exit_behavior="continue"）。"""

    state_schema = DirectToolLimitState  # type: ignore[assignment]

    def __init__(
        self,
        limits: Mapping[str, int] | None = None,
        *,
        total_limit: int = DIRECT_INFO_TOTAL_LIMIT,
    ) -> None:
        super().__init__()
        self.limits: dict[str, int] = dict(DIRECT_TOOL_RUN_LIMITS if limits is None else limits)
        self.total_limit = int(total_limit)

    def after_model(self, state: DirectToolLimitState, runtime: Runtime[Any]) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
        if last_ai is None or not last_ai.tool_calls:
            return None

        counts = dict(state.get("direct_tool_call_count") or {})
        total = counts.get(_TOTAL_COUNT_KEY, 0)
        blocked_msgs: list[ToolMessage] = []
        touched = False

        for tc in last_ai.tool_calls:
            name = str(tc.get("name") or "")
            tool_limit = self.limits.get(name)
            if tool_limit is None:
                continue
            touched = True
            per_count = counts.get(name, 0)
            if per_count >= tool_limit or total >= self.total_limit:
                blocked_msgs.append(
                    ToolMessage(
                        content=_SOFT_LIMIT_MSG,
                        tool_call_id=tc["id"],
                        name=name,
                        status="error",
                    )
                )
            else:
                counts[name] = per_count + 1
                total += 1

        if not touched:
            return None
        counts[_TOTAL_COUNT_KEY] = total
        update: dict[str, Any] = {"direct_tool_call_count": counts}
        if blocked_msgs:
            update["messages"] = blocked_msgs
        return update

    async def aafter_model(self, state: DirectToolLimitState, runtime: Runtime[Any]) -> dict[str, Any] | None:
        return self.after_model(state, runtime)


def build_direct_tool_limits() -> DirectToolLimitMiddleware:
    """每次返回新实例，防止共享中间件引用导致重复检查冲突。"""
    return DirectToolLimitMiddleware()


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "\n".join(parts)
    return ""


def truncate_old_tool_results(
    messages: Sequence[Any],
    *,
    target_names: Collection[str] = OLD_TOOL_RESULT_TRUNCATE_NAMES,
    trigger_chars: int = OLD_RESULT_TRIGGER_CHARS,
    keep_chars: int = OLD_RESULT_KEEP_CHARS,
    suffix: str = OLD_RESULT_SUFFIX,
) -> list[Any]:
    """纯函数：把“最后一条没有 tool_calls 的 AI 消息”之前的长工具结果截断（仅返回副本列表，不原地修改消息）。"""
    cutoff = -1
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if isinstance(m, AIMessage) and not (getattr(m, "tool_calls", None) or []):
            cutoff = i
            break
    if cutoff <= 0:
        return list(messages)

    allowed = frozenset(target_names)
    tc_names: dict[str, str] = {}
    for i in range(cutoff):
        m = messages[i]
        if isinstance(m, AIMessage):
            for tc in getattr(m, "tool_calls", None) or []:
                cid = tc.get("id")
                cname = tc.get("name")
                if cid and cname:
                    tc_names[str(cid)] = str(cname)

    out = list(messages)
    for i in range(cutoff):
        m = out[i]
        if not isinstance(m, ToolMessage):
            continue
        name = getattr(m, "name", None) or tc_names.get(str(getattr(m, "tool_call_id", "") or ""), "")
        if name not in allowed:
            continue
        text = _content_text(m.content)
        if len(text) > trigger_chars:
            out[i] = m.model_copy(update={"content": text[:keep_chars] + suffix})
    return out


def _truncate_request(request: ModelRequest) -> ModelRequest:
    messages = truncate_old_tool_results(request.messages)
    if len(messages) == len(request.messages) and all(a is b for a, b in zip(messages, request.messages, strict=True)):
        return request
    return request.override(messages=messages)


class OldToolResultTruncationMiddleware(AgentMiddleware):
    """仅在发给模型的瞬间截断旧回合的长工具结果，不改图状态、不增图节点。"""

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelResponse:
        return handler(_truncate_request(request))

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        return await handler(_truncate_request(request))


def build_old_tool_result_truncation_middleware() -> OldToolResultTruncationMiddleware:
    return OldToolResultTruncationMiddleware()


class ExemptToolCallLimitMiddleware(ToolCallLimitMiddleware):
    """允许豁免指定工具名的 ToolCallLimitMiddleware：豁免工具既不计入预算也不被拦截。"""

    def __init__(self, *, exempt_tools: Collection[str], **kwargs):
        super().__init__(**kwargs)
        self._exempt_tools = frozenset(exempt_tools)

    def _matches_tool_filter(self, tool_call: ToolCall) -> bool:
        if tool_call.get("name") in self._exempt_tools:
            return False
        return super()._matches_tool_filter(tool_call)


def tool_limit_for(name: str) -> int:
    """按名字取工具调用预算（供后台 CodeAgent 使用）；未登记的名字使用默认值。"""
    return config.SUBAGENT_TOOL_LIMITS.get(name, config.SUBAGENT_TOOL_LIMIT_DEFAULT)


def build_budget_middleware(
    max_tool_calls: int,
    *,
    model_call_limit: int | None = None,
    exempt_tools: Collection[str] = (),
) -> list:
    """返回 [软停止, 硬停止] 两个中间件（每次调用都返回新实例）。

    model_call_limit 默认为 max_tool_calls + 2；exempt_tools 非空时用子类跳过这些工具的计数与拦截。
    """
    if isinstance(max_tool_calls, bool) or not isinstance(max_tool_calls, int) or max_tool_calls < 1:
        raise ValueError(f"max_tool_calls 必须是 >= 1 的整数，收到: {max_tool_calls!r}")
    hard_limit = max_tool_calls + 2 if model_call_limit is None else model_call_limit
    if isinstance(hard_limit, bool) or not isinstance(hard_limit, int) or hard_limit < 1:
        raise ValueError(f"model_call_limit 必须是 >= 1 的整数，收到: {hard_limit!r}")
    soft: ToolCallLimitMiddleware
    if exempt_tools:
        soft = ExemptToolCallLimitMiddleware(
            exempt_tools=exempt_tools, run_limit=max_tool_calls, exit_behavior="continue"
        )
    else:
        soft = ToolCallLimitMiddleware(run_limit=max_tool_calls, exit_behavior="continue")
    return [
        soft,
        ModelCallLimitMiddleware(run_limit=hard_limit, exit_behavior="end"),
    ]
