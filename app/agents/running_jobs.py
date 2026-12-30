"""主管运行中后台任务清单中间件 (所在层: L4)

契约见 docs/phoenix-contract.md §8、§13。
- 仅实现异步 awrap_model_call（不新增 before_*/after_* 图节点，不写 state，不原地修改消息对象）；
- 在每次模型调用前把当前会话进行中的后台任务拼成 <running_jobs> 块，追加到请求副本的最后一条 HumanMessage 末尾；
- 放在 VisionHydrationMiddleware 之后，兼容多模态 list content。
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import HumanMessage

from app.infra import job_store
from app.utils.context import get_request_context

logger = logging.getLogger(__name__)

_STATUS_LABELS = {
    "queued": "排队中",
    "running": "运行中",
}


def _escape_tag(text: str) -> str:
    return str(text or "").replace("</running_jobs>", "＜/running_jobs＞").replace("<running_jobs>", "＜running_jobs＞")


def _format_elapsed(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}秒"
    minutes, rem = divmod(sec, 60)
    if minutes < 60:
        return f"{minutes}分{rem}秒" if rem else f"{minutes}分钟"
    hours, rem_m = divmod(minutes, 60)
    return f"{hours}小时{rem_m}分" if rem_m else f"{hours}小时"


def format_running_jobs_block(jobs: list[job_store.Job], *, now: float | None = None) -> str:
    if not jobs:
        return ""
    ts = time.time() if now is None else float(now)
    lines = ["<running_jobs>", "当前会话正在进行或排队的后台任务（供回答进度、判断是否转达补充时参考）："]
    for job in jobs:
        label = _STATUS_LABELS.get(job.status, job.status)
        title = _escape_tag(job.title)
        parts = [f"#{job.number} [{label}] 「{title}」"]
        if job.status == "running" and job.started_at is not None:
            parts.append(f"已用 {_format_elapsed(ts - job.started_at)}")
        if job.status == "running" and job.last_step:
            parts.append(f"最近步骤：{_escape_tag(job.last_step)}")
        lines.append("- " + " | ".join(parts))
    lines.append("</running_jobs>")
    return "\n".join(lines)


def _append_to_last_human(messages: list[Any], block: str) -> list[Any]:
    if not block or not messages:
        return messages
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if not isinstance(msg, HumanMessage):
            continue
        content = msg.content
        if isinstance(content, str):
            new_content: Any = f"{content}\n\n{block}" if content else block
        elif isinstance(content, list):
            new_content = [*content, {"type": "text", "text": block}]
        else:
            new_content = f"{content}\n\n{block}"
        out = list(messages)
        out[idx] = msg.model_copy(update={"content": new_content})
        return out
    return messages


class RunningJobsMiddleware(AgentMiddleware):
    """每次发给主管模型前动态附上 <running_jobs>；只实现异步 wrap 钩子，不改图状态。"""

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        ctx = get_request_context()
        if ctx is None or ctx.is_scheduled or not ctx.user_id or not ctx.session_id:
            return await handler(request)
        try:
            active = await asyncio.to_thread(job_store.get_job_store().list_active_jobs, ctx.user_id)
            in_session = [j for j in active if j.session_id == ctx.session_id]
        except Exception as e:
            logger.warning(f"[running_jobs] 读取进行中任务失败（非致命）: {type(e).__name__}")
            return await handler(request)
        if not in_session:
            return await handler(request)
        block = format_running_jobs_block(in_session)
        new_messages = _append_to_last_human(list(request.messages), block)
        if new_messages is request.messages:
            return await handler(request)
        return await handler(request.override(messages=new_messages))


def build_running_jobs_middleware() -> RunningJobsMiddleware:
    return RunningJobsMiddleware()
