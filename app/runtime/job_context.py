"""后台异步 job 的运行时上下文与汇报槽位 (所在层: L1，只用标准库)

契约见 docs/phoenix-contract.md §7、§9–§11。
由 job_service 在空 contextvars.Context() 里显式 bind()，供 job_report_tools 与 JobInboxMiddleware 使用；
工具与中间件不直接发布消息或写事件，一律调用 JobRun 上由 job_service 注入的两个回调。
"""

import contextvars
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

ReportStatus = Literal["done", "partial", "failed"]

MAX_SHARE_CALLS = 2
REPORT_MAX_KEY_POINTS = 10
REPORT_KEY_POINT_MAX_CHARS = 200
REPORT_MAX_UNVERIFIED = 5
REPORT_UNVERIFIED_MAX_CHARS = 200

PublishArtifactsFn = Callable[[str, list[dict[str, Any]], list[dict[str, Any]]], tuple[bool, int]]
EmitNoticeFn = Callable[[str, str], None]
OnProgressFn = Callable[[str], None]


@dataclass(frozen=True)
class JobReport:
    """submit_report 提交并被接收后的结构化汇报。"""

    user_reply: str
    status: ReportStatus
    key_points: tuple[str, ...] = ()
    unverified: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "user_reply": self.user_reply,
            "key_points": list(self.key_points),
            "unverified": list(self.unverified),
        }


def _noop_publish(_note: str, _images: list[dict[str, Any]], _files: list[dict[str, Any]]) -> tuple[bool, int]:
    return False, 0


def _noop_notice(_code: str, _text: str) -> None:
    return None


def _noop_progress(_last_step: str) -> None:
    return None


