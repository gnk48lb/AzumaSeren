"""后台异步 job 存储：jobs / job_inbox / job_deliveries / meta (所在层: L1)

独立的 SQLite 文件（config.JOBS_DB_PATH，默认 storage/jobs.db），标准库 sqlite3 实现，
单连接 + RLock，WAL，所有写入都是 BEGIN IMMEDIATE 事务（复用 sqlite_base.SqliteStore）。
二进制产物落盘到 JOB_FILES_DIR/<job_id>/<sha256 前 16 位>，库里只存路径。

契约见 docs/phoenix-contract.md §4。
"""

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app import config
from app.infra.sqlite_base import SqliteStore
from app.utils.identity import validate_user_id

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 1

JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")
ACTIVE_STATUSES = ("queued", "running")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "cancelled"}),
    "running": frozenset({"succeeded", "failed", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

CHANNELS = ("chat", "web")
DELIVERY_KINDS = ("text", "image", "file")
DELIVERY_STATUSES = ("pending", "sent", "failed", "held")

TITLE_MAX_CHARS = 40
REQUEST_TEXT_MAX_CHARS = 4000
BRIEF_MAX_CHARS = 4000
ERROR_DETAIL_MAX_CHARS = 500

_JOB_ID_RE = re.compile(r"job_[0-9a-f]{12}")
_JOB_NUMBER_META_PREFIX = "job_number:"
_RESTART_ERROR_DETAIL = "服务重启，任务被中断"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('chat', 'web')),
    target_id TEXT NOT NULL DEFAULT '',
    is_owner INTEGER NOT NULL DEFAULT 0,
    parent_turn TEXT NOT NULL DEFAULT '',
    spawn_seq INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    request_text TEXT NOT NULL,
    brief TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_detail TEXT,
    report_json TEXT,
    last_step TEXT NOT NULL DEFAULT '',
    tool_calls INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    context_consumed_at REAL,
    UNIQUE(user_id, number)
);
CREATE INDEX IF NOT EXISTS idx_jobs_user_status ON jobs(user_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_session_status ON jobs(session_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_session_unconsumed ON jobs(session_id, context_consumed_at, finished_at);

CREATE TABLE IF NOT EXISTS job_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    absorbed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_job_inbox_job ON job_inbox(job_id, absorbed_at, id);

CREATE TABLE IF NOT EXISTS job_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    dedupe_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('text', 'image', 'file')),
    text TEXT,
    blob_path TEXT,
    filename TEXT,
    mime TEXT,
    size INTEGER,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed', 'held')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    sent_at REAL,
    reminded_at REAL,
    UNIQUE(job_id, dedupe_key)
);
CREATE INDEX IF NOT EXISTS idx_job_deliveries_due ON job_deliveries(status, next_attempt_at, job_id, id);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class JobStoreError(Exception):
    """job 存储层的预期内错误。"""


class InvalidTransitionError(JobStoreError):
    """非法的状态机转换。"""


@dataclass(frozen=True)
class Job:
    id: str
    user_id: str
    number: int
    session_id: str
    channel: str
    target_id: str
    is_owner: bool
    parent_turn: str
    spawn_seq: int
    kind: str
    title: str
    request_text: str
    brief: str
    status: str
    cancel_requested: bool
    error_code: str | None
    error_detail: str | None
    report_json: str | None
    last_step: str
    tool_calls: int
    created_at: float
    started_at: float | None
    finished_at: float | None
    context_consumed_at: float | None

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


@dataclass(frozen=True)
class InboxItem:
    id: int
    job_id: str
    text: str
    created_at: float
    absorbed_at: float | None


@dataclass(frozen=True)
class InboxAddResult:
    """收件箱原子条件写结果：ok 为真时 item 非空且 reason 为 None；失败时 reason 为 'ended' 或 'full'。"""

    item: InboxItem | None
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.item is not None


@dataclass(frozen=True)
class JobDelivery:
    id: int
    job_id: str
    dedupe_key: str
    kind: str
    text: str | None
    blob_path: str | None
    filename: str | None
    mime: str | None
    size: int | None
    status: str
    attempts: int
    next_attempt_at: float
    error: str | None
    created_at: float
    sent_at: float | None
    reminded_at: float | None = None


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _opt_int(value: object) -> int | None:
    return None if value is None else int(str(value))


def _opt_float(value: object) -> float | None:
    return None if value is None else float(str(value))


