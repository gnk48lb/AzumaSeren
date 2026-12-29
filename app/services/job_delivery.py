"""后台 job 结果交付循环、适配器协议与 Web 事件/产物发布 (所在层: L5)

契约见 docs/phoenix-contract.md §12、§15。
- 投递循环以 contextvars.Context() 空上下文启动，按 (job_id, id) 顺序串行处理到期 pending；
- 同一 job 内严格按 id 顺序：前面有仍在退避的 pending 时，后面的图片/文件不抢先；
- 瞬时错误按 5 / 30 / 120 秒退避重试 3 次后记 failed；永久错误直接 failed；
- 派活回合尚未结束时跳过该 job（从首次发现起最多等 60 秒，不阻塞其他 job），有推迟项时短间隔复查；
- dedupe / too_long / url_rejected 文字按定时任务规则改写一次后立即重发，图片和文件直接记 failed；
- 文字传给适配器前经 defang_file_names 处理本 job 的文件名；
- Web 产物发布复用 web_artifacts，事件幂等写入后回填 event_seq（不再广播临时 artifact 事件）。
"""

import asyncio
import base64
import contextvars
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal, Protocol, cast

from app import config
from app.infra import job_store, session_store
from app.services import scheduler_service, web_artifacts, web_hub
from app.utils import schedule_time
from app.utils.files import defang_file_names
from app.utils.text import URL_REGEX

logger = logging.getLogger(__name__)

_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (5.0, 30.0, 120.0)
_REWRITE_ERROR_KINDS = frozenset({"dedupe", "too_long", "url_rejected"})
_PARENT_TURN_WAIT_SECONDS = 60.0
_PARENT_TURN_POLL_SECONDS = 0.05
_IDLE_POLL_SECONDS = 30.0
_SHUTDOWN_WAIT_SECONDS = 5.0
_BATCH_LIMIT = 50


class DeliveryAdapter(Protocol):
    async def push_text(self, openid: str, text: str) -> None: ...
    async def push_image(self, openid: str, data: bytes) -> None: ...
    async def push_file(self, openid: str, filename: str, data: bytes, mime: str) -> None: ...


JobSseStatus = Literal["queued", "running", "succeeded", "failed", "cancelled"]


def _dispatch_on_loop(loop: asyncio.AbstractEventLoop | None, fn: Callable[[], None]) -> None:
    """若当前不在目标事件循环线程，则经 call_soon_threadsafe 投递；否则直接执行。"""
    if loop is None:
        fn()
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        fn()
        return
    try:
        loop.call_soon_threadsafe(fn)
    except RuntimeError:
        pass


