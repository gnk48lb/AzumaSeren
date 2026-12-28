"""后台 job 侧工具：submit_report / share_now (所在层: L3)

契约见 docs/phoenix-contract.md §9、§10。
工具只读 outbox / job_context / job_store，绝不直接发消息、写事件日志或 import L5；
一切对外发布均通过 JobRun 上由 job_service 注入的回调完成。
"""

import base64
import binascii
import hashlib
import logging
from typing import Any, Literal

from langchain_core.tools import StructuredTool

from app import config
from app.infra import job_store
from app.runtime import job_context, outbox

logger = logging.getLogger(__name__)

INBOX_RECEIVED_NOTICE_TEMPLATE = "✅ 任务 #{number} 已收到你的补充。"
_SHARE_NOTE_MAX_CHARS = 500


def _parse_report_status(raw: str) -> Literal["done", "partial", "failed"] | None:
    val = str(raw or "done").strip().lower()
    if val == "done":
        return "done"
    if val == "partial":
        return "partial"
    if val == "failed":
        return "failed"
    return None


def image_item_sha256(item: dict[str, Any]) -> str:
    """计算 outbox 图片项的稳定 sha256（优先按 data URI 解码后的原始字节）。"""
    image_url = item.get("image_url")
    url = image_url.get("url", "") if isinstance(image_url, dict) else ""
    if isinstance(url, str) and "," in url and url.lower().startswith("data:"):
        b64 = url.split(",", 1)[1]
        try:
            return hashlib.sha256(base64.b64decode(b64, validate=False)).hexdigest()
        except (binascii.Error, ValueError):
            pass
    raw = str(url if isinstance(url, str) else item).encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()


def file_item_key(item: dict[str, Any]) -> tuple[str, str]:
    """返回 outbox 文件项的去重键 (filename, content_sha256)。"""
    name = str(item.get("name") or "")
    data = item.get("data")
    if isinstance(data, (bytes, bytearray, memoryview)):
        digest = hashlib.sha256(bytes(data)).hexdigest()
    else:
        digest = hashlib.sha256(str(data or "").encode("utf-8", errors="replace")).hexdigest()
    return name, digest


def _normalize_str_list(items: list[str] | None, *, max_items: int, max_chars: int) -> tuple[str, ...]:
    if not items:
        return ()
    out: list[str] = []
    for raw in items:
        clean = str(raw or "").strip()
        if not clean:
            continue
        out.append(clean[:max_chars])
        if len(out) >= max_items:
            break
    return tuple(out)


def _format_user_update(texts: list[str]) -> str:
    body = "\n".join(t.strip() for t in texts if t and t.strip())
    return f"<user_update>任务进行中用户补充（按此调整，与原要求冲突时以此为准）：\n{body}\n</user_update>"


def _submit_report(
    user_reply: str,
    status: Literal["done", "partial", "failed"] = "done",
    key_points: list[str] | None = None,
    unverified: list[str] | None = None,
) -> str:
    run = job_context.current()
    if run is None:
        return "错误：当前不在后台任务上下文中，无法提交汇报。"
    if run.report is not None:
        return "汇报已接收，无需重复提交。"

    clean_status = _parse_report_status(status)
    if clean_status is None:
        return "错误：status 必须是 done、partial 或 failed。"

    pending = job_store.get_job_store().drain_inbox(run.job_id)
    if pending:
        try:
            run.emit_notice("inbox_received", INBOX_RECEIVED_NOTICE_TEMPLATE.format(number=run.number))
        except Exception as e:
            logger.warning(f"[job_report] 发送已收到通知失败 job={run.job_id}: {type(e).__name__}")
        update_block = _format_user_update([item.text for item in pending])
        return (
            "提交暂未接收：任务收件箱里有尚未处理的用户补充（已标记为已收到）。"
            "请先按以下补充完成调整或核对，再重新调用 submit_report 提交：\n\n"
            f"{update_block}"
        )

    clean_reply = str(user_reply or "").strip()
    if not clean_reply and clean_status != "failed":
        return "错误：user_reply 不能为空，请写明给用户看的最终回复。"
    clean_reply = clean_reply[: config.JOB_REPORT_MAX_CHARS]
    clean_points = _normalize_str_list(
        key_points,
        max_items=job_context.REPORT_MAX_KEY_POINTS,
        max_chars=job_context.REPORT_KEY_POINT_MAX_CHARS,
    )
    clean_unverified = _normalize_str_list(
        unverified,
        max_items=job_context.REPORT_MAX_UNVERIFIED,
        max_chars=job_context.REPORT_UNVERIFIED_MAX_CHARS,
    )
    report = job_context.JobReport(
        user_reply=clean_reply,
        status=clean_status,
        key_points=clean_points,
        unverified=clean_unverified,
    )
    if not run.try_set_report(report):
        return "汇报已接收，无需重复提交。"
    return "汇报已接收，任务即将结束并交付给用户。"


