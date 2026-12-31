"""主管侧后台任务派活工具：spawn_job / send_to_job / stop_job / list_jobs (所在层: L3)

契约见 docs/phoenix-contract.md §6、§11、§17（含 v1.6 评审修订）。
- 全部采用 async 协程工具（StructuredTool.from_function(coroutine=...)），直接在事件循环线程读取 turn_info
  和调用由 job_service 注入的取消/就绪回调（L3 不得 import L5）；
- stop_job 必须在事件循环线程调用 cancel_handler，以原子区分 cancelled / finalizing / not_active；
- 同一用户写任务库的工具（spawn_job / send_to_job）经按事件循环隔离的每用户 asyncio.Lock 串行化，
  防止同一条回复里并发工具调用绕过判重或把同一段原话写两遍；
- 用户原话原样保留换行与缩进（只去首尾空白），判重时合并空白比较，上限 job_store.REQUEST_TEXT_MAX_CHARS（20000）。
"""

import asyncio
import datetime
import logging
import re
import time
import weakref
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

from langchain_core.tools import StructuredTool

from app import config
from app.infra import job_store, modal_sandbox, session_store
from app.runtime import steering, turn_info
from app.utils.context import RequestContext, get_request_context

logger = logging.getLogger(__name__)

CancelStatus = Literal["cancelled", "finalizing", "not_active"]
CancelHandler = Callable[[str], CancelStatus]
ReadyCheck = Callable[[], bool]
PendingFilesWaiter = Callable[[str], Awaitable[None]]

_NOTE_MAX_CHARS = 4000
_SHORT_REQUEST_DEDUPE_CHARS = 8
_SANDBOX_GEN_TIMEOUT_SECONDS = 15.0
_UPLOAD_PATH_RE = re.compile(r"/work/uploads/([^\s/\\,;:!?\"'`<>()\[\]{}，。；：！？、“”‘’（）【】《》]+)")
_UNAVAILABLE_RECEIPT = "⚠️ 后台任务服务暂时不可用，这个任务没有开始。"
_STOP_UNAVAILABLE_TEXT = "⚠️ 后台任务服务暂时不可用，暂时无法停止任务。"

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

_cancel_handler: CancelHandler | None = None
_ready_check: ReadyCheck | None = None
_pending_files_waiter: PendingFilesWaiter | None = None
_user_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = weakref.WeakKeyDictionary()


def set_cancel_handler(handler: CancelHandler | None) -> None:
    """由 job_service.start() 注册、shutdown()/reset_for_tests() 清空。"""
    global _cancel_handler
    _cancel_handler = handler


def set_scheduler_ready_check(check: ReadyCheck | None) -> None:
    """由 job_service.start() 注册、shutdown()/reset_for_tests() 清空。"""
    global _ready_check
    _ready_check = check


def set_pending_files_waiter(waiter: PendingFilesWaiter | None) -> None:
    """由 job_service.start() 注册 file_staging.wait_for_pending、shutdown()/reset_for_tests() 清空。"""
    global _pending_files_waiter
    _pending_files_waiter = waiter