def _job_from_row(row: sqlite3.Row) -> Job:
    return Job(
        id=str(row["id"]),
        user_id=str(row["user_id"]),
        number=int(row["number"]),
        session_id=str(row["session_id"]),
        channel=str(row["channel"]),
        target_id=str(row["target_id"]),
        is_owner=bool(row["is_owner"]),
        parent_turn=str(row["parent_turn"]),
        spawn_seq=int(row["spawn_seq"]),
        kind=str(row["kind"]),
        title=str(row["title"]),
        request_text=str(row["request_text"]),
        brief=str(row["brief"]),
        status=str(row["status"]),
        cancel_requested=bool(row["cancel_requested"]),
        error_code=_opt_str(row["error_code"]),
        error_detail=_opt_str(row["error_detail"]),
        report_json=_opt_str(row["report_json"]),
        last_step=str(row["last_step"]),
        tool_calls=int(row["tool_calls"]),
        created_at=float(row["created_at"]),
        started_at=_opt_float(row["started_at"]),
        finished_at=_opt_float(row["finished_at"]),
        context_consumed_at=_opt_float(row["context_consumed_at"]),
    )


def _inbox_from_row(row: sqlite3.Row) -> InboxItem:
    return InboxItem(
        id=int(row["id"]),
        job_id=str(row["job_id"]),
        text=str(row["text"]),
        created_at=float(row["created_at"]),
        absorbed_at=_opt_float(row["absorbed_at"]),
    )


def _delivery_from_row(row: sqlite3.Row) -> JobDelivery:
    return JobDelivery(
        id=int(row["id"]),
        job_id=str(row["job_id"]),
        dedupe_key=str(row["dedupe_key"]),
        kind=str(row["kind"]),
        text=_opt_str(row["text"]),
        blob_path=_opt_str(row["blob_path"]),
        filename=_opt_str(row["filename"]),
        mime=_opt_str(row["mime"]),
        size=_opt_int(row["size"]),
        status=str(row["status"]),
        attempts=int(row["attempts"]),
        next_attempt_at=float(row["next_attempt_at"]),
        error=_opt_str(row["error"]),
        created_at=float(row["created_at"]),
        sent_at=_opt_float(row["sent_at"]),
        reminded_at=_opt_float(row["reminded_at"]),
    )


def _validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError(f"非法的 job_id: {job_id!r:.80}")
    return job_id


def _normalize_sources(to_status: str, from_statuses: str | tuple[str, ...] | None) -> tuple[str, ...]:
    if to_status not in JOB_STATUSES:
        raise ValueError(f"非法的目标状态: {to_status!r}")
    if from_statuses is None:
        sources = tuple(src for src, targets in ALLOWED_TRANSITIONS.items() if to_status in targets)
        if not sources:
            raise InvalidTransitionError(f"没有任何状态可以转换到 {to_status!r}")
        return sources
    sources = (from_statuses,) if isinstance(from_statuses, str) else tuple(from_statuses)
    if not sources:
        raise ValueError("from_statuses 不能为空")
    for src in sources:
        if src not in JOB_STATUSES:
            raise ValueError(f"非法的源状态: {src!r}")
        if to_status not in ALLOWED_TRANSITIONS[src]:
            raise InvalidTransitionError(f"非法状态转换: {src} -> {to_status}")
    return sources