def _share_now(note: str = "") -> str:
    run = job_context.current()
    if run is None:
        return "错误：当前不在后台任务上下文中，无法分享产物。"

    deny = run.try_begin_share()
    if deny == "finalizing":
        return "任务正在收尾，产物会随最终结果一起交付，无需再调用 share_now。"
    if deny == "limit":
        return (
            f"已达到中途分享上限（每个任务最多 {job_context.MAX_SHARE_CALLS} 次），其余产物会在任务结束时随汇报交付。"
        )

    consumed = False
    try:
        raw_images = run.current_images() if run.has_named_images() else outbox.current()
        raw_files = outbox.current_files()
        image_pairs = [(image_item_sha256(item), item) for item in raw_images]
        file_pairs = [(file_item_key(item), item) for item in raw_files]
        new_images, new_files = run.filter_unshared(image_pairs, file_pairs)
        if not new_images and not new_files:
            return "自上次分享以来没有新的可交付图片或文件（未消耗分享次数）。"

        clean_note = str(note or "").strip()[:_SHARE_NOTE_MAX_CHARS]
        ok, count = run.publish_artifacts(clean_note, new_images, new_files)
        if not ok or count <= 0:
            return "当前未能分享新产物（任务可能已进入收尾或暂时无新增内容），请继续完成或调用 submit_report。"
        consumed = True
        used = run.share_count + 1  # end_share 即将递增
        remaining = max(0, job_context.MAX_SHARE_CALLS - used)
        return f"已将 {count} 个新产物提交交付（本任务已分享 {used}/{job_context.MAX_SHARE_CALLS} 次，剩余 {remaining} 次）。"
    except Exception as e:
        logger.warning(f"[job_report] share_now 回调失败 job={run.job_id}: {type(e).__name__}")
        return "分享产物时出错（未消耗分享次数），产物将在任务结束时随汇报交付。"
    finally:
        run.end_share(consumed=consumed)


def build_job_report_tools() -> list[StructuredTool]:
    """构建后台 job 专用的汇报与中途分享工具（恰好 2 个）。"""
    return [
        StructuredTool.from_function(
            func=_submit_report,
            name="submit_report",
            description=(
                "提交后台任务的最终汇报并结束任务。user_reply 是用户直接看到的文字（QQ 用纯文本、尽量 500 字内；"
                "Web 可用 Markdown，不要写沙箱路径或内部过程）。status 可选 done / partial / failed；"
                "key_points（最多 10 条、每条 ≤200 字）供后续对话引用；unverified（最多 5 条）列未核实事项。"
                "若收件箱还有未处理的用户补充，提交会被退回并附带补充内容，请你处理后再重新提交。"
            ),
        ),
        StructuredTool.from_function(
            func=_share_now,
            name="share_now",
            description=(
                "立即把自上次分享以来新增或修改过的图片/文件交付给用户（每个任务最多 2 次，没有新产物不消耗次数）。"
                "可选填写简短 note 说明这一版包含什么。"
            ),
        ),
    ]
