"""后台异步 job 的 CodeAgent 装配与收件箱中间件 (所在层: L4)

契约见 docs/phoenix-contract.md §8–§10。
复用 build_member_code_agent_runnable，叠加：
- 工具：原 8 个沙箱工具 + submit_report + share_now（恰 10 个，启动断言做集合相等比较）；
- 预算：工具上限 config.JOB_MAX_TOOL_CALLS（submit_report / share_now 豁免），模型调用硬停 = 该值 + 8；
- 中间件：JobInboxMiddleware 放在两个预算中间件之后（评审结论 1），撞到模型硬停时预算中间件先跳到结束，
  不会提前取走收件箱补充；submit_report 成功后直接 jump_to="end"。
"""

import asyncio
import logging
import os
from typing import Any

from deepagents.backends import CompositeBackend, StateBackend
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import HumanMessage

from app import config
from app.agents import prompts
from app.agents.experts import code_agent
from app.agents.skills import SKILLS_MEMBER_DIR, ReadOnlyFilesystemBackend
from app.infra import job_store, modal_sandbox
from app.runtime import job_context
from app.tools import job_report_tools

logger = logging.getLogger(__name__)

# 评审结论 2：job 的模型调用硬停余量（代码常量，不加环境变量）
JOB_MODEL_CALL_OVERHEAD = 8

JOB_BUDGET_EXEMPT_TOOLS = frozenset({"submit_report", "share_now"})

JOB_CODE_TOOL_NAMES = frozenset(
    {
        "execute_python_code",
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "grep",
        "execute",
        "submit_report",
        "share_now",
    }
)


def _format_user_update(texts: list[str]) -> str:
    body = "\n".join(t.strip() for t in texts if t and t.strip())
    return f"<user_update>任务进行中用户补充（按此调整，与原要求冲突时以此为准）：\n{body}\n</user_update>"


def _update_progress_safe(run: job_context.JobRun, tool_name: str, count: int) -> None:
    try:
        if job_store.get_job_store().update_progress(run.job_id, last_step=tool_name, tool_calls=count):
            run.on_progress(tool_name)
    except Exception as e:
        logger.debug(f"[job_agent] 更新任务进度失败 job={run.job_id}: {type(e).__name__}")


def _notify_inbox_received(run: job_context.JobRun) -> None:
    try:
        run.emit_notice("inbox_received", job_report_tools.INBOX_RECEIVED_NOTICE_TEMPLATE.format(number=run.number))
    except Exception as e:
        logger.warning(f"[job_agent] 发送已收到通知失败 job={run.job_id}: {type(e).__name__}")


class JobInboxMiddleware(AgentMiddleware):
    """后台 job 的收件箱吸收、提交后早停与工具进度记录中间件。

    必须放在两个预算中间件之后：撞到 ModelCallLimitMiddleware 硬停上限时预算中间件先 jump_to="end"，
    这里就不会再 drain_inbox，避免把从未送给模型的补充标为已吸收。
    """

    def _step_before_model(self, run: job_context.JobRun) -> dict[str, Any] | None:
        if run.report is not None:
            return {"jump_to": "end"}
        pending = job_store.get_job_store().drain_inbox(run.job_id)
        if not pending:
            return None
        _notify_inbox_received(run)
        text = _format_user_update([item.text for item in pending])
        return {"messages": [HumanMessage(content=text, name="user")]}

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        run = job_context.current()
        if run is None:
            return None
        return self._step_before_model(run)

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        run = job_context.current()
        if run is None:
            return None
        if run.report is not None:
            return {"jump_to": "end"}
        pending = await asyncio.to_thread(job_store.get_job_store().drain_inbox, run.job_id)
        if not pending:
            return None
        await asyncio.to_thread(_notify_inbox_received, run)
        text = _format_user_update([item.text for item in pending])
        return {"messages": [HumanMessage(content=text, name="user")]}

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        run = job_context.current()
        if run is not None:
            tool_call = getattr(request, "tool_call", {}) or {}
            tool_name = str(tool_call.get("name") or "")
            count = run.record_tool_call()
            _update_progress_safe(run, tool_name, count)
        return handler(request)

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        run = job_context.current()
        if run is not None:
            tool_call = getattr(request, "tool_call", {}) or {}
            tool_name = str(tool_call.get("name") or "")
            count = run.record_tool_call()
            await asyncio.to_thread(_update_progress_safe, run, tool_name, count)
        return await handler(request)


def _assert_job_code_build(build: code_agent.MemberCodeAgentBuild) -> None:
    """后台 job 的构建物断言（失败即关闭）：工具集恰为 10 个，后端与路由检查同 orchestrator._assert_vetted_code_build。"""
    if build.tool_names != JOB_CODE_TOOL_NAMES:
        raise RuntimeError(f"job agent 工具集不对: {sorted(build.tool_names)}")
    backend = build.backend
    if not isinstance(backend, CompositeBackend):
        raise RuntimeError("job agent 后端必须是 CompositeBackend")
    if not isinstance(backend.default, modal_sandbox.ModalRoutedSandbox):
        raise RuntimeError(f"job agent 默认后端必须是云端路由沙箱，实际是 {type(backend.default).__name__}")
    if set(backend.routes) != {"/skills/", "/_artifacts/"}:
        raise RuntimeError(f"job agent 路由不对: {sorted(backend.routes)}")
    skills = backend.routes["/skills/"]
    if not isinstance(skills, ReadOnlyFilesystemBackend):
        raise RuntimeError("job agent 的 /skills/ 必须是只读后端")
    if os.path.realpath(str(skills.cwd)) != os.path.realpath(SKILLS_MEMBER_DIR):
        raise RuntimeError("job agent 的 /skills/ 必须指向 skills_member/")
    if not isinstance(backend.routes["/_artifacts/"], StateBackend):
        raise RuntimeError("job agent 的 /_artifacts/ 必须是内存 state 后端")


def build_job_agent_runnable(
    llm: Any,
    *,
    checkpointer: Any = None,
    system_prompt: str | None = None,
    max_tool_calls: int | None = None,
) -> code_agent.MemberCodeAgentBuild:
    """装配后台 job 专用的 CodeAgent（工具 10 个、豁免汇报/分享、模型上限 = 工具上限 + 8、延迟交付箱措辞）。"""
    limit = config.JOB_MAX_TOOL_CALLS if max_tool_calls is None else max_tool_calls
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"max_tool_calls 必须是 >= 1 的整数，收到: {limit!r}")
    prompt = prompts.JOB_CODE_PROMPT if system_prompt is None else system_prompt
    build = code_agent.build_member_code_agent_runnable(
        llm=llm,
        system_prompt=prompt,
        checkpointer=checkpointer,
        max_tool_calls=limit,
        extra_tools=job_report_tools.build_job_report_tools(),
        post_budget_middleware=[JobInboxMiddleware()],
        budget_exempt_tools=JOB_BUDGET_EXEMPT_TOOLS,
        model_call_limit=limit + JOB_MODEL_CALL_OVERHEAD,
        deferred_delivery=True,
    )
    _assert_job_code_build(build)
    return build