def _get_user_lock(user_id: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    bucket = _user_locks.get(loop)
    if bucket is None:
        bucket = {}
        _user_locks[loop] = bucket
    lock = bucket.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        bucket[user_id] = lock
    return lock


def collapse_ws(text: str) -> str:
    """合并连续空白，仅用于判重与包含比较；绝不用于改写存库的用户原话。"""
    return " ".join(str(text or "").split())


def build_request_text(inputs: Sequence[str]) -> str:
    """按契约 §6〔v1.6〕拼装本回合原话：只去首尾空白、保留换行与缩进，按合并空白去重，多条间空一行，超 20000 截断并注明。"""
    seen: set[str] = set()
    kept: list[str] = []
    for raw in inputs:
        part = str(raw or "").strip()
        if not part:
            continue
        key = collapse_ws(part)
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(part)
    return job_store.truncate_request_text("\n\n".join(kept))


def _dedupe_preserve_raw(inputs: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    kept: list[str] = []
    for raw in inputs:
        part = str(raw or "").strip()
        if not part:
            continue
        key = collapse_ws(part)
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(part)
    return kept


def _clean_title(title: str, request_text: str) -> str:
    clean = collapse_ws(title)
    if not clean:
        first_line = next((line.strip() for line in request_text.splitlines() if line.strip()), "")
        clean = collapse_ws(first_line) or "后台任务"
    return clean[: job_store.TITLE_MAX_CHARS]


def _format_elapsed(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}秒"
    minutes, rem = divmod(sec, 60)
    if minutes < 60:
        return f"{minutes}分{rem}秒" if rem else f"{minutes}分钟"
    hours, rem_m = divmod(minutes, 60)
    return f"{hours}小时{rem_m}分" if rem_m else f"{hours}小时"


def _caller(*, require_turn: bool) -> tuple[RequestContext | None, turn_info.TurnInfo | None, str]:
    ctx = get_request_context()
    if ctx is None:
        return None, None, "无法确定当前用户，已拒绝。"
    if ctx.is_scheduled:
        return None, None, "无人值守的定时任务不能操作后台任务。"
    if not ctx.user_id or not ctx.session_id:
        return None, None, "无法确定当前会话，已拒绝。"
    info = turn_info.current()
    if require_turn and info is None:
        return None, None, "当前回合上下文缺失，无法派发或转发后台任务。"
    return ctx, info, ""


def _parse_job_number(raw: int | str) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    text = str(raw or "").strip()
    if text.startswith("#"):
        text = text[1:].strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    num = int(text)
    return num if num >= 1 else None


def _is_duplicate_job(
    existing: job_store.Job,
    *,
    info: turn_info.TurnInfo,
    req_cmp: str,
    clean_title: str,
    clean_brief: str,
) -> bool:
    """按契约 §6〔v1.2〕〔v1.6〕〔v1.7〕判定是否重复派活。"""
    if collapse_ws(existing.request_text) != req_cmp:
        return False
    # 1) 别的回合派的：brief 相同（合并空白后比较）才算重复；
    #    原话合并空白后不足 8 个字（如“好”、纯图片消息）时还要 title 相同
    if existing.parent_turn != info.turn_id:
        if collapse_ws(existing.brief) != collapse_ws(clean_brief):
            return False
        if len(req_cmp) < _SHORT_REQUEST_DEDUPE_CHARS:
            return existing.title == clean_title
        return True
    # 2) 本回合派的，派出之后又并入了用户消息，且全都和派活前的某条相同
    spawn_idx = info.forwarded.get(existing.id)
    if spawn_idx is not None and spawn_idx < len(info.inputs):
        before_norms = {collapse_ws(x) for x in info.inputs[:spawn_idx] if x and x.strip()}
        after_items = [x for x in info.inputs[spawn_idx:] if x and x.strip()]
        if after_items and all(collapse_ws(x) in before_norms for x in after_items):
            return True
    # 3) 本回合派的，且 title 与 brief 完全相同（模型重复调用）
    if existing.title == clean_title and existing.brief == clean_brief:
        return True
    return False


def _read_spawn_seq(session_id: str) -> int:
    try:
        return session_store.get_store().last_seq(session_id)
    except Exception:
        return 0


def _local_midnight_ts() -> float:
    now = datetime.datetime.now()
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _extract_upload_names(brief: str) -> list[str]:
    """按出现顺序去重提取 brief 里引用的 /work/uploads/<文件名> 的文件名部分（去掉末尾句点）。"""
    seen: set[str] = set()
    names: list[str] = []
    for m in _UPLOAD_PATH_RE.finditer(brief):
        name = m.group(1).rstrip(".")
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _last_seen_user_seq(info: turn_info.TurnInfo) -> int:
    steer = steering.current()
    if steer is not None:
        return steer.consumed_seq
    return info.last_user_seq


def _read_post_reset_uploads(session_id: str) -> dict[str, session_store.SessionEvent]:
    """读取上次 session_reset 之后的 file_uploaded 事件，按 path 保留最新一条（保序）。"""
    limit = max(200, config.QQ_FILE_MAX_PER_SESSION * 2 + 50)
    events = session_store.get_store().get_last_events(
        session_id,
        limit=limit,
        types=(session_store.EVENT_FILE_UPLOADED, "session_reset"),
    )
    last_reset_seq = 0
    for ev in events:
        if ev.type == "session_reset":
            last_reset_seq = ev.seq
    latest: dict[str, session_store.SessionEvent] = {}
    for ev in events:
        if ev.type != session_store.EVENT_FILE_UPLOADED or ev.seq <= last_reset_seq:
            continue
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        path = payload.get("path")
        if isinstance(path, str) and path:
            latest.pop(path, None)
            latest[path] = ev
    return latest


async def _check_uploaded_files(ctx: RequestContext, info: turn_info.TurnInfo, clean_brief: str) -> str | None:
    """按契约 §6〔v1.8〕核对上传文件：中途新上传未提及（同一回合同一文件只拒一次）及 brief 中的过期路径。
    两种拒绝都不加用户回执。"""
    seen_seq = _last_seen_user_seq(info)
    brief_names = _extract_upload_names(clean_brief)
    try:
        post_reset = await asyncio.to_thread(_read_post_reset_uploads, ctx.session_id)
    except Exception as e:
        logger.warning(f"[job_tools] 读取上传文件记录失败（非致命，跳过核对）: {type(e).__name__}")
        return None

    unseen = [ev for ev in post_reset.values() if seen_seq > 0 and ev.seq > seen_seq]
    referenced_existing = [name for name in brief_names if f"/work/uploads/{name}" in post_reset]
    current_gen: str | None = None
    if unseen or referenced_existing:
        try:
            current_gen = await asyncio.wait_for(
                asyncio.to_thread(modal_sandbox.session_sandbox_generation, ctx.user_id, ctx.session_id),
                timeout=_SANDBOX_GEN_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.warning(f"[job_tools] 查询沙箱代次失败（非致命，按上传记录判断）: {type(e).__name__}")
            current_gen = None

    # 4a. 模型还没在清单里看到过的新上传文件（同一回合同一文件只拒一次）
    brief_paths = {f"/work/uploads/{name}" for name in brief_names}
    for ev in reversed(unseen):
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        path = str(payload.get("path") or "")
        if not path or path in brief_paths or path in info.warned_upload_paths:
            continue
        if current_gen is not None:
            gen = payload.get("gen")
            if not gen or gen != current_gen:
                continue
        name = str(payload.get("name") or "").strip() or path.rsplit("/", 1)[-1]
        info.warned_upload_paths.add(path)
        return f"本回合进行中用户又上传了 {name}（{path}）。要处理的是它，就用这个路径重新派活；不是就原样再派一次。"

    # 4b. brief 里出现的 /work/uploads/<文件> 必须是本会话上次 /reset 之后上传过、且沙箱代次与当前一致
    for name in brief_names:
        path = f"/work/uploads/{name}"
        ref_ev = post_reset.get(path)
        if ref_ev is None:
            return f"{name} 已经不在云端工作区，请让用户重新发一次，不要换别的文件顶替。"
        if current_gen is not None:
            payload = ref_ev.payload if isinstance(ref_ev.payload, dict) else {}
            gen = payload.get("gen")
            if not gen or gen != current_gen:
                return f"{name} 已经不在云端工作区，请让用户重新发一次，不要换别的文件顶替。"

    return None


async def _spawn_job(title: str, brief: str = "") -> str:
    ctx, info, err = _caller(require_turn=True)
    if ctx is None or info is None:
        return err

    if _ready_check is None or not _ready_check():
        turn_info.add_receipt(_UNAVAILABLE_RECEIPT)
        return "后台任务服务暂时不可用，这个任务没有开始。请如实告诉用户暂时无法开始。"

    clean_brief = str(brief or "").strip()
    if len(clean_brief) > job_store.BRIEF_MAX_CHARS:
        return (
            f"已拒绝：brief 长度为 {len(clean_brief)} 字，超过上限 {job_store.BRIEF_MAX_CHARS} 字。"
            "请精简到上限以内再调用 spawn_job（不要丢失关键约束和数据，或请用户把长数据作为文件上传）；"
            "这个任务没有开始。"
        )

    if _pending_files_waiter is not None:
        await _pending_files_waiter(ctx.user_id)

    req_text = build_request_text(info.inputs)
    req_cmp = collapse_ws(req_text)
    clean_title = _clean_title(title, req_text)
    store = job_store.get_job_store()

    async with _get_user_lock(ctx.user_id):
        active_all = await asyncio.to_thread(store.list_active_jobs, ctx.user_id)
        active_session = [j for j in active_all if j.session_id == ctx.session_id]

        # 1. 重复判定
        for existing in active_session:
            if _is_duplicate_job(
                existing,
                info=info,
                req_cmp=req_cmp,
                clean_title=clean_title,
                clean_brief=clean_brief,
            ):
                receipt = f"任务 #{existing.number}「{existing.title}」已经在处理中，没有重复开始。"
                turn_info.add_receipt(receipt)
                return f"没有新建任务：{receipt} 请简要告知用户已在处理中，不要重复调用 spawn_job。"

        # 2. 排队上限
        user_conc = config.effective_job_max_running_per_user()
        max_total = user_conc + max(0, int(config.JOB_MAX_QUEUED_PER_USER))
        if len(active_all) >= max_total:
            receipt = f"⚠️ 当前进行中或排队的任务已满（最多 {max_total} 个），这个任务没有开始。"
            turn_info.add_receipt(receipt)
            return f"已拒绝：{receipt} 请如实告诉用户等现有任务完成或先停止部分任务再试。"

        # 3. 每日分钟数上限（仅限成员，0 表示不限制）
        daily_minutes = max(0, int(config.JOB_DAILY_MINUTES_PER_MEMBER))
        if daily_minutes > 0 and not ctx.is_owner:
            used_seconds = await asyncio.to_thread(
                store.sum_user_seconds_since,
                ctx.user_id,
                _local_midnight_ts(),
            )
            if used_seconds >= daily_minutes * 60:
                receipt = f"⚠️ 今日后台任务时长已达上限（{daily_minutes} 分钟），这个任务没有开始。"
                turn_info.add_receipt(receipt)
                return f"已拒绝：{receipt} 请如实告诉用户明天再试。"

        # 4. 上传文件核对（契约 §6〔v1.8〕）：不加用户回执
        upload_err = await _check_uploaded_files(ctx, info, clean_brief)
        if upload_err is not None:
            return upload_err

        spawn_seq = await asyncio.to_thread(_read_spawn_seq, ctx.session_id)
        target_id = ctx.raw_id if info.channel == "chat" else ""
        try:
            job = await asyncio.to_thread(
                store.create_job,
                user_id=ctx.user_id,
                session_id=ctx.session_id,
                channel=info.channel,
                title=clean_title,
                request_text=req_text,
                brief=clean_brief,
                target_id=target_id,
                is_owner=ctx.is_owner,
                parent_turn=info.turn_id,
                spawn_seq=spawn_seq,
                kind="code",
            )
        except Exception as e:
            logger.warning(f"[job_tools] 创建后台任务失败: {type(e).__name__}")
            receipt = "⚠️ 创建后台任务失败，这个任务没有开始。"
            turn_info.add_receipt(receipt)
            return "创建后台任务失败，这个任务没有开始。请如实告诉用户稍后再试。"

        info.forwarded[job.id] = len(info.inputs)
        running_count = sum(1 for j in active_all if j.status == "running")
        will_queue = bool(active_session) or running_count >= user_conc

    if will_queue:
        receipt = f"📋 任务 #{job.number}「{job.title}」已排队，前面的任务做完后自动开始。"
        turn_info.add_receipt(receipt)
        return (
            f"已创建后台任务 #{job.number}「{job.title}」（当前已排队，前面任务完成后自动开始）。"
            "只回一句简短确认，系统会在末尾自动追加回执。"
        )
    receipt = f"📋 任务 #{job.number}「{job.title}」已开始处理，做完直接发给你。"
    turn_info.add_receipt(receipt)
    return (
        f"已创建后台任务 #{job.number}「{job.title}」（已开始处理，做完会直接发给用户）。"
        "只回一句简短确认，系统会在末尾自动追加回执。"
    )


async def _send_to_job(job_number: int, note: str = "") -> str:
    ctx, info, err = _caller(require_turn=True)
    if ctx is None or info is None:
        return err

    num = _parse_job_number(job_number)
    if num is None:
        return "任务编号必须是大于 0 的整数，这条补充没有转达。"

    clean_note = str(note or "").strip()
    if len(clean_note) > _NOTE_MAX_CHARS:
        return f"已拒绝：note 长度为 {len(clean_note)} 字，超过上限 {_NOTE_MAX_CHARS} 字，请缩短后重试；补充尚未转达。"

    store = job_store.get_job_store()
    async with _get_user_lock(ctx.user_id):
        job = await asyncio.to_thread(store.get_job_by_number, ctx.user_id, num)
        if job is None:
            return f"没有找到任务 #{num}，这条补充没有转达。"

        start_idx = info.forwarded.get(job.id, 0)
        new_parts = _dedupe_preserve_raw(info.inputs[start_idx:])
        if not new_parts:
            return f"本回合没有尚未转发的用户原话需要转给任务 #{job.number}，没有重复写入。"

        inbox_text = "\n\n".join(new_parts)
        if clean_note:
            inbox_text = f"{inbox_text}\n\n主管备注：{clean_note}"

        add_res = await asyncio.to_thread(store.add_inbox_item, job.id, inbox_text)
        if add_res.item is None:
            if add_res.reason == "ended":
                receipt = f"⚠️ 任务 #{job.number} 已经结束，这条补充没有转给它。"
            else:
                receipt = f"⚠️ 任务 #{job.number} 积压的补充太多，这条没有转达。"
            turn_info.add_receipt(receipt)
            return f"没有转达：{receipt} 请如实告诉用户这条补充没有转给任务 #{job.number}。"

        info.forwarded[job.id] = len(info.inputs)

    receipt = f"↪️ 已把你的补充转给任务 #{job.number}。"
    turn_info.add_receipt(receipt)
    return f"已把本回合的新补充转给任务 #{job.number}「{job.title}」。只回一句简短确认，系统会在末尾自动追加回执。"


async def _stop_job(job_number: int) -> str:
    ctx, _info, err = _caller(require_turn=False)
    if ctx is None:
        return err

    num = _parse_job_number(job_number)
    if num is None:
        return "任务编号必须是大于 0 的整数。"

    store = job_store.get_job_store()
    job = await asyncio.to_thread(store.get_job_by_number, ctx.user_id, num)
    if job is None:
        return f"没有找到任务 #{num}。"
    if job.is_terminal:
        return f"任务 #{job.number}「{job.title}」已经结束（{_STATUS_LABELS.get(job.status, job.status)}）。"
    if _cancel_handler is None:
        turn_info.add_receipt(_STOP_UNAVAILABLE_TEXT)
        return "后台任务服务暂时不可用，无法停止这个任务。请如实告诉用户。"

    # 必须在事件循环线程直接调用，不得放进 to_thread，否则无法原子区分收尾中（finalizing）
    status = _cancel_handler(job.id)
    if status == "cancelled":
        receipt = f"⏹️ 已停止任务 #{job.number}「{job.title}」。"
        turn_info.add_receipt(receipt)
        return f"已停止任务 #{job.number}「{job.title}」。只回一句简短确认，系统会在末尾自动追加回执。"
    if status == "finalizing":
        return f"任务 #{job.number}「{job.title}」已经在收尾，结果马上发出，没有发送“已停止”回执。"
    return f"任务 #{job.number}「{job.title}」已经结束。"


async def _list_jobs() -> str:
    ctx, _info, err = _caller(require_turn=False)
    if ctx is None:
        return err

    store = job_store.get_job_store()
    jobs = await asyncio.to_thread(store.list_user_jobs, ctx.user_id, recent_finished=5)
    if not jobs:
        return "你当前没有后台任务。"

    now = time.time()
    lines: list[str] = []
    for job in jobs:
        label = _STATUS_LABELS.get(job.status, job.status)
        parts = [f"#{job.number} [{label}] 「{job.title}」"]
        if job.status == "running" and job.started_at is not None:
            parts.append(f"已用 {_format_elapsed(now - job.started_at)}")
        elif job.is_terminal and job.started_at is not None and job.finished_at is not None:
            parts.append(f"用时 {_format_elapsed(job.finished_at - job.started_at)}")
        if job.status == "running" and job.last_step:
            parts.append(f"最近步骤：{job.last_step}")
        if job.status == "failed" and job.error_code:
            parts.append(f"原因：{_ERROR_LABELS.get(job.error_code, job.error_code)}")
        lines.append(" | ".join(parts))
    return "当前用户的后台任务：\n" + "\n".join(lines)


spawn_job = StructuredTool.from_function(
    coroutine=_spawn_job,
    name="spawn_job",
    description=(
        "把需要计算、数据分析、画图、处理用户上传文件或产出文件的任务交给后台异步任务。"
        "用户本回合原话和近期对话会由系统自动带给任务；你只需提供简短 title（≤40 字）"
        "和可选的 brief（≤4000 字：必要约束，以及原话里没有但任务必需的数据）。立即返回，不等待完成。"
    ),
)

send_to_job = StructuredTool.from_function(
    coroutine=_send_to_job,
    name="send_to_job",
    description=(
        "把本回合尚未转发过的用户原话补充给指定的运行中或排队中后台任务。"
        "只需传 job_number（任务编号，如 3）和可选的 note（≤4000 字，主管备注，或任务需要补充的数据）。"
    ),
)

stop_job = StructuredTool.from_function(
    coroutine=_stop_job,
    name="stop_job",
    description="停止当前用户指定的进行中后台任务。传入 job_number（任务编号）。",
)

list_jobs = StructuredTool.from_function(
    coroutine=_list_jobs,
    name="list_jobs",
    description="查看当前用户运行中、排队中以及最近 5 个已结束的后台任务（状态、用时、最近步骤、失败原因）。",
)

TOOLS = [spawn_job, send_to_job, stop_job, list_jobs]
