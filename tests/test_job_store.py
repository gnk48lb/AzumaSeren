"""app/infra/job_store.py 与契约 §17 配置的离线单测（原生 pytest，共享道）。"""

import hashlib
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import config
from app.infra import job_store
from app.infra.job_store import InvalidTransitionError, JobStore

U1 = "USER0001AAAA"
U2 = "USER0002BBBB"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def store(tmp_path):
    db_path = tmp_path / "jobs.db"
    files_dir = tmp_path / "job_files"
    s = JobStore(str(db_path), files_dir=str(files_dir))
    yield s
    s.close()


def _create(store: JobStore, *, user_id: str = U1, session_id: str = "sess-1", channel: str = "chat", **kw):
    return store.create_job(
        user_id=user_id,
        session_id=session_id,
        channel=channel,
        title=kw.pop("title", "分析数据"),
        request_text=kw.pop("request_text", "帮我分析这份表格"),
        **kw,
    )


def test_schema_version_and_truncation(store: JobStore):
    assert store.schema_version() == 1
    job = _create(
        store,
        title="标" * 60,
        request_text="请" * 5000,
        brief="补" * 3000,
        target_id="OPENID1234",
        is_owner=False,
        parent_turn="abc123",
        spawn_seq=7,
        now=100.0,
    )
    assert re.fullmatch(r"job_[0-9a-f]{12}", job.id)
    assert job.number == 1 and job.status == "queued" and job.is_active and not job.is_terminal
    assert len(job.title) == 40
    assert len(job.request_text) == 4000
    assert len(job.brief) == 2000
    assert job.target_id == "OPENID1234" and job.parent_turn == "abc123" and job.spawn_seq == 7


def test_future_schema_version_rejected(tmp_path):
    db_path = tmp_path / "future_jobs.db"
    s = JobStore(str(db_path), files_dir=str(tmp_path / "files"))
    s.close()
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="高于当前代码支持"):
        JobStore(str(db_path), files_dir=str(tmp_path / "files"))


def test_state_machine_and_terminal_immutability(store: JobStore):
    j1 = _create(store, now=10.0)
    j2 = _create(store, now=11.0)
    j3 = _create(store, now=12.0)

    # 非法转换直接拒绝
    for src, dst in (
        ("queued", "succeeded"),
        ("queued", "failed"),
        ("running", "queued"),
        ("succeeded", "running"),
        ("succeeded", "failed"),
        ("succeeded", "cancelled"),
        ("failed", "running"),
        ("failed", "succeeded"),
        ("cancelled", "running"),
        ("cancelled", "failed"),
    ):
        with pytest.raises(InvalidTransitionError):
            store.transition_status(j1.id, dst, from_statuses=src)
    with pytest.raises(InvalidTransitionError):
        store.transition_status(j1.id, "queued")

    # 合法链：queued -> running -> succeeded，终态不可再变
    running = store.transition_status(j1.id, "running", from_statuses="queued", now=20.0)
    assert running is not None and running.status == "running" and running.started_at == 20.0
    assert store.transition_status(j1.id, "running", from_statuses="queued", now=21.0) is None
    assert store.update_progress(j1.id, last_step="execute", tool_calls=3) is True
    done = store.transition_status(j1.id, "succeeded", from_statuses="running", report_json='{"ok": true}', now=30.0)
    assert done is not None and done.status == "succeeded" and done.finished_at == 30.0
    assert done.last_step == "execute" and done.tool_calls == 3 and done.report_json == '{"ok": true}'
    assert store.update_progress(j1.id, last_step="after", tool_calls=9) is False

    # 终态 CAS 全部返回 None 且不改动原记录
    assert store.transition_status(j1.id, "failed", now=40.0) is None
    assert store.transition_status(j1.id, "cancelled", now=40.0) is None
    assert store.request_cancel(j1.id) is None
    kept = store.get_job(j1.id)
    assert kept is not None and kept.status == "succeeded" and kept.finished_at == 30.0 and kept.tool_calls == 3

    # queued -> cancelled 与 running -> failed
    cancelled = store.transition_status(j2.id, "cancelled", from_statuses="queued", error_code="cancelled_by_user")
    assert cancelled is not None and cancelled.status == "cancelled" and cancelled.error_code == "cancelled_by_user"
    assert store.transition_status(j2.id, "running") is None

    assert store.request_cancel(j3.id, user_id=U2) is None  # 跨用户不可请求取消
    flagged = store.request_cancel(j3.id, user_id=U1)
    assert flagged is not None and flagged.cancel_requested is True
    assert store.transition_status(j3.id, "running", from_statuses="queued", now=50.0) is not None
    failed = store.transition_status(
        j3.id, "failed", from_statuses="running", error_code="timeout", error_detail="x" * 700, now=60.0
    )
    assert failed is not None and failed.status == "failed" and len(failed.error_detail or "") == 500
    assert store.transition_status(j3.id, "succeeded") is None


