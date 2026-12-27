"""S1-1 沙箱前置改造测试：分锁、钉住、产物轮转（全部离线，使用 FakeModal）。"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import pytest

from app import config
from app.infra import modal_sandbox
from app.infra.sandbox_types import SandboxUnavailable
from tests._fake_modal import Block, Call, FakeModal, Hang, Out

UID = "member001"
UID2 = "member002"
UID3 = "member003"


def _run_async(fn, *args, **kwargs) -> Future:
    fut: Future = Future()

    def worker() -> None:
        try:
            fut.set_result(fn(*args, **kwargs))
        except BaseException as exc:
            fut.set_exception(exc)

    threading.Thread(target=worker, daemon=True).start()
    return fut


def _wait_until(predicate, *, timeout: float = 5.0, what: str = "条件") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"等待超时（{timeout}s）：{what}")


@pytest.fixture
def modal_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    audit_path = tmp_path / "audit" / "modal_audit.log"
    monkeypatch.setattr(config, "MODAL_AUDIT_LOG", str(audit_path))
    monkeypatch.setattr(config, "MODAL_MAX_SANDBOXES_PER_USER", 2)
    monkeypatch.setattr(config, "MODAL_MAX_SANDBOXES_TOTAL", 4)
    monkeypatch.setattr(config, "CLOUD_FILE_DELIVERY_ENABLED", True)
    fake = FakeModal()
    fake.publish_default_image()
    modal_sandbox.set_modal_module(fake)

    class Env:
        def __init__(self) -> None:
            self.fake = fake
            self.audit_path = audit_path

        def audit(self) -> list[dict[str, Any]]:
            if not self.audit_path.exists():
                return []
            return [
                json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines() if line.strip()
            ]

    try:
        yield Env()
    finally:
        modal_sandbox.set_modal_module(None)


def _touch(pool: modal_sandbox.ModalSandboxPool, user_id: str, session_id: str, cmd: str = "true"):
    with pool.lease(user_id, session_id) as sb:
        assert sb is not None
        return sb.execute(cmd)


def test_upload_and_download_succeed_while_command_blocked(modal_env):
    """一个命令阻塞中，同会话上传与下载都能完成，且状态锁未被持有。"""
    pool = modal_sandbox.get_pool()
    modal_env.fake.on_exec_all("hold-cmd", Hang())

    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        exec_fut = _run_async(sb.execute, "hold-cmd")
        _wait_until(
            lambda: modal_env.fake.created and modal_env.fake.created[0].wait_for_proc("hold-cmd", timeout=0.01),
            what="hold-cmd 开始运行",
        )
        fsb = modal_env.fake.created[0]

        acquired = sb._state_lock.acquire(blocking=False)
        try:
            assert acquired, "执行命令期间不得持有状态锁"
        finally:
            if acquired:
                sb._state_lock.release()

        up_fut = _run_async(sb.upload_files, [("/work/uploads/hello.txt", b"hello s1")])
        up_res = up_fut.result(timeout=5.0)
        assert up_res[0].error is None
        assert fsb.filesystem.get("/work/uploads/hello.txt") == b"hello s1"

        dl_fut = _run_async(sb.download_files, ["/work/uploads/hello.txt"])
        dl_res = dl_fut.result(timeout=5.0)
        assert dl_res[0].error is None and dl_res[0].content == b"hello s1"

        assert not exec_fut.done(), "上传下载完成时，阻塞命令仍应在运行"
        fsb.hanging()[0].fire_inner_timeout()
        assert exec_fut.result(timeout=5.0).exit_code == 124


def test_commands_and_scan_remain_mutually_exclusive(modal_env):
    """两个命令及产物扫描之间仍然由执行锁互斥。"""
    pool = modal_sandbox.get_pool()
    modal_env.fake.on_exec_all("serial-a", Hang())

    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        job_a = _run_async(sb.execute, "serial-a")
        _wait_until(
            lambda: modal_env.fake.created and modal_env.fake.created[0].wait_for_proc("serial-a", timeout=0.01),
            what="serial-a 开始运行",
        )
        fsb = modal_env.fake.created[0]

        job_b = _run_async(sb.execute, "serial-b")
        job_py = _run_async(sb.run_python, "print('hi')")
        job_scan = _run_async(sb.collect_new_outputs)
        time.sleep(0.25)

        assert fsb.calls("serial-b") == []
        assert fsb.calls(lambda inner: len(inner) >= 3 and inner[0] == "python") == []
        assert fsb.calls(["find", "/work/outputs"]) == []

        fsb.hanging()[0].fire_inner_timeout()
        assert job_a.result(timeout=5.0).exit_code == 124
        assert job_b.result(timeout=5.0).exit_code == 0
        assert job_py.result(timeout=5.0).exit_code == 0
        assert job_scan.result(timeout=5.0).images == []
        assert len(fsb.calls("serial-b")) == 1


def test_state_lock_not_held_during_create_or_mkdir(modal_env):
    """创建沙箱与初始化目录 mkdir -p 时不得持有状态锁，且并发请求只建一个沙箱。"""
    pool = modal_sandbox.get_pool()
    gate = threading.Event()
    mkdir_lock_free: list[bool] = []

    modal_env.fake.on_create(Block(gate))

    def check_mkdir(fsb, _inner):
        got = sb._state_lock.acquire(blocking=False)
        mkdir_lock_free.append(got)
        if got:
            sb._state_lock.release()
        fsb.filesystem.make_directory("/work/outputs", create_parents=True)
        fsb.filesystem.make_directory("/work/.sandbox", create_parents=True)
        return Out()

    modal_env.fake.on_exec_all(["mkdir", "-p"], Call(check_mkdir))

    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        up1 = _run_async(sb.upload_files, [("/work/uploads/a.txt", b"a")])
        _wait_until(lambda: len(modal_env.fake.create_attempts) == 1, what="首次创建开始")
        up2 = _run_async(sb.upload_files, [("/work/uploads/b.txt", b"b")])

        got = sb._state_lock.acquire(blocking=False)
        try:
            assert got, "Sandbox.create 期间不得持有状态锁"
        finally:
            if got:
                sb._state_lock.release()

        gate.set()
        assert up1.result(timeout=5.0)[0].error is None
        assert up2.result(timeout=5.0)[0].error is None
        assert len(modal_env.fake.created) == 1
        assert mkdir_lock_free == [True]


def test_close_during_create_terminates_late_sandbox(modal_env):
    """创建期间调用 close()：晚到的沙箱必须被立即终止，不得挂到实例上。"""
    pool = modal_sandbox.get_pool()
    gate = threading.Event()
    modal_env.fake.on_create(Block(gate))

    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        up = _run_async(sb.upload_files, [("/work/uploads/a.txt", b"a")])
        _wait_until(lambda: len(modal_env.fake.create_attempts) == 1, what="创建开始")
        sb.close("test_close")
        gate.set()

        res = up.result(timeout=5.0)
        assert res[0].error is not None
        assert len(modal_env.fake.created) == 1
        assert not modal_env.fake.created[0].alive
        assert sb._sb is None


def test_concurrent_dead_sandbox_does_not_clobber_new_sandbox(modal_env):
    """旧沙箱上的并发失败晚收尾时，不得把已经建好的新沙箱标死。"""
    pool = modal_sandbox.get_pool()
    modal_env.fake.on_exec_all("hold-old", Hang())

    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        exec_fut = _run_async(sb.execute, "hold-old")
        _wait_until(
            lambda: modal_env.fake.created and modal_env.fake.created[0].wait_for_proc("hold-old", timeout=0.01),
            what="hold-old 开始运行",
        )
        sb1 = modal_env.fake.created[0]
        sb1._die(137, "oom")
        # 立刻通过 upload_files 触发重建 sb2，再等待旧命令线程收尾
        up_res = sb.upload_files([("/work/uploads/new.txt", b"ok")])
        assert up_res[0].error is None
        assert len(modal_env.fake.created) == 2
        sb2 = modal_env.fake.created[1]

        exec_fut.result(timeout=5.0)
        assert sb._sb is sb2
        assert sb2.alive


def test_pin_protects_from_user_and_global_eviction(modal_env, monkeypatch: pytest.MonkeyPatch):
    """到达每用户 / 全局上限时钉住的沙箱不被驱逐，未钉住的会；释放后可驱逐。"""
    pool = modal_sandbox.ModalSandboxPool(modal_env.fake, clock=modal_env.fake.clock)
    try:
        # 每用户上限 2：s1 最久未用但被钉住，s3 应驱逐 s2
        _touch(pool, UID, "s1")
        modal_env.fake.clock.advance(1)
        _touch(pool, UID, "s2")
        modal_env.fake.clock.advance(1)
        release_s1 = pool.pin_session(UID, "s1")
        _touch(pool, UID, "s3")

        s1, s2, s3 = modal_env.fake.created
        assert s1.alive and not s2.alive and s3.alive

        # 全被钉住时拒绝，且不驱逐任何一个
        release_s3 = pool.pin_session(UID, "s3")
        with pytest.raises(SandboxUnavailable):
            _touch(pool, UID, "s4")
        assert s1.alive and s3.alive

        # 释放 s1 后 s4 驱逐 s1（最久未用）
        release_s1()
        modal_env.fake.clock.advance(1)
        _touch(pool, UID, "s4")
        s4 = modal_env.fake.created[3]
        assert not s1.alive and s3.alive and s4.alive
        release_s3()
    finally:
        pool.shutdown(deadline_s=2.0)

    # 全局上限 2：跨用户驱逐跳过被钉住的条目
    monkeypatch.setattr(config, "MODAL_MAX_SANDBOXES_TOTAL", 2)
    fake2 = FakeModal()
    fake2.publish_default_image()
    pool2 = modal_sandbox.ModalSandboxPool(fake2, clock=fake2.clock)
    try:
        _touch(pool2, UID, "s1")
        fake2.clock.advance(1)
        _touch(pool2, UID2, "s1")
        fake2.clock.advance(1)
        rel = pool2.pin_session(UID, "s1")
        _touch(pool2, UID3, "s1")
        u1, u2, u3 = fake2.created
        assert u1.alive and not u2.alive and u3.alive
        rel()
    finally:
        pool2.shutdown(deadline_s=2.0)


def test_pin_nested_and_idempotent_release(modal_env):
    """同一键嵌套钉住需要全部释放后才可驱逐；单个释放函数重复 / 并发调用幂等。"""
    pool = modal_sandbox.ModalSandboxPool(modal_env.fake, clock=modal_env.fake.clock)
    try:
        _touch(pool, UID, "s1")
        modal_env.fake.clock.advance(1)
        _touch(pool, UID, "s2")
        modal_env.fake.clock.advance(1)

        r1 = pool.pin_session(UID, "s1")
        r2 = pool.pin_session(UID, "s1")
        # 多线程重复调用 r1 只能减一次计数
        futs = [_run_async(r1) for _ in range(5)]
        for f in futs:
            f.result(timeout=5.0)

        # r2 仍在，s1 依然受保护，驱逐的是 s2
        _touch(pool, UID, "s3")
        s1, s2, s3 = modal_env.fake.created
        assert s1.alive and not s2.alive and s3.alive

        r2()
        r2()
        modal_env.fake.clock.advance(1)
        _touch(pool, UID, "s4")
        assert not s1.alive and s3.alive and modal_env.fake.created[3].alive
    finally:
        pool.shutdown(deadline_s=2.0)


def test_pin_before_pool_or_sandbox_creation(modal_env, monkeypatch: pytest.MonkeyPatch):
    """池未创建或沙箱未创建时钉住同样有效，且池未创建时不触发 import modal。"""

    # 1) 池未创建时：不调 load_modal
    def fail_load():
        raise AssertionError("pin_session 在池未创建时不得调用 load_modal")

    with monkeypatch.context() as mp:
        mp.setattr(modal_sandbox, "load_modal", fail_load)
        rel_noop = modal_sandbox.pin_session(UID, "never")
        rel_noop()

    # 2) 先钉住再创建池和沙箱
    release = modal_sandbox.pin_session(UID, "s1")
    assert modal_sandbox._pool is None and modal_env.fake.created == []

    pool = modal_sandbox.get_pool()
    _touch(pool, UID, "s1")
    modal_env.fake.clock.advance(1)
    _touch(pool, UID, "s2")
    modal_env.fake.clock.advance(1)
    _touch(pool, UID, "s3")
    s1, s2, s3 = modal_env.fake.created
    assert s1.alive and not s2.alive and s3.alive

    release()
    modal_env.fake.clock.advance(1)
    _touch(pool, UID, "s4")
    assert not s1.alive and s3.alive and modal_env.fake.created[3].alive


def test_pin_protects_from_stale_pre_prune(modal_env):
    """被钉住的空闲沙箱即使超过 stale_after 也不会被提前预剪枝驱逐。"""
    pool = modal_sandbox.ModalSandboxPool(modal_env.fake, clock=modal_env.fake.clock)
    try:
        _touch(pool, UID, "s1")
        rel = pool.pin_session(UID, "s1")
        modal_env.fake.clock.advance(config.MODAL_IDLE_TIMEOUT_SECONDS + 120)
        _touch(pool, UID, "s2")
        s1, s2 = modal_env.fake.created
        assert s1.alive and s2.alive

        rel()
        _touch(pool, UID, "s3")
        assert not s1.alive and s2.alive
    finally:
        pool.shutdown(deadline_s=2.0)


def test_rotate_moves_outputs_clears_fingerprints_and_audits(modal_env):
    """轮转后文件出现在历史目录、再次收集为空、指纹被清空且记审计。"""
    pool = modal_sandbox.get_pool()
    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        sb._ensure()
    fsb = modal_env.fake.created[0]
    fsb.filesystem.put("/work/outputs/report.txt", b"hello")
    fsb.filesystem.put("/work/outputs/.hidden", b"dot")
    fsb.filesystem.put("/work/outputs/sub/nested.txt", b"sub")
    mtime_same = modal_env.fake.clock.now()

    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        collected = sb.collect_new_outputs()
        assert {f.name for f in collected.files} == {"report.txt"}

    ok = modal_sandbox.rotate_session_outputs(UID, "s1", "job-1")
    assert ok is True
    assert fsb.filesystem.get("/work/outputs/report.txt") is None
    assert fsb.filesystem.get("/work/outputs/.hidden") is None
    assert fsb.filesystem.get("/work/outputs/sub/nested.txt") is None
    assert fsb.filesystem.get("/work/history/job-1/report.txt") == b"hello"
    assert fsb.filesystem.get("/work/history/job-1/.hidden") == b"dot"
    assert fsb.filesystem.get("/work/history/job-1/sub/nested.txt") == b"sub"

    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        after = sb.collect_new_outputs()
        assert after.files == [] and after.images == [] and after.other_files == []

    # 放入完全同名、同大小、同 mtime 的新文件：因为指纹已清空，仍应被收集到
    assert modal_env.fake.clock.now() == mtime_same
    fsb.filesystem.put("/work/outputs/report.txt", b"hello")
    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        again = sb.collect_new_outputs()
        assert [f.name for f in again.files] == ["report.txt"]

    rot_audits = [r for r in modal_env.audit() if r.get("event") == "rotate_outputs"]
    assert rot_audits and rot_audits[-1]["label"] == "job-1" and rot_audits[-1]["ok"] is True
    assert rot_audits[-1]["moved"] == 3


@pytest.mark.parametrize("bad_label", ["", "../x", "a/b", "job 1", "job-1\n", "job.1", "a;rm", "中文", None, 123])
def test_rotate_rejects_invalid_labels(modal_env, bad_label):
    """非法 label 直接抛 ValueError，即使池或沙箱尚未创建。"""
    with pytest.raises(ValueError):
        modal_sandbox.rotate_session_outputs(UID, "s1", bad_label)
    assert modal_env.fake.created == []


def test_rotate_without_sandbox_or_dead_does_not_create(modal_env):
    """池未创建、会话无沙箱、沙箱已失效时轮转什么都不做，不得创建沙箱。"""
    assert modal_sandbox.rotate_session_outputs(UID, "s1", "leftover-1") is False
    assert modal_sandbox._pool is None and modal_env.fake.created == []

    pool = modal_sandbox.get_pool()
    assert modal_sandbox.rotate_session_outputs(UID, "s1", "leftover-2") is False
    assert modal_env.fake.created == []

    _touch(pool, UID, "s1")
    assert len(modal_env.fake.created) == 1
    fsb = modal_env.fake.created[0]
    fsb._die(137, "oom")
    assert modal_sandbox.rotate_session_outputs(UID, "s1", "leftover-3") is False
    assert len(modal_env.fake.created) == 1


def test_rotate_waits_for_running_command(modal_env):
    """轮转持有执行锁，等待正在执行的命令结束后再搬运产物。"""
    pool = modal_sandbox.get_pool()
    modal_env.fake.on_exec_all("hold-rot", Hang())

    with pool.lease(UID, "s1") as sb:
        assert sb is not None
        exec_fut = _run_async(sb.execute, "hold-rot")
        _wait_until(
            lambda: modal_env.fake.created and modal_env.fake.created[0].wait_for_proc("hold-rot", timeout=0.01),
            what="hold-rot 开始运行",
        )
        fsb = modal_env.fake.created[0]
        fsb.filesystem.put("/work/outputs/done.txt", b"data")

        rot_fut = _run_async(modal_sandbox.rotate_session_outputs, UID, "s1", "job-2")
        time.sleep(0.25)
        assert not rot_fut.done()
        assert fsb.calls(lambda inner: len(inner) >= 3 and "gnk48_rotate_outputs" in inner[2]) == []

        fsb.hanging()[0].fire_inner_timeout()
        assert exec_fut.result(timeout=5.0).exit_code == 124
        assert rot_fut.result(timeout=5.0) is True
        assert fsb.filesystem.get("/work/history/job-2/done.txt") == b"data"