class JobStore(SqliteStore):
    def __init__(self, path: str, *, files_dir: str | None = None):
        self._files_dir = os.path.abspath(files_dir if files_dir is not None else config.JOB_FILES_DIR)
        self._listeners: list[Callable[[], None]] = []
        self._listeners_lock = threading.Lock()
        super().__init__(path)

    @property
    def files_dir(self) -> str:
        return self._files_dir

    # ── 基础设施 ──────────────────────────────────────────────

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA)
            row = self._conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                with self._tx() as c:
                    c.execute(
                        "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                        (str(_SCHEMA_VERSION),),
                    )
            elif int(row["value"]) > _SCHEMA_VERSION:
                raise RuntimeError(
                    f"jobs.db 的 schema 版本 {row['value']} 高于当前代码支持的 {_SCHEMA_VERSION}，请升级代码后再打开"
                )

    def schema_version(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        return int(row["value"]) if row else 0

    # ── 变更监听器 ────────────────────────────────────────────

    def add_change_listener(self, callback: Callable[[], None]) -> None:
        """提交后回调（不带参数）。回调可能来自工作线程，必须线程安全。"""
        with self._listeners_lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_change_listener(self, callback: Callable[[], None]) -> None:
        with self._listeners_lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def _notify(self) -> None:
        """在事务提交之后、不持有存储锁时调用；单个回调出错不影响其他回调。"""
        with self._listeners_lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback()
            except Exception as e:
                logger.warning(f"[WARN] job_store: 变更监听器出错: {type(e).__name__}")

    # ── 二进制产物落盘 ────────────────────────────────────────

    def _job_dir(self, job_id: str) -> str:
        _validate_job_id(job_id)
        base = os.path.abspath(self._files_dir)
        target = os.path.abspath(os.path.join(base, job_id))
        if os.path.commonpath([base, target]) != base or target == base:
            raise ValueError(f"非法的 job 目录: {job_id!r:.80}")
        return target

    def save_blob(self, job_id: str, data: bytes) -> tuple[str, str, int]:
        """把二进制内容按 sha256 前 16 位写入 JOB_FILES_DIR/<job_id>/<digest16>，返回 (路径, 完整 sha256, 字节数)。"""
        digest = hashlib.sha256(data).hexdigest()
        job_dir = self._job_dir(job_id)
        os.makedirs(job_dir, exist_ok=True)
        target = os.path.join(job_dir, digest[:16])
        if not os.path.exists(target):
            tmp = os.path.join(job_dir, f".tmp-{uuid.uuid4().hex}")
            try:
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, target)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        return target, digest, len(data)

    def read_blob(self, blob_path: str) -> bytes:
        base = os.path.abspath(self._files_dir)
        target = os.path.abspath(blob_path)
        if os.path.commonpath([base, target]) != base or target == base:
            raise ValueError("非法的产物路径")
        with open(target, "rb") as f:
            return f.read()

    def _remove_job_files(self, job_id: str) -> None:
        try:
            job_dir = self._job_dir(job_id)
        except ValueError:
            return
        if os.path.isdir(job_dir):
            shutil.rmtree(job_dir, ignore_errors=True)

    # ── 创建 / 查询 ───────────────────────────────────────────

    def create_job(
        self,
        *,
        user_id: str,
        session_id: str,
        channel: str,
        title: str,
        request_text: str,
        brief: str = "",
        target_id: str = "",
        is_owner: bool = False,
        parent_turn: str = "",
        spawn_seq: int = 0,
        kind: str = "code",
        now: float | None = None,
    ) -> Job:
        """创建 queued job，在 BEGIN IMMEDIATE 事务内分配用户内递增 number。"""
        validate_user_id(user_id)
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        if channel not in CHANNELS:
            raise ValueError(f"非法的 channel: {channel!r}")
        kind_val = str(kind or "").strip()
        if not kind_val:
            raise ValueError("kind 不能为空")
        clean_title = str(title or "").strip()[:TITLE_MAX_CHARS]
        clean_request = str(request_text or "")[:REQUEST_TEXT_MAX_CHARS]
        clean_brief = str(brief or "")[:BRIEF_MAX_CHARS]
        ts = time.time() if now is None else float(now)

        with self._tx() as c:
            meta_key = f"{_JOB_NUMBER_META_PREFIX}{user_id}"
            meta_row = c.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
            counter = 0
            if meta_row is not None and meta_row["value"] is not None:
                try:
                    counter = max(0, int(meta_row["value"]))
                except (TypeError, ValueError):
                    counter = 0
            max_existing = int(
                c.execute("SELECT COALESCE(MAX(number), 0) FROM jobs WHERE user_id = ?", (user_id,)).fetchone()[0]
            )
            number = max(counter, max_existing) + 1
            c.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (meta_key, str(number)),
            )
            job_id = "job_" + uuid.uuid4().hex[:12]
            c.execute(
                "INSERT INTO jobs("
                "id, user_id, number, session_id, channel, target_id, is_owner, parent_turn, spawn_seq,"
                " kind, title, request_text, brief, status, created_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'queued', ?)",
                (
                    job_id,
                    user_id,
                    number,
                    sid,
                    channel,
                    str(target_id or ""),
                    1 if is_owner else 0,
                    str(parent_turn or ""),
                    int(spawn_seq),
                    kind_val,
                    clean_title,
                    clean_request,
                    clean_brief,
                    ts,
                ),
            )
            job = _job_from_row(c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
        self._notify()
        return job

    def get_job(self, job_id: str, *, user_id: str | None = None) -> Job | None:
        sql = "SELECT * FROM jobs WHERE id = ?"
        args: list[object] = [job_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            args.append(validate_user_id(user_id))
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        return _job_from_row(row) if row is not None else None

    def get_job_by_number(self, user_id: str, number: int) -> Job | None:
        validate_user_id(user_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE user_id = ? AND number = ?", (user_id, int(number))
            ).fetchone()
        return _job_from_row(row) if row is not None else None

    def list_active_jobs(self, user_id: str | None = None) -> list[Job]:
        sql = "SELECT * FROM jobs WHERE status IN ('queued', 'running')"
        args: list[object] = []
        if user_id is not None:
            sql += " AND user_id = ?"
            args.append(validate_user_id(user_id))
        sql += " ORDER BY created_at, id"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [_job_from_row(r) for r in rows]

    def list_queued_jobs(self) -> list[Job]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at, id").fetchall()
        return [_job_from_row(r) for r in rows]

    def list_user_jobs(self, user_id: str, *, recent_finished: int = 5) -> list[Job]:
        """返回该用户的进行中（running / queued）任务及最近 recent_finished 个已结束任务。"""
        validate_user_id(user_id)
        with self._lock:
            active_rows = self._conn.execute(
                "SELECT * FROM jobs WHERE user_id = ? AND status IN ('running', 'queued')"
                " ORDER BY (status = 'queued'), created_at, id",
                (user_id,),
            ).fetchall()
            finished_rows: list[sqlite3.Row] = []
            if recent_finished > 0:
                finished_rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE user_id = ? AND status IN ('succeeded', 'failed', 'cancelled')"
                    " ORDER BY COALESCE(finished_at, created_at) DESC, id DESC LIMIT ?",
                    (user_id, int(recent_finished)),
                ).fetchall()
        return [_job_from_row(r) for r in active_rows] + [_job_from_row(r) for r in finished_rows]

    def list_session_jobs(
        self,
        session_id: str,
        *,
        statuses: tuple[str, ...] | None = None,
        limit: int | None = None,
    ) -> list[Job]:
        sql = "SELECT * FROM jobs WHERE session_id = ?"
        args: list[object] = [session_id]
        if statuses is not None:
            if not statuses:
                return []
            for st in statuses:
                if st not in JOB_STATUSES:
                    raise ValueError(f"非法的 status: {st!r}")
            placeholders = ",".join("?" for _ in statuses)
            sql += f" AND status IN ({placeholders})"
            args.extend(statuses)
        sql += " ORDER BY created_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [_job_from_row(r) for r in rows]

    def count_active_jobs(self, user_id: str) -> int:
        validate_user_id(user_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE user_id = ? AND status IN ('queued', 'running')",
                (user_id,),
            ).fetchone()
        return int(row[0])

    # ── 状态机与进度 ──────────────────────────────────────────

    @staticmethod
    def _transition_locked(
        c: sqlite3.Connection,
        job_id: str,
        to_status: str,
        sources: tuple[str, ...],
        *,
        error_code: str | None = None,
        error_detail: str | None = None,
        report_json: str | None = None,
        ts: float,
    ) -> Job | None:
        assignments = ["status = ?"]
        params: list[object] = [to_status]
        if to_status == "running":
            assignments.append("started_at = COALESCE(started_at, ?)")
            params.append(ts)
        if to_status in TERMINAL_STATUSES:
            assignments.append("finished_at = COALESCE(finished_at, ?)")
            params.append(ts)
        if error_code is not None:
            assignments.append("error_code = ?")
            params.append(str(error_code))
        if error_detail is not None:
            assignments.append("error_detail = ?")
            params.append(str(error_detail)[:ERROR_DETAIL_MAX_CHARS])
        if report_json is not None:
            assignments.append("report_json = ?")
            params.append(str(report_json))

        placeholders = ",".join("?" for _ in sources)
        params.append(job_id)
        params.extend(sources)

        updated = c.execute(
            f"UPDATE jobs SET {', '.join(assignments)} WHERE id = ? AND status IN ({placeholders})",
            params,
        ).rowcount
        if not updated:
            return None
        return _job_from_row(c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    @staticmethod
    def _drain_inbox_locked(c: sqlite3.Connection, job_id: str, ts: float) -> list[InboxItem]:
        rows = c.execute(
            "SELECT * FROM job_inbox WHERE job_id = ? AND absorbed_at IS NULL ORDER BY id",
            (job_id,),
        ).fetchall()
        if not rows:
            return []
        ids = [int(r["id"]) for r in rows]
        placeholders = ",".join("?" for _ in ids)
        c.execute(
            f"UPDATE job_inbox SET absorbed_at = ? WHERE id IN ({placeholders}) AND absorbed_at IS NULL",
            [ts, *ids],
        )
        updated_rows = c.execute(
            f"SELECT * FROM job_inbox WHERE id IN ({placeholders}) ORDER BY id",
            ids,
        ).fetchall()
        return [_inbox_from_row(r) for r in updated_rows]

    def transition_status(
        self,
        job_id: str,
        to_status: str,
        *,
        from_statuses: str | tuple[str, ...] | None = None,
        error_code: str | None = None,
        error_detail: str | None = None,
        report_json: str | None = None,
        now: float | None = None,
    ) -> Job | None:
        """按状态机做 CAS 转换：非法 (from, to) 直接抛 InvalidTransitionError；前置状态不匹配返回 None。"""
        sources = _normalize_sources(to_status, from_statuses)
        ts = time.time() if now is None else float(now)
        with self._tx() as c:
            job = self._transition_locked(
                c,
                job_id,
                to_status,
                sources,
                error_code=error_code,
                error_detail=error_detail,
                report_json=report_json,
                ts=ts,
            )
            if job is None:
                return None
        self._notify()
        return job

    def finish_job(
        self,
        job_id: str,
        to_status: str,
        *,
        from_statuses: str | tuple[str, ...] | None = "running",
        error_code: str | None = None,
        error_detail: str | None = None,
        report_json: str | None = None,
        now: float | None = None,
    ) -> tuple[Job | None, list[InboxItem]]:
        """同一事务内把 job CAS 转成终态并原子取走全部未吸收的收件箱项。
        目标状态必须是终态；前置状态不匹配时返回 (None, []) 且不碰收件箱。"""
        if to_status not in TERMINAL_STATUSES:
            raise ValueError(f"finish_job 目标状态必须是终态，收到: {to_status!r}")
        sources = _normalize_sources(to_status, from_statuses)
        ts = time.time() if now is None else float(now)
        with self._tx() as c:
            job = self._transition_locked(
                c,
                job_id,
                to_status,
                sources,
                error_code=error_code,
                error_detail=error_detail,
                report_json=report_json,
                ts=ts,
            )
            if job is None:
                return None, []
            leftovers = self._drain_inbox_locked(c, job_id, ts)
        self._notify()
        return job, leftovers

    def update_progress(
        self,
        job_id: str,
        *,
        last_step: str | None = None,
        tool_calls: int | None = None,
    ) -> bool:
        """更新运行中任务的最近步骤或工具调用次数；终态与排队中不改。"""
        assignments: list[str] = []
        params: list[object] = []
        if last_step is not None:
            assignments.append("last_step = ?")
            params.append(str(last_step))
        if tool_calls is not None:
            assignments.append("tool_calls = ?")
            params.append(max(0, int(tool_calls)))
        if not assignments:
            return False
        params.append(job_id)
        with self._tx() as c:
            updated = c.execute(
                f"UPDATE jobs SET {', '.join(assignments)} WHERE id = ? AND status = 'running'",
                params,
            ).rowcount
        return bool(updated)

    def request_cancel(self, job_id: str, *, user_id: str | None = None) -> Job | None:
        """为进行中的 job 置 cancel_requested=1；终态或不存在返回 None。"""
        sql = "UPDATE jobs SET cancel_requested = 1 WHERE id = ? AND status IN ('queued', 'running')"
        args: list[object] = [job_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            args.append(validate_user_id(user_id))
        with self._tx() as c:
            updated = c.execute(sql, args).rowcount
            if not updated:
                return None
            job = _job_from_row(c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
        self._notify()
        return job

    # ── 收件箱 ────────────────────────────────────────────────

    def add_inbox_item(
        self, job_id: str, text: str, *, max_items: int | None = None, now: float | None = None
    ) -> InboxAddResult:
        """在 BEGIN IMMEDIATE 事务内原子条件写入收件箱。
        仅当 job 处于 queued/running、未请求取消、未吸收项少于上限时写入；
        否则返回 InboxAddResult(None, 'ended' | 'full')。"""
        ts = time.time() if now is None else float(now)
        limit = config.JOB_MAX_INBOX if max_items is None else max(1, int(max_items))
        with self._tx() as c:
            row = c.execute(
                "SELECT status, cancel_requested FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None or str(row["status"]) not in ACTIVE_STATUSES or int(row["cancel_requested"]) != 0:
                return InboxAddResult(item=None, reason="ended")
            pending = int(
                c.execute(
                    "SELECT COUNT(*) FROM job_inbox WHERE job_id = ? AND absorbed_at IS NULL",
                    (job_id,),
                ).fetchone()[0]
            )
            if pending >= limit:
                return InboxAddResult(item=None, reason="full")
            cur = c.execute(
                "INSERT INTO job_inbox(job_id, text, created_at) VALUES (?,?,?)",
                (job_id, str(text), ts),
            )
            item = _inbox_from_row(c.execute("SELECT * FROM job_inbox WHERE id = ?", (cur.lastrowid,)).fetchone())
        self._notify()
        return InboxAddResult(item=item, reason=None)

    def count_unabsorbed_inbox(self, job_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM job_inbox WHERE job_id = ? AND absorbed_at IS NULL",
                (job_id,),
            ).fetchone()
        return int(row[0])

    def drain_inbox(self, job_id: str, *, now: float | None = None) -> list[InboxItem]:
        """在单个 BEGIN IMMEDIATE 事务内原子取出并标记未吸收项，每条最多被取走一次。"""
        ts = time.time() if now is None else float(now)
        with self._tx() as c:
            return self._drain_inbox_locked(c, job_id, ts)

    # ── 投递记录 ──────────────────────────────────────────────

    def enqueue_delivery(
        self,
        *,
        job_id: str,
        dedupe_key: str,
        kind: str,
        text: str | None = None,
        blob_path: str | None = None,
        data: bytes | None = None,
        filename: str | None = None,
        mime: str | None = None,
        size: int | None = None,
        status: str = "pending",
        next_attempt_at: float = 0.0,
        now: float | None = None,
    ) -> tuple[JobDelivery, bool]:
        """按 (job_id, dedupe_key) 幂等写入投递记录，返回 (记录, 是否新建)。"""
        if kind not in DELIVERY_KINDS:
            raise ValueError(f"非法的投递类型: {kind!r}")
        if status not in DELIVERY_STATUSES:
            raise ValueError(f"非法的投递状态: {status!r}")
        if not dedupe_key:
            raise ValueError("dedupe_key 不能为空")
        ts = time.time() if now is None else float(now)

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM job_deliveries WHERE job_id = ? AND dedupe_key = ?",
                (job_id, dedupe_key),
            ).fetchone()
        if existing is not None:
            return _delivery_from_row(existing), False

        effective_blob_path = blob_path
        effective_size = size
        if data is not None and effective_blob_path is None:
            effective_blob_path, _digest, blob_len = self.save_blob(job_id, data)
            if effective_size is None:
                effective_size = blob_len

        with self._tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO job_deliveries("
                "job_id, dedupe_key, kind, text, blob_path, filename, mime, size, status, next_attempt_at, created_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    dedupe_key,
                    kind,
                    text,
                    effective_blob_path,
                    filename,
                    mime,
                    effective_size,
                    status,
                    float(next_attempt_at),
                    ts,
                ),
            )
            inserted = cur.rowcount == 1
            row = c.execute(
                "SELECT * FROM job_deliveries WHERE job_id = ? AND dedupe_key = ?",
                (job_id, dedupe_key),
            ).fetchone()
            delivery = _delivery_from_row(row)
        if inserted:
            self._notify()
        return delivery, inserted

    def list_due_deliveries(self, now: float | None = None, *, limit: int = 50) -> list[JobDelivery]:
        """返回到期且未被同 job 更早 pending 项阻塞的投递记录（契约 §12〔v1.2〕）。"""
        ts = time.time() if now is None else float(now)
        with self._lock:
            rows = self._conn.execute(
                "SELECT d.* FROM job_deliveries d"
                " WHERE d.status = 'pending' AND d.next_attempt_at <= ?"
                " AND NOT EXISTS ("
                "   SELECT 1 FROM job_deliveries prev"
                "   WHERE prev.job_id = d.job_id AND prev.status = 'pending' AND prev.id < d.id"
                " )"
                " ORDER BY d.job_id, d.id LIMIT ?",
                (ts, int(limit)),
            ).fetchall()
        return [_delivery_from_row(r) for r in rows]

    def next_due_delivery_at(self) -> float | None:
        """返回下一个未被同 job 更早 pending 项阻塞的待投递时间（用于投递循环精确休眠）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(d.next_attempt_at) FROM job_deliveries d"
                " WHERE d.status = 'pending'"
                " AND NOT EXISTS ("
                "   SELECT 1 FROM job_deliveries prev"
                "   WHERE prev.job_id = d.job_id AND prev.status = 'pending' AND prev.id < d.id"
                " )"
            ).fetchone()
        return _opt_float(row[0]) if row is not None else None

    def list_unreminded_failed_jobs(self, user_id: str) -> list[tuple[str, int]]:
        """只读列出该用户尚未提醒的失败投递任务（排除过程回执 notice:inbox_received:*），
        返回去重且按编号升序排列的 (job_id, number) 列表。"""
        validate_user_id(user_id)
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT d.job_id, j.number FROM job_deliveries d"
                " JOIN jobs j ON j.id = d.job_id"
                " WHERE j.user_id = ? AND d.status = 'failed' AND d.reminded_at IS NULL"
                " AND d.dedupe_key NOT LIKE 'notice:inbox_received:%'"
                " ORDER BY j.number, d.job_id",
                (user_id,),
            ).fetchall()
        return [(str(r["job_id"]), int(r["number"])) for r in rows]

    def mark_failed_jobs_reminded(self, job_ids: Sequence[str], *, now: float | None = None) -> int:
        """在回复（含等授权提示）生成后，把指定任务的失败投递标记为已提醒（排除过程回执）。"""
        ids = list(dict.fromkeys(job_ids))
        if not ids:
            return 0
        ts = time.time() if now is None else float(now)
        placeholders = ",".join("?" for _ in ids)
        with self._tx() as c:
            updated = c.execute(
                f"UPDATE job_deliveries SET reminded_at = ?"
                f" WHERE job_id IN ({placeholders}) AND status = 'failed' AND reminded_at IS NULL"
                f" AND dedupe_key NOT LIKE 'notice:inbox_received:%'",
                [ts, *ids],
            ).rowcount
        return int(updated)

    def claim_unreminded_failed_jobs(
        self,
        user_id: str,
        *,
        now: float | None = None,
    ) -> list[tuple[str, int]]:
        """原子标记该用户所有尚未提醒的失败投递（排除过程回执 notice:inbox_received:*），
        返回去重且按编号升序排列的 (job_id, number) 列表。"""
        validate_user_id(user_id)
        ts = time.time() if now is None else float(now)
        with self._tx() as c:
            rows = c.execute(
                "SELECT DISTINCT d.job_id, j.number FROM job_deliveries d"
                " JOIN jobs j ON j.id = d.job_id"
                " WHERE j.user_id = ? AND d.status = 'failed' AND d.reminded_at IS NULL"
                " AND d.dedupe_key NOT LIKE 'notice:inbox_received:%'"
                " ORDER BY j.number, d.job_id",
                (user_id,),
            ).fetchall()
            if not rows:
                return []
            job_ids = [str(r["job_id"]) for r in rows]
            placeholders = ",".join("?" for _ in job_ids)
            c.execute(
                f"UPDATE job_deliveries SET reminded_at = ?"
                f" WHERE job_id IN ({placeholders}) AND status = 'failed' AND reminded_at IS NULL"
                f" AND dedupe_key NOT LIKE 'notice:inbox_received:%'",
                [ts, *job_ids],
            )
            return [(str(r["job_id"]), int(r["number"])) for r in rows]

    def get_deliveries(self, job_id: str) -> list[JobDelivery]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM job_deliveries WHERE job_id = ? ORDER BY id",
                (job_id,),
            ).fetchall()
        return [_delivery_from_row(r) for r in rows]

    def update_delivery_status(
        self,
        delivery_id: int,
        *,
        status: str,
        attempts: int | None = None,
        next_attempt_at: float | None = None,
        error: str | None = None,
        sent_at: float | None = None,
    ) -> JobDelivery | None:
        if status not in DELIVERY_STATUSES:
            raise ValueError(f"非法的投递状态: {status!r}")
        assignments = ["status = ?"]
        params: list[object] = [status]
        if attempts is not None:
            assignments.append("attempts = ?")
            params.append(max(0, int(attempts)))
        if next_attempt_at is not None:
            assignments.append("next_attempt_at = ?")
            params.append(float(next_attempt_at))
        if error is not None:
            assignments.append("error = ?")
            params.append(str(error)[:ERROR_DETAIL_MAX_CHARS])
        if sent_at is not None:
            assignments.append("sent_at = ?")
            params.append(float(sent_at))
        params.append(int(delivery_id))
        with self._tx() as c:
            updated = c.execute(
                f"UPDATE job_deliveries SET {', '.join(assignments)} WHERE id = ?",
                params,
            ).rowcount
            if not updated:
                return None
            row = c.execute("SELECT * FROM job_deliveries WHERE id = ?", (int(delivery_id),)).fetchone()
            delivery = _delivery_from_row(row)
        self._notify()
        return delivery

    def requeue_deliveries(
        self,
        job_id: str,
        *,
        statuses: tuple[str, ...] = ("failed", "held", "sent"),
        now: float | None = None,
    ) -> int:
        if not statuses:
            return 0
        for st in statuses:
            if st not in DELIVERY_STATUSES:
                raise ValueError(f"非法的投递状态: {st!r}")
        ts = time.time() if now is None else float(now)
        placeholders = ",".join("?" for _ in statuses)
        with self._tx() as c:
            updated = c.execute(
                f"UPDATE job_deliveries SET status = 'pending', attempts = 0, next_attempt_at = ?,"
                f" error = NULL, reminded_at = NULL"
                f" WHERE job_id = ? AND status IN ({placeholders})",
                [ts, job_id, *statuses],
            ).rowcount
        if updated:
            self._notify()
        return int(updated)

    # ── 上下文消费游标 ────────────────────────────────────────

    def list_unconsumed_results(self, session_id: str) -> list[Job]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE session_id = ? AND context_consumed_at IS NULL"
                " AND status IN ('succeeded', 'failed', 'cancelled')"
                " ORDER BY COALESCE(finished_at, created_at), id",
                (session_id,),
            ).fetchall()
        return [_job_from_row(r) for r in rows]

    def mark_results_consumed(self, job_ids: Sequence[str], *, now: float | None = None) -> int:
        ids = list(dict.fromkeys(job_ids))
        if not ids:
            return 0
        ts = time.time() if now is None else float(now)
        placeholders = ",".join("?" for _ in ids)
        with self._tx() as c:
            updated = c.execute(
                f"UPDATE jobs SET context_consumed_at = ? WHERE id IN ({placeholders})"
                " AND context_consumed_at IS NULL AND status IN ('succeeded', 'failed', 'cancelled')",
                [ts, *ids],
            ).rowcount
        return int(updated)

    def mark_session_results_consumed(self, session_id: str, *, now: float | None = None) -> int:
        """把指定会话全部未消费的终态 job 标记为已消费（/reset 用）。"""
        ts = time.time() if now is None else float(now)
        with self._tx() as c:
            updated = c.execute(
                "UPDATE jobs SET context_consumed_at = ? WHERE session_id = ?"
                " AND context_consumed_at IS NULL AND status IN ('succeeded', 'failed', 'cancelled')",
                (ts, session_id),
            ).rowcount
        return int(updated)

    # ── 重启恢复与保留期清理 ──────────────────────────────────

    def recover_unfinished(self, now: float | None = None) -> list[Job]:
        """启动恢复：把所有 queued / running 的 job 一律标为 failed(process_restart)，不自动续跑。"""
        ts = time.time() if now is None else float(now)
        with self._tx() as c:
            ids = [
                str(r["id"])
                for r in c.execute(
                    "SELECT id FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at, id"
                ).fetchall()
            ]
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            c.execute(
                f"UPDATE jobs SET status = 'failed', error_code = 'process_restart', error_detail = ?,"
                f" finished_at = COALESCE(finished_at, ?) WHERE id IN ({placeholders})"
                " AND status IN ('queued', 'running')",
                [_RESTART_ERROR_DETAIL, ts, *ids],
            )
            rows = c.execute(
                f"SELECT * FROM jobs WHERE id IN ({placeholders}) ORDER BY created_at, id",
                ids,
            ).fetchall()
        self._notify()
        return [_job_from_row(r) for r in rows]

    def purge_expired(self, now: float | None = None, *, retention_days: int | None = None) -> int:
        """删除超过 retention_days（默认 config.JOB_RETENTION_DAYS）的终态 job 及其收件箱、投递记录与磁盘文件。"""
        ts = time.time() if now is None else float(now)
        days = config.JOB_RETENTION_DAYS if retention_days is None else max(1, int(retention_days))
        cutoff = ts - days * 86400.0
        with self._tx() as c:
            ids = [
                str(r["id"])
                for r in c.execute(
                    "SELECT id FROM jobs WHERE status IN ('succeeded', 'failed', 'cancelled')"
                    " AND COALESCE(finished_at, created_at) < ?",
                    (cutoff,),
                ).fetchall()
            ]
            if not ids:
                return 0
            placeholders = ",".join("?" for _ in ids)
            c.execute(f"DELETE FROM job_inbox WHERE job_id IN ({placeholders})", ids)
            c.execute(f"DELETE FROM job_deliveries WHERE job_id IN ({placeholders})", ids)
            c.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", ids)
        for job_id in ids:
            self._remove_job_files(job_id)
        return len(ids)


# ── 模块级单例（惰性创建；测试用 set_job_store 注入，风格同 schedule_store）──

_store: JobStore | None = None
_store_lock = threading.Lock()


def get_job_store() -> JobStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = JobStore(config.JOBS_DB_PATH, files_dir=config.JOB_FILES_DIR)
        return _store


def set_job_store(store: JobStore | None) -> None:
    global _store
    with _store_lock:
        _store = store


def close_job_store() -> None:
    global _store
    with _store_lock:
        store, _store = _store, None
    if store is not None:
        store.close()