def test_concurrent_create_assigns_unique_numbers(store: JobStore):
    total = 32
    barrier = threading.Barrier(8)

    def worker(idx: int) -> int:
        barrier.wait()
        job = _create(store, user_id=U1, title=f"任务{idx}")
        return job.number

    with ThreadPoolExecutor(max_workers=8) as pool:
        numbers = list(pool.map(worker, range(total)))

    assert sorted(numbers) == list(range(1, total + 1))
    other = _create(store, user_id=U2, title="其他用户")
    assert other.number == 1


def test_inbox_drain_once_under_concurrency(store: JobStore):
    job = _create(store)
    store.add_inbox_item(job.id, "补充一", now=1.0)
    store.add_inbox_item(job.id, "补充二", now=2.0)
    assert store.count_unabsorbed_inbox(job.id) == 2

    barrier = threading.Barrier(6)

    def drain(_: int):
        barrier.wait()
        return store.drain_inbox(job.id, now=10.0)

    with ThreadPoolExecutor(max_workers=6) as pool:
        batches = list(pool.map(drain, range(6)))

    non_empty = [b for b in batches if b]
    assert len(non_empty) == 1
    assert [item.text for item in non_empty[0]] == ["补充一", "补充二"]
    assert all(item.absorbed_at == 10.0 for item in non_empty[0])
    assert store.count_unabsorbed_inbox(job.id) == 0
    assert store.drain_inbox(job.id, now=11.0) == []


def test_delivery_idempotent_and_blob_storage(store: JobStore):
    job = _create(store)
    d1, created1 = store.enqueue_delivery(job_id=job.id, dedupe_key="report", kind="text", text="结果正文", now=100.0)
    d2, created2 = store.enqueue_delivery(job_id=job.id, dedupe_key="report", kind="text", text="重复正文", now=101.0)
    assert created1 is True and created2 is False
    assert d1.id == d2.id and d2.text == "结果正文"

    payload = b"hello-job-artifact"
    digest = hashlib.sha256(payload).hexdigest()
    f1, f_created1 = store.enqueue_delivery(
        job_id=job.id,
        dedupe_key=f"file:report.txt:{digest}",
        kind="file",
        data=payload,
        filename="report.txt",
        mime="text/plain",
        status="pending",
        next_attempt_at=50.0,
        now=102.0,
    )
    f2, f_created2 = store.enqueue_delivery(
        job_id=job.id,
        dedupe_key=f"file:report.txt:{digest}",
        kind="file",
        data=payload,
        filename="report.txt",
        mime="text/plain",
        now=103.0,
    )
    assert f_created1 is True and f_created2 is False and f1.id == f2.id
    assert f1.blob_path is not None
    expected_path = os.path.join(store.files_dir, job.id, digest[:16])
    assert os.path.abspath(f1.blob_path) == os.path.abspath(expected_path)
    assert f1.size == len(payload)
    assert store.read_blob(f1.blob_path) == payload

    due = store.list_due_deliveries(now=60.0)
    assert [d.id for d in due] == [d1.id, f1.id]
    updated = store.update_delivery_status(f1.id, status="failed", attempts=3, error="push failed")
    assert updated is not None and updated.status == "failed" and updated.attempts == 3
    assert store.requeue_deliveries(job.id, statuses=("failed",), now=200.0) == 1
    requeued = [d for d in store.get_deliveries(job.id) if d.id == f1.id][0]
    assert requeued.status == "pending" and requeued.attempts == 0 and requeued.next_attempt_at == 200.0