@dataclass
class JobRun:
    """单个后台 job 的进程内运行槽位（多线程共享安全）。

    锁约束：self._lock 仅保护本对象内的纯内存字段，绝不跨 SQLite / 沙箱 / 网络 I/O 持有。
    self.publish_lock 仅在工作线程里串行化 share_now 与写库发布，事件循环线程不得阻塞 acquire 它；
    进入收尾时由事件循环置 finalizing=True，再通过 wait_inflight_shares（放进 to_thread）等待在途分享结束。
    """

    job_id: str
    number: int
    user_id: str
    session_id: str
    channel: str  # "chat" | "web"
    target_id: str = ""
    title: str = ""
    publish_artifacts: PublishArtifactsFn = _noop_publish
    emit_notice: EmitNoticeFn = _noop_notice
    on_progress: OnProgressFn = _noop_progress

    publish_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _shares_idle: threading.Event = field(default_factory=threading.Event, repr=False)

    _report: JobReport | None = field(default=None, init=False, repr=False)
    _share_count: int = field(default=0, init=False, repr=False)
    _inflight_shares: int = field(default=0, init=False, repr=False)
    _shared_image_hashes: set[str] = field(default_factory=set, init=False, repr=False)
    _shared_file_keys: set[tuple[str, str]] = field(default_factory=set, init=False, repr=False)
    _named_images: dict[str, dict[str, Any]] = field(default_factory=dict, init=False, repr=False)
    _named_images_used: bool = field(default=False, init=False, repr=False)
    _finalizing: bool = field(default=False, init=False, repr=False)
    _is_shutdown: bool = field(default=False, init=False, repr=False)
    _tool_calls: int = field(default=0, init=False, repr=False)
    _inbox_notice_seq: int = field(default=0, init=False, repr=False)

    def __post_init__(self) -> None:
        self._shares_idle.set()

    # ── 汇报槽位 ──────────────────────────────────────────────

    @property
    def report(self) -> JobReport | None:
        with self._lock:
            return self._report

    def try_set_report(self, report: JobReport) -> bool:
        """首次提交成功返回 True；已提交过则保留首份并返回 False。"""
        with self._lock:
            if self._report is not None:
                return False
            self._report = report
            return True

    # ── 收尾与停机标志 ────────────────────────────────────────

    @property
    def finalizing(self) -> bool:
        with self._lock:
            return self._finalizing

    def enter_finalizing(self) -> bool:
        """原子进入收尾阶段；仅第一次调用返回 True（确保只收尾一次）。"""
        with self._lock:
            if self._finalizing:
                return False
            self._finalizing = True
            return True

    @property
    def is_shutdown(self) -> bool:
        with self._lock:
            return self._is_shutdown

    def mark_shutdown(self) -> None:
        with self._lock:
            self._is_shutdown = True

    # ── 进度与通知序号 ────────────────────────────────────────

    def record_tool_call(self) -> int:
        with self._lock:
            self._tool_calls += 1
            return self._tool_calls

    @property
    def tool_calls(self) -> int:
        with self._lock:
            return self._tool_calls

    def next_inbox_notice_seq(self) -> int:
        with self._lock:
            self._inbox_notice_seq += 1
            return self._inbox_notice_seq

    # ── 图片按来源文件名去重保留最新版（评审结论 F）──────────

    def record_image(self, name: str, item: dict[str, Any]) -> list[dict[str, Any]]:
        """记录/覆盖来源文件名对应的最新图片，并返回按插入/更新顺序排列的列表。"""
        with self._lock:
            self._named_images_used = True
            self._named_images.pop(name, None)
            self._named_images[name] = item
            return list(self._named_images.values())

    def has_named_images(self) -> bool:
        with self._lock:
            return self._named_images_used

    def current_images(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._named_images.values())

    # ── 阶段性分享（share_now）与已分享集合 ──────────────────

    @property
    def share_count(self) -> int:
        with self._lock:
            return self._share_count

    def has_shared_artifacts(self) -> bool:
        with self._lock:
            return bool(self._shared_image_hashes or self._shared_file_keys)

    def try_begin_share(self) -> str | None:
        """原子预占一次 share_now 执行名额；失败返回拒绝原因 ('finalizing' | 'limit')。"""
        with self._lock:
            if self._finalizing:
                return "finalizing"
            if self._share_count + self._inflight_shares >= MAX_SHARE_CALLS:
                return "limit"
            self._inflight_shares += 1
            self._shares_idle.clear()
            return None

    def end_share(self, *, consumed: bool) -> int:
        """释放 share_now 占用；consumed=True 时计入已分享次数。返回当前累计 share_count。"""
        with self._lock:
            if consumed:
                self._share_count += 1
            if self._inflight_shares > 0:
                self._inflight_shares -= 1
            if self._inflight_shares == 0:
                self._shares_idle.set()
            return self._share_count

    def has_inflight_shares(self) -> bool:
        with self._lock:
            return self._inflight_shares > 0

    def wait_inflight_shares(self, timeout: float = 10.0) -> bool:
        """阻塞等待在途 share_now 完成（仅供工作线程 / asyncio.to_thread 调用）。"""
        return self._shares_idle.wait(timeout=max(0.0, timeout))

    def filter_unshared(
        self,
        images: list[tuple[str, dict[str, Any]]],
        files: list[tuple[tuple[str, str], dict[str, Any]]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self._lock:
            new_images = [item for digest, item in images if digest not in self._shared_image_hashes]
            new_files = [item for key, item in files if key not in self._shared_file_keys]
            return new_images, new_files

    def mark_shared(self, image_hashes: list[str], file_keys: list[tuple[str, str]]) -> None:
        with self._lock:
            self._shared_image_hashes.update(image_hashes)
            self._shared_file_keys.update(file_keys)

    def next_share_seq(self) -> int:
        """返回下一条 share_now 对应的 1-based 序号（调用方应持 publish_lock）。"""
        with self._lock:
            return self._share_count + 1


_current: contextvars.ContextVar[JobRun | None] = contextvars.ContextVar("job_context", default=None)


def bind(run: JobRun) -> contextvars.Token[JobRun | None]:
    """在独立 job 上下文中绑定 JobRun，返回 Token 供 reset() 配对调用。"""
    return _current.set(run)


def reset(token: contextvars.Token[JobRun | None]) -> None:
    try:
        _current.reset(token)
    except (ValueError, RuntimeError):
        _current.set(None)


def current() -> JobRun | None:
    return _current.get()


def require() -> JobRun:
    run = _current.get()
    if run is None:
        raise RuntimeError("当前不在后台任务上下文中")
    return run
