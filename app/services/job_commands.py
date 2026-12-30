"""/jobs 斜杠命令与后台任务文案辅助 (所在层: L5)

契约见 docs/phoenix-contract.md §11、§15。
- /jobs                  列出运行中、排队中、最近 5 个已结束的任务
- /jobs resend <编号>    重新获取任务结果（QQ 重排队；Web 发布 held 文件，已存在则提示）
全部回复为纯文本（QQ 不渲染 Markdown），且严格限定只能操作本用户的任务。
"""

import logging
import time
from collections.abc import Sequence

from app.infra import job_store, session_store
from app.services import job_delivery, job_service
from app.utils.identity import Identity

logger = logging.getLogger(__name__)

_USAGE = "用法：\n/jobs  查看后台任务\n/jobs resend <编号>  重新获取某个任务的结果"
_RESEND_USAGE = "用法：/jobs resend <任务编号>"
_EMPTY = "你现在没有后台任务。"
_LIST_HINT = "用 /stop <编号> 停止某个任务，/jobs resend <编号> 重新获取结果。"
_ERROR_TEXT = "后台任务命令暂时出错，请稍后再试。"

_STATUS_LABELS = {
    "queued": "排队中",
    "running": "运行中",
    "succeeded": "已完成",
    "failed": "失败",
    "cancelled": "已停止",
}

_ERROR_LABELS = {
    "model_reported": "未能完成",
    "budget": "步数用完",
    "timeout": "超时",
    "sandbox_unavailable": "沙箱不可用",
    "exception": "执行出错",
    "cancelled_by_user": "已停止",
    "shutdown": "服务停机中断",
    "process_restart": "服务重启中断",
}


def parse_job_number(raw: str) -> int | None:
    """解析任务编号（兼容 #n 写法）；非法或 ≤0 返回 None。"""
    text = (raw or "").strip()
    if text.startswith("#"):
        text = text[1:].strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    num = int(text)
    return num if num >= 1 else None


def status_label(status: str) -> str:
    return _STATUS_LABELS.get(status, status)


def format_elapsed(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}秒"
    minutes, rem = divmod(sec, 60)
    if minutes < 60:
        return f"{minutes}分{rem}秒" if rem else f"{minutes}分钟"
    hours, rem_m = divmod(minutes, 60)
    return f"{hours}小时{rem_m}分" if rem_m else f"{hours}小时"


def format_job_line(job: job_store.Job, *, now: float) -> str:
    label = status_label(job.status)
    parts = [f"#{job.number} [{label}] 「{job.title}」"]
    if job.status == "running" and job.started_at is not None:
        parts.append(f"已用 {format_elapsed(now - job.started_at)}")
    elif job.is_terminal and job.started_at is not None and job.finished_at is not None:
        parts.append(f"用时 {format_elapsed(job.finished_at - job.started_at)}")
    if job.status == "running" and job.last_step:
        parts.append(f"最近步骤：{job.last_step}")
    if job.status == "failed" and job.error_code:
        parts.append(f"原因：{_ERROR_LABELS.get(job.error_code, job.error_code)}")
    return " | ".join(parts)


def format_cancel_results(results: Sequence[tuple[job_store.Job, job_service.CancelResult]]) -> list[str]:
    """把取消结果列表转成给用户看的中文短句（区分已停止 vs 收尾中 vs 已结束）。"""
    lines: list[str] = []
    for job, status in results:
        if status == "cancelled":
            lines.append(f"⏹️ 已停止任务 #{job.number}「{job.title}」。")
        elif status == "finalizing":
            lines.append(f"任务 #{job.number}「{job.title}」已经在收尾，结果马上发出。")
        else:
            lines.append(f"任务 #{job.number}「{job.title}」已经结束。")
    return lines


def handle(arg: str, identity: Identity) -> str:
    """执行一条 /jobs 命令，返回纯文本回复。永不抛异常。"""
    parts = (arg or "").strip().split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    try:
        store = job_store.get_job_store()
        if sub == "":
            return _list_mine(store, identity)
        if sub == "resend":
            return _cmd_resend(store, identity, rest)
        return _USAGE
    except Exception as e:
        logger.error(f"[job_commands] /jobs 出错: {type(e).__name__}")
        return _ERROR_TEXT


def _list_mine(store: job_store.JobStore, identity: Identity) -> str:
    jobs = store.list_user_jobs(identity.user_id, recent_finished=5)
    if not jobs:
        return _EMPTY
    now = time.time()
    lines = [format_job_line(job, now=now) for job in jobs]
    return "你的后台任务：\n" + "\n".join(lines) + "\n" + _LIST_HINT


def _cmd_resend(store: job_store.JobStore, identity: Identity, rest: str) -> str:
    num = parse_job_number(rest)
    if num is None:
        return _RESEND_USAGE
    job = store.get_job_by_number(identity.user_id, num)
    if job is None:
        return f"没有找到任务 #{num}。"
    if job.is_active:
        return f"任务 #{job.number}「{job.title}」还在处理中，完成后会自动发给你。"
    if job.channel == "web":
        held = [d for d in store.get_deliveries(job.id) if d.status == "held" and d.kind in ("image", "file")]
        if not held:
            return f"任务 #{job.number}「{job.title}」的结果已经在对话记录里了。"
        sessions = session_store.get_store()
        event_key = f"job:{job.id}:held"
        if sessions.has_event_key(job.session_id, event_key):
            return f"任务 #{job.number}「{job.title}」的文件已经在对话里了，请向上翻看。"
        ok = job_delivery.publish_held_job_artifacts(job.id, store=store, sessions=sessions)
        if ok:
            return f"已把任务 #{job.number}「{job.title}」保存的文件发回原对话。"
        return f"任务 #{job.number}「{job.title}」没有可取回的文件，结果请查看对话记录。"

    count = store.requeue_deliveries(job.id, statuses=("failed", "held", "sent"))
    if count > 0:
        return f"正在重新发送任务 #{job.number}「{job.title}」的内容（共 {count} 条），请稍候。"
    deliveries = store.get_deliveries(job.id)
    if any(d.status == "pending" and not d.dedupe_key.startswith("notice:inbox_received:") for d in deliveries):
        return f"任务 #{job.number}「{job.title}」已经在发送队列中，请稍候。"
    return f"任务 #{job.number}「{job.title}」没有可重发的内容。"