def test_recover_unfinished_marks_queued_and_running_failed(store: JobStore):
    j_queued = _create(store, title="排队中", now=1.0)
    j_running = _create(store, title="运行中", now=2.0)
    j_done = _create(store, title="已完成", now=3.0)
    store.transition_status(j_running.id, "running", from_statuses="queued", now=4.0)
    store.transition_status(j_done.id, "running", from_statuses="queued", now=5.0)
    store.transition_status(j_done.id, "succeeded", from_statuses="running", now=6.0)

    recovered = store.recover_unfinished(now=100.0)
    assert [j.id for j in recovered] == [j_queued.id, j_running.id]
    for job in recovered:
        assert job.status == "failed" and job.error_code == "process_restart" and job.finished_at == 100.0
    kept = store.get_job(j_done.id)
    assert kept is not None and kept.status == "succeeded" and kept.error_code is None


def test_purge_expired_deletes_only_old_terminal_jobs_and_files(store: JobStore):
    now = 30 * 86400.0
    old_done = _create(store, title="过期完成", now=1.0)
    store.transition_status(old_done.id, "running", now=2.0)
    store.transition_status(old_done.id, "succeeded", now=10.0)
    store.add_inbox_item(old_done.id, "旧补充", now=3.0)
    d_old, _ = store.enqueue_delivery(job_id=old_done.id, dedupe_key="file:a.bin:1", kind="file", data=b"old")
    assert d_old.blob_path is not None and os.path.exists(d_old.blob_path)

    fresh_done = _create(store, title="未过期完成", now=now - 5 * 86400.0)
    store.transition_status(fresh_done.id, "running", now=now - 5 * 86400.0 + 1)
    store.transition_status(fresh_done.id, "failed", error_code="timeout", now=now - 5 * 86400.0 + 2)
    d_fresh, _ = store.enqueue_delivery(job_id=fresh_done.id, dedupe_key="file:b.bin:2", kind="file", data=b"fresh")

    old_queued = _create(store, title="旧排队", now=1.0)
    old_running = _create(store, title="旧运行", now=1.0)
    store.transition_status(old_running.id, "running", now=2.0)
    d_run, _ = store.enqueue_delivery(job_id=old_running.id, dedupe_key="file:c.bin:3", kind="file", data=b"run")

    deleted = store.purge_expired(now=now, retention_days=14)
    assert deleted == 1
    assert store.get_job(old_done.id) is None
    assert store.get_deliveries(old_done.id) == []
    assert store.count_unabsorbed_inbox(old_done.id) == 0
    assert not os.path.exists(d_old.blob_path)
    assert not os.path.exists(os.path.join(store.files_dir, old_done.id))

    assert store.get_job(fresh_done.id) is not None and d_fresh.blob_path and os.path.exists(d_fresh.blob_path)
    assert store.get_job(old_queued.id) is not None
    assert store.get_job(old_running.id) is not None and d_run.blob_path and os.path.exists(d_run.blob_path)


def test_unconsumed_results_and_user_listing(store: JobStore):
    j_active = _create(store, session_id="s1", now=1.0)
    store.transition_status(j_active.id, "running", now=2.0)
    j_queued = _create(store, session_id="s1", now=3.0)
    finished_ids = []
    for i in range(6):
        j = _create(store, session_id="s1", title=f"完成{i}", now=10.0 + i)
        store.transition_status(j.id, "running", now=20.0 + i)
        store.transition_status(j.id, "succeeded", now=30.0 + i)
        finished_ids.append(j.id)

    listed = store.list_user_jobs(U1, recent_finished=5)
    assert [j.id for j in listed] == [j_active.id, j_queued.id, *reversed(finished_ids[1:])]
    assert store.count_active_jobs(U1) == 2

    unconsumed = store.list_unconsumed_results("s1")
    assert [j.id for j in unconsumed] == finished_ids
    assert store.mark_results_consumed(finished_ids[:2], now=99.0) == 2
    assert [j.id for j in store.list_unconsumed_results("s1")] == finished_ids[2:]