def emit_job_sse(job: job_store.Job, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
    """向会话 SSE 订阅广播 job 临时事件（非致命）。"""
    status = job.status
    if status not in ("queued", "running", "succeeded", "failed", "cancelled"):
        return
    typed_status = cast(JobSseStatus, status)

    def _send() -> None:
        try:
            web_hub.get_hub().emit_job(
                job.user_id,
                job.session_id,
                job_id=job.id,
                number=job.number,
                title=job.title,
                status=typed_status,
                last_step=job.last_step,
            )
        except Exception as e:
            logger.warning(f"[job_delivery] 广播 job SSE 事件失败 job={job.id}: {type(e).__name__}")

    _dispatch_on_loop(loop if loop is not None else _service._loop, _send)


def emit_web_notice(
    user_id: str,
    session_id: str,
    text: str,
    *,
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Web 渠道过程回执：复用现有 notice SSE 事件（非致命）。"""

    def _send() -> None:
        try:
            web_hub.get_hub().emit_notice(user_id, session_id, text)
        except Exception as e:
            logger.warning(f"[job_delivery] 广播 web notice 失败: {type(e).__name__}")

    _dispatch_on_loop(loop if loop is not None else _service._loop, _send)


def _persist_and_emit_job_result_event(
    *,
    sessions: session_store.SessionStore,
    job: job_store.Job,
    event_key: str,
    event_status: str,
    text: str,
    file_names: list[str],
    web_images: Sequence[dict[str, Any]] = (),
    web_files: Sequence[dict[str, Any]] = (),
    persist_web_artifacts: bool = True,
    loop: asyncio.AbstractEventLoop | None = None,
) -> int | None:
    """幂等写入 job_result 事件；开启 Web 且有产物时先落盘写 descriptors，再回填 event_seq。

    不广播临时 artifact 事件：job_result 消息本身已携带产物描述符，回合外广播 artifact 会让网页常驻保存提示。
    重复写入同一 event_key 时直接返回 None，不产生重复事件或孤立产物。
    """
    if sessions.has_event_key(job.session_id, event_key):
        return None

    saved_items: list[Any] = []
    descriptors: list[dict[str, Any]] = []
    if persist_web_artifacts and config.WEB_ENABLED and (web_images or web_files):
        try:
            saved_items = web_artifacts.persist_output_items(job.session_id, job.user_id, web_images, web_files)
            descriptors = [web_artifacts.artifact_descriptor(art) for art in saved_items]
        except Exception as e:
            logger.warning(f"[job_delivery] 持久化 job 网页产物失败（非致命） job={job.id}: {type(e).__name__}")
            saved_items = []
            descriptors = []

    emitted_seq = sessions.emit_event(
        job.session_id,
        session_store.EVENT_JOB_RESULT,
        {
            "job_id": job.id,
            "number": job.number,
            "title": job.title,
            "status": event_status,
            "text": text,
            "file_names": file_names,
            "artifacts": descriptors,
        },
        key=event_key,
    )
    if emitted_seq is not None and saved_items:
        ids = [str(art.artifact_id) for art in saved_items if getattr(art, "artifact_id", None)]
        if ids:
            try:
                web_artifacts.bind_artifact_event_seq(ids, emitted_seq)
            except Exception as e:
                logger.warning(f"[job_delivery] 回填 job 产物 event_seq 失败 job={job.id}: {type(e).__name__}")
    return emitted_seq


def publish_job_result_event(
    *,
    sessions: session_store.SessionStore,
    job: job_store.Job,
    event_key: str,
    event_status: str,
    text: str,
    file_names: list[str],
    web_images: Sequence[dict[str, Any]] = (),
    web_files: Sequence[dict[str, Any]] = (),
    persist_web_artifacts: bool = True,
    loop: asyncio.AbstractEventLoop | None = None,
) -> int | None:
    """供 job_service._publish_batch 调用的 job_result 事件发布入口。"""
    return _persist_and_emit_job_result_event(
        sessions=sessions,
        job=job,
        event_key=event_key,
        event_status=event_status,
        text=text,
        file_names=file_names,
        web_images=web_images,
        web_files=web_files,
        persist_web_artifacts=persist_web_artifacts,
        loop=loop,
    )


def publish_held_job_artifacts(
    job_id: str,
    *,
    store: job_store.JobStore | None = None,
    sessions: session_store.SessionStore | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> bool:
    """把指定 job 的 held 文件/图片作为带产物的 job_result 事件发布（幂等键 job:<id>:held）。

    供 S1-5 的 /jobs resend（Web 来源）调用。
    返回 True 表示该 job 有 held 产物且事件已存在或本次成功发布；无 held 产物或任务不存在返回 False。
    """
    jstore = store if store is not None else job_store.get_job_store()
    sstore = sessions if sessions is not None else session_store.get_store()
    job = jstore.get_job(job_id)
    if job is None:
        return False
    held = [d for d in jstore.get_deliveries(job.id) if d.status == "held" and d.kind in ("image", "file")]
    if not held:
        return False

    event_key = f"job:{job.id}:held"
    if sstore.has_event_key(job.session_id, event_key):
        return True

    images: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    file_names: list[str] = []
    for item in held:
        if not item.blob_path:
            continue
        try:
            raw = jstore.read_blob(item.blob_path)
        except Exception as e:
            logger.warning(f"[job_delivery] 读取 held 产物失败 job={job.id} delivery={item.id}: {type(e).__name__}")
            continue
        if item.kind == "image":
            mime = item.mime or "image/png"
            b64 = base64.b64encode(raw).decode("ascii")
            images.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        else:
            name = item.filename or "file"
            mime = item.mime or "application/octet-stream"
            files.append({"name": name, "data": raw, "mime": mime})
            file_names.append(name)

    if not images and not files:
        return False

    text = f"已取回任务 #{job.number}「{job.title}」保存的文件。"
    _persist_and_emit_job_result_event(
        sessions=sstore,
        job=job,
        event_key=event_key,
        event_status="held",
        text=text,
        file_names=file_names,
        web_images=images,
        web_files=files,
        persist_web_artifacts=True,
        loop=loop,
    )
    return True


def _default_is_turn_active(turn_id: str) -> bool:
    from app.services import job_service

    return job_service.get_job_service().is_turn_active(turn_id)


class JobDeliveryService:
    """单后台任务的 job 投递循环（空 Context 启动，同用户与同 job 严格串行）。"""

    def __init__(self) -> None:
        self._adapter: DeliveryAdapter | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._listener_store: job_store.JobStore | None = None
        self._stopping = False
        self._clock: Callable[[], float] = time.time
        self._sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
        self._is_turn_active: Callable[[str], bool] = _default_is_turn_active
        self._parent_wait_seconds: float = _PARENT_TURN_WAIT_SECONDS
        self._waited_parent_turns: set[str] = set()
        self._parent_wait_deadlines: dict[str, float] = {}
        self._has_deferred = False

    def start(
        self,
        adapter: DeliveryAdapter,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        is_turn_active: Callable[[str], bool] | None = None,
        parent_wait_seconds: float = _PARENT_TURN_WAIT_SECONDS,
    ) -> None:
        loop = asyncio.get_running_loop()
        if self._task is not None and not self._task.done():
            return
        self._adapter = adapter
        self._loop = loop
        self._wake = asyncio.Event()
        self._stopping = False
        self._clock = clock
        self._sleep = sleep
        self._is_turn_active = is_turn_active if is_turn_active is not None else _default_is_turn_active
        self._parent_wait_seconds = max(0.0, float(parent_wait_seconds))
        self._waited_parent_turns.clear()
        self._parent_wait_deadlines.clear()
        self._has_deferred = False

        store = job_store.get_job_store()
        store.add_change_listener(self.notify)
        self._listener_store = store
        self._task = asyncio.create_task(
            self._run_loop(),
            name="job-delivery-loop",
            context=contextvars.Context(),
        )
        self._wake.set()

    async def shutdown(self, *, timeout: float = _SHUTDOWN_WAIT_SECONDS) -> None:
        self._stopping = True
        if self._listener_store is not None:
            self._listener_store.remove_change_listener(self.notify)
            self._listener_store = None
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=max(0.0, timeout))
            except (asyncio.CancelledError, TimeoutError, Exception):
                pass
        self._adapter = None
        self._wake = None
        self._loop = None
        self._waited_parent_turns.clear()
        self._parent_wait_deadlines.clear()
        self._has_deferred = False

    def notify(self) -> None:
        loop = self._loop
        wake = self._wake
        if loop is None or wake is None:
            return
        try:
            running: asyncio.AbstractEventLoop | None = None
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                wake.set()
            else:
                loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass

    async def _run_loop(self) -> None:
        while not self._stopping:
            try:
                wake = self._wake
                if wake is None:
                    return
                wake.clear()
                processed = await self.drain_due_once()
                if processed:
                    continue
                delay = self._next_wait_seconds()
                try:
                    await asyncio.wait_for(wake.wait(), timeout=delay)
                except TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[job_delivery] 投递循环异常（已忽略并继续）: {type(e).__name__}", exc_info=True)
                await self._sleep(0.5)

    def _next_wait_seconds(self) -> float:
        try:
            due_at = job_store.get_job_store().next_due_delivery_at()
        except Exception:
            return _PARENT_TURN_POLL_SECONDS if self._has_deferred else _IDLE_POLL_SECONDS
        if due_at is None:
            return _PARENT_TURN_POLL_SECONDS if self._has_deferred else _IDLE_POLL_SECONDS
        delay = min(_IDLE_POLL_SECONDS, max(0.05, due_at - self._clock()))
        if self._has_deferred:
            return min(delay, _PARENT_TURN_POLL_SECONDS)
        return delay

    def _should_defer_parent_turn(self, parent_turn: str) -> bool:
        """派活回合仍在进行且未超过 60 秒等待上限时返回 True（不原地睡，仅跳过该 job）。"""
        if not parent_turn or parent_turn in self._waited_parent_turns:
            return False
        if not self._is_turn_active(parent_turn):
            self._parent_wait_deadlines.pop(parent_turn, None)
            return False
        if self._parent_wait_seconds <= 0:
            self._parent_wait_deadlines.pop(parent_turn, None)
            self._waited_parent_turns.add(parent_turn)
            return False
        now = self._clock()
        deadline = self._parent_wait_deadlines.get(parent_turn)
        if deadline is None:
            deadline = now + self._parent_wait_seconds
            self._parent_wait_deadlines[parent_turn] = deadline
        if now < deadline:
            return True
        self._parent_wait_deadlines.pop(parent_turn, None)
        self._waited_parent_turns.add(parent_turn)
        logger.warning(f"[job_delivery] 等待派活回合结束超时 turn={parent_turn[:8]}，继续投递")
        return False

    async def drain_due_once(self) -> bool:
        """处理一轮到期投递（每 job 每次只取队头一条；派活回合进行中的 job 本轮跳过，不阻塞别的 job）。"""
        adapter = self._adapter
        if adapter is None or self._stopping:
            self._has_deferred = False
            return False
        store = job_store.get_job_store()
        due = store.list_due_deliveries(now=self._clock(), limit=_BATCH_LIMIT)
        if not due:
            self._has_deferred = False
            return False
        seen_jobs: set[str] = set()
        did_work = False
        deferred = False
        for item in due:
            if self._stopping:
                break
            if item.job_id in seen_jobs:
                continue
            seen_jobs.add(item.job_id)
            sent = await self._deliver_one(store, adapter, item)
            if sent is None:
                deferred = True
            else:
                did_work = True
        self._has_deferred = deferred
        return did_work

    def _rewrite_text_for_error(self, text: str, kind: str) -> str:
        if kind == "dedupe":
            return f"{text}\n[{schedule_time.fmt_local(self._clock())}]"
        if kind == "too_long":
            return text[: max(100, len(text) // 2)] + scheduler_service._TRUNCATED_SUFFIX
        return URL_REGEX.sub("（链接已省略）", text)

    async def _deliver_one(
        self,
        store: job_store.JobStore,
        adapter: DeliveryAdapter,
        item: job_store.JobDelivery,
    ) -> bool | None:
        """投递单条记录。返回 True 表示已尝试处理（无论成败），返回 None 表示因派活回合未结束而本轮跳过。"""
        job = store.get_job(item.job_id)
        if job is None:
            store.update_delivery_status(item.id, status="failed", attempts=item.attempts + 1, error="job not found")
            return True
        if job.channel != "chat" or not job.target_id:
            store.update_delivery_status(item.id, status="failed", attempts=item.attempts + 1, error="invalid target")
            return True

        if self._should_defer_parent_turn(job.parent_turn):
            return None
        if self._stopping:
            return False

        if item.kind == "text":
            raw_text = item.text or ""
            if not raw_text:
                store.update_delivery_status(item.id, status="sent", attempts=item.attempts + 1, sent_at=self._clock())
                return True
            file_names = [d.filename for d in store.get_deliveries(job.id) if d.kind == "file" and d.filename]
            sent_text = defang_file_names(raw_text, file_names)
            attempts = item.attempts
            adjusted: set[str] = set()
            while True:
                attempts += 1
                try:
                    await adapter.push_text(job.target_id, sent_text)
                except asyncio.CancelledError:
                    raise
                except scheduler_service.PushError as e:
                    if e.kind in _REWRITE_ERROR_KINDS:
                        if e.kind in adjusted:
                            self._handle_failure(store, job, item, kind=e.kind, error=str(e), attempts=attempts)
                            return True
                        adjusted.add(e.kind)
                        sent_text = self._rewrite_text_for_error(sent_text, e.kind)
                        logger.warning(
                            f"[job_delivery] 投递文字遇 {e.kind}，改写后立即重发 job={job.id} key={item.dedupe_key}"
                        )
                        continue
                    self._handle_failure(store, job, item, kind=e.kind, error=str(e), attempts=attempts)
                    return True
                except Exception as e:
                    self._handle_failure(
                        store, job, item, kind="transient", error=f"{type(e).__name__}: {e}", attempts=attempts
                    )
                    return True
                store.update_delivery_status(item.id, status="sent", attempts=attempts, sent_at=self._clock())
                logger.info(f"[job_delivery] 投递成功 job={job.id} key={item.dedupe_key} kind={item.kind}")
                return True

        try:
            if item.kind == "image":
                if not item.blob_path:
                    store.update_delivery_status(
                        item.id, status="failed", attempts=item.attempts + 1, error="missing blob_path"
                    )
                    return True
                try:
                    data = store.read_blob(item.blob_path)
                except (OSError, ValueError) as e:
                    store.update_delivery_status(
                        item.id,
                        status="failed",
                        attempts=item.attempts + 1,
                        error=f"blob unreadable: {type(e).__name__}",
                    )
                    return True
                await adapter.push_image(job.target_id, data)
            elif item.kind == "file":
                if not item.blob_path:
                    store.update_delivery_status(
                        item.id, status="failed", attempts=item.attempts + 1, error="missing blob_path"
                    )
                    return True
                try:
                    data = store.read_blob(item.blob_path)
                except (OSError, ValueError) as e:
                    store.update_delivery_status(
                        item.id,
                        status="failed",
                        attempts=item.attempts + 1,
                        error=f"blob unreadable: {type(e).__name__}",
                    )
                    return True
                await adapter.push_file(
                    job.target_id,
                    item.filename or "file",
                    data,
                    item.mime or "application/octet-stream",
                )
            else:
                store.update_delivery_status(
                    item.id, status="failed", attempts=item.attempts + 1, error=f"unknown kind: {item.kind}"
                )
                return True
        except asyncio.CancelledError:
            raise
        except scheduler_service.PushError as e:
            self._handle_failure(store, job, item, kind=e.kind, error=str(e))
            return True
        except Exception as e:
            self._handle_failure(store, job, item, kind="transient", error=f"{type(e).__name__}: {e}")
            return True

        store.update_delivery_status(item.id, status="sent", attempts=item.attempts + 1, sent_at=self._clock())
        logger.info(f"[job_delivery] 投递成功 job={job.id} key={item.dedupe_key} kind={item.kind}")
        return True

    def _handle_failure(
        self,
        store: job_store.JobStore,
        job: job_store.Job,
        item: job_store.JobDelivery,
        *,
        kind: str,
        error: str,
        attempts: int | None = None,
    ) -> None:
        total_attempts = (item.attempts + 1) if attempts is None else attempts
        if kind == "permanent" or kind in _REWRITE_ERROR_KINDS:
            store.update_delivery_status(item.id, status="failed", attempts=total_attempts, error=error)
            logger.warning(
                f"[job_delivery] 投递不可重试失败 job={job.id} key={item.dedupe_key} kind={kind} err={error}"
            )
            return
        if total_attempts <= len(_RETRY_BACKOFF_SECONDS):
            delay = _RETRY_BACKOFF_SECONDS[total_attempts - 1]
            store.update_delivery_status(
                item.id,
                status="pending",
                attempts=total_attempts,
                next_attempt_at=self._clock() + delay,
                error=error,
            )
            logger.warning(
                f"[job_delivery] 投递瞬时失败将重试 job={job.id} key={item.dedupe_key} "
                f"attempts={total_attempts} delay={delay}s"
            )
            return
        store.update_delivery_status(item.id, status="failed", attempts=total_attempts, error=error)
        logger.warning(
            f"[job_delivery] 投递重试耗尽记失败 job={job.id} key={item.dedupe_key} attempts={total_attempts}"
        )


_service = JobDeliveryService()


def get_delivery_service() -> JobDeliveryService:
    return _service


def start(
    adapter: DeliveryAdapter,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    is_turn_active: Callable[[str], bool] | None = None,
    parent_wait_seconds: float = _PARENT_TURN_WAIT_SECONDS,
) -> None:
    _service.start(
        adapter,
        clock=clock,
        sleep=sleep,
        is_turn_active=is_turn_active,
        parent_wait_seconds=parent_wait_seconds,
    )


async def shutdown(*, timeout: float = _SHUTDOWN_WAIT_SECONDS) -> None:
    await _service.shutdown(timeout=timeout)


def notify() -> None:
    _service.notify()


def reset_for_tests() -> None:
    global _service
    if _service._listener_store is not None:
        _service._listener_store.remove_change_listener(_service.notify)
    _service = JobDeliveryService()