def test_change_listeners_and_singleton(tmp_path, caplog):
    calls: list[int] = []

    def bad_listener():
        raise RuntimeError("secret-detail")

    def good_listener():
        calls.append(1)

    s = JobStore(str(tmp_path / "jobs.db"), files_dir=str(tmp_path / "files"))
    s.add_change_listener(bad_listener)
    s.add_change_listener(good_listener)
    with caplog.at_level(logging.WARNING, logger="app.infra.job_store"):
        _create(s)
    assert calls == [1]
    assert any("RuntimeError" in r.getMessage() and "secret-detail" not in r.getMessage() for r in caplog.records)
    s.remove_change_listener(good_listener)
    _create(s)
    assert calls == [1]
    s.close()

    job_store.close_job_store()
    singleton = job_store.get_job_store()
    try:
        assert singleton is job_store.get_job_store()
        assert os.path.abspath(singleton.path) == os.path.abspath(config.JOBS_DB_PATH)
        assert os.path.abspath(singleton.files_dir) == os.path.abspath(config.JOB_FILES_DIR)
    finally:
        job_store.close_job_store()
    assert job_store._store is None


def test_job_config_defaults_clamping_and_isolation():
    assert "gnk48-test-" in config.JOBS_DB_PATH
    assert "gnk48-test-" in config.JOB_FILES_DIR

    code = """
from app import config
assert config.JOB_MAX_RUNNING_PER_USER == 3
assert config.JOB_MAX_QUEUED_PER_USER == 5
assert config.JOB_MAX_RUNNING_GLOBAL == 8
assert config.JOB_MAX_TOOL_CALLS == 40
assert config.JOB_TIMEOUT_SECONDS == 1800
assert config.JOB_MAX_INBOX == 10
assert config.JOB_REPORT_MAX_CHARS == 1500
assert config.JOB_DAILY_MINUTES_PER_MEMBER == 0
assert config.JOB_RETENTION_DAYS == 14
assert config.effective_job_max_running_per_user() == 3
assert config.effective_job_max_running_global() == 8
"""
    env = dict(os.environ)
    for k in (
        "JOB_MAX_RUNNING_PER_USER",
        "JOB_MAX_QUEUED_PER_USER",
        "JOB_MAX_RUNNING_GLOBAL",
        "JOB_MAX_TOOL_CALLS",
        "JOB_TIMEOUT_SECONDS",
        "JOB_MAX_INBOX",
        "JOB_REPORT_MAX_CHARS",
        "JOB_DAILY_MINUTES_PER_MEMBER",
        "JOB_RETENTION_DAYS",
        "MODAL_MAX_SANDBOXES_PER_USER",
        "MODAL_MAX_SANDBOXES_TOTAL",
    ):
        env[k] = ""
    res = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(ROOT), capture_output=True, text=True)
    assert res.returncode == 0, res.stderr

    clamped_code = """
from app import config
assert config.JOB_MAX_RUNNING_PER_USER == 8
assert config.JOB_MAX_QUEUED_PER_USER == 0
assert config.JOB_MAX_RUNNING_GLOBAL == 32
assert config.JOB_MAX_TOOL_CALLS == 5
assert config.JOB_TIMEOUT_SECONDS == 3300
assert config.JOB_MAX_INBOX == 30
assert config.JOB_REPORT_MAX_CHARS == 200
assert config.JOB_DAILY_MINUTES_PER_MEMBER == 100000
assert config.JOB_RETENTION_DAYS == 1
assert config.effective_job_max_running_per_user() == 1
assert config.effective_job_max_running_global() == 2
"""
    env2 = dict(env)
    env2.update(
        {
            "JOB_MAX_RUNNING_PER_USER": "99",
            "JOB_MAX_QUEUED_PER_USER": "-5",
            "JOB_MAX_RUNNING_GLOBAL": "999",
            "JOB_MAX_TOOL_CALLS": "1",
            "JOB_TIMEOUT_SECONDS": "99999",
            "JOB_MAX_INBOX": "100",
            "JOB_REPORT_MAX_CHARS": "10",
            "JOB_DAILY_MINUTES_PER_MEMBER": "9999999",
            "JOB_RETENTION_DAYS": "0",
            "MODAL_MAX_SANDBOXES_PER_USER": "2",
            "MODAL_MAX_SANDBOXES_TOTAL": "3",
        }
    )
    res2 = subprocess.run([sys.executable, "-c", clamped_code], env=env2, cwd=str(ROOT), capture_output=True, text=True)
    assert res2.returncode == 0, res2.stderr
