"""app/services/job_service.py 集成测试（假模型 + FakeModal，覆盖任务卡全部 18 项）。"""

import asyncio
import io
import json
import re
import threading
import time
from typing import Any

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from PIL import Image

from app import config
from app.infra import job_store, modal_sandbox, session_store
from app.infra.job_store import JobStore
from app.infra.sandbox_types import SandboxUnavailable
from app.infra.session_store import SessionStore
from app.runtime import job_context, outbox, progress, steering, trace_recorder
from app.services import job_service
from app.tools import code_tools
from app.utils import logctx
from app.utils.context import RequestContext, get_request_context, reset_request_context, set_request_context
from tests._fake_modal import FakeModal, Hang

U1 = "USER0001AAAA"
U2 = "USER0002BBBB"


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=color).save(buf, format="PNG")
    return buf.getvalue()


async def _wait_until(pred, *, timeout: float = 10.0, step: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(step)
    raise AssertionError(f"条件在 {timeout}s 内未满足")


class _FakeCheckpointer:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def adelete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)


class _FuncAgent:
    """可控的假 agent：handler(input_text, cfg) -> dict | raise。"""

    def __init__(self, handler):
        self._handler = handler

    async def ainvoke(self, inp: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
        msgs = inp.get("messages") or []
        text = str(msgs[-1].content) if msgs else ""
        return await self._handler(text, cfg)


@pytest.fixture
def svc_env(tmp_path, monkeypatch):
    jstore = JobStore(str(tmp_path / "jobs.db"), files_dir=str(tmp_path / "job_files"))
    sstore = SessionStore(str(tmp_path / "sessions.db"))
    job_store.set_job_store(jstore)
    session_store.set_store(sstore)

    log_dir = tmp_path / "logs"
    monkeypatch.setattr(config, "APP_LOG_DIR", str(log_dir))
    monkeypatch.setattr(config, "APP_TRACE", True)
    monkeypatch.setattr(config, "CLI_METRICS", "0")
    monkeypatch.setattr(config, "CLOUD_FILE_DELIVERY_ENABLED", True)
    monkeypatch.setattr(config, "DEPLOY_MODE", "cloud")
    monkeypatch.setattr(config, "MODAL_DISABLED", False)
    monkeypatch.setattr(config, "MODAL_MAX_SANDBOXES_PER_USER", 4)
    monkeypatch.setattr(config, "MODAL_MAX_SANDBOXES_TOTAL", 10)
    monkeypatch.setattr(config, "JOB_MAX_RUNNING_PER_USER", 3)
    monkeypatch.setattr(config, "JOB_MAX_RUNNING_GLOBAL", 8)
    monkeypatch.setattr(config, "JOB_TIMEOUT_SECONDS", 60)
    monkeypatch.setattr(config, "JOB_MAX_TOOL_CALLS", 40)

    fake_modal = FakeModal()
    fake_modal.publish_default_image()
    modal_sandbox.set_modal_module(fake_modal)
    trace_recorder._reset_for_tests()
    job_service.reset_for_tests()

    cp = _FakeCheckpointer()
    yield {
        "jstore": jstore,
        "sstore": sstore,
        "modal": fake_modal,
        "cp": cp,
        "log_dir": log_dir,
    }

    job_service.reset_for_tests()
    modal_sandbox.set_modal_module(None)
    trace_recorder._reset_for_tests()
    job_store.set_job_store(None)
    session_store.set_store(None)
    jstore.close()
    sstore.close()


def _new_session(sstore: SessionStore, user_id: str = U1, title: str = "会话") -> str:
    return sstore.create_session(title=title, user_id=user_id).id


def _create_job(
    jstore: JobStore,
    sid: str,
    *,
    user_id: str = U1,
    channel: str = "chat",
    title: str = "计算任务",
    request_text: str = "算一下",
    brief: str = "",
    spawn_seq: int = 0,
    parent_turn: str = "p00112",
):
    return jstore.create_job(
        user_id=user_id,
        session_id=sid,
        channel=channel,
        title=title,
        request_text=request_text,
        brief=brief,
        target_id="OPENID_TEST_01" if channel == "chat" else "",
        parent_turn=parent_turn,
        spawn_seq=spawn_seq,
    )


async def test_1_context_isolation_and_trace_and_rotation_labels(svc_env):
    jstore, sstore, cp, log_dir = svc_env["jstore"], svc_env["sstore"], svc_env["cp"], svc_env["log_dir"]
    sid = _new_session(sstore)

    rotations: list[str] = []
    orig_rotate = modal_sandbox.rotate_session_outputs

    def spy_rotate(u, s, label):
        rotations.append(label)
        return orig_rotate(u, s, label)

    modal_sandbox_patch = spy_rotate
    captured: dict[str, Any] = {}
    seen_cfg: dict[str, Any] = {}

    async def handler(_text, cfg):
        seen_cfg.update(cfg)
        ctx = get_request_context()
        run = job_context.current()
        captured["ctx"] = ctx
        captured["turn"] = logctx.current_turn()
        captured["outbox_len"] = len(outbox.current())
        captured["steer"] = steering.current()
        captured["progress"] = progress.current()
        captured["job_id"] = run.job_id if run else None
        outbox.push({"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}})
        assert run is not None
        assert run.try_set_report(job_context.JobReport(user_reply="隔离正常", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    orig_attr = modal_sandbox.rotate_session_outputs
    modal_sandbox.rotate_session_outputs = modal_sandbox_patch  # type: ignore[assignment]
    try:
        # 父回合绑满哨兵 ContextVar
        p_ctx = RequestContext(user_id="parent-u", session_id="parent-s", is_owner=True, raw_id="parent-raw")
        t_req = set_request_context(p_ctx)
        t_out = outbox.begin()
        outbox.push({"sentinel": "parent"})
        with logctx.log_scope(user_id="parent-u", session_id="parent-s", turn="pturn1"):
            job_service.configure(_FuncAgent(handler), checkpointer=cp)
            job_service.start()
            job = _create_job(jstore, sid, parent_turn="pturn1")
            await _wait_until(lambda: (j := jstore.get_job(job.id)) is not None and j.is_terminal)
            await job_service.shutdown()

            # 父回合 ContextVar 毫发未损
            assert get_request_context() is p_ctx
            assert logctx.current_turn() == "pturn1"
            assert outbox.current() == [{"sentinel": "parent"}]
            assert job_context.current() is None
        reset_request_context(t_req)
        assert t_out is not None
    finally:
        modal_sandbox.rotate_session_outputs = orig_attr  # type: ignore[assignment]

    assert captured["ctx"].user_id == U1
    assert captured["ctx"].session_id == sid
    assert captured["ctx"].channel == "chat"
    assert captured["ctx"].job_id == job.id
    assert captured["turn"] == job.id
    assert captured["outbox_len"] == 0
    assert captured["steer"] is None
    assert captured["progress"] is None
    assert seen_cfg["recursion_limit"] == 10 * config.JOB_MAX_TOOL_CALLS + 50
    assert seen_cfg["configurable"]["thread_id"] == job.id
    assert cp.deleted == [job.id]

    assert len(rotations) == 2
    assert re.fullmatch(rf"leftover-{job.number}-\d+", rotations[0])
    assert rotations[1] == f"job-{job.number}"

    traces = sorted((log_dir / "traces").rglob("*.jsonl"))
    assert len(traces) == 1
    events = [json.loads(line) for line in traces[0].read_text(encoding="utf-8").splitlines()]
    assert events[0]["channel"] == "job"
    assert events[0]["turn"] == job.id
    assert events[0]["parent_turn"] == "pturn1"
    assert events[0]["job_number"] == job.number
    assert events[-1]["event"] == "turn_end" and events[-1]["outcome"] == "ok"


async def test_2_same_session_serial_diff_session_parallel_and_user_cap(svc_env, monkeypatch):
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    monkeypatch.setattr(config, "JOB_MAX_RUNNING_PER_USER", 2)
    monkeypatch.setattr(config, "MODAL_MAX_SANDBOXES_PER_USER", 3)  # effective = 2
    s1 = _new_session(sstore, title="s1")
    s2 = _new_session(sstore, title="s2")
    s3 = _new_session(sstore, title="s3")

    events: list[tuple[str, str]] = []
    gates: dict[str, asyncio.Event] = {}

    async def handler(text, cfg):
        jid = cfg["configurable"]["thread_id"]
        events.append(("start", jid))
        gate = gates.setdefault(jid, asyncio.Event())
        await gate.wait()
        events.append(("end", jid))
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply=f"done {text[:8]}", status="done"))
        return {"messages": [AIMessage(content="done")]}

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        j1 = _create_job(jstore, s1, title="j1")
        j2 = _create_job(jstore, s1, title="j2")  # 同会话 -> 排队
        j3 = _create_job(jstore, s2, title="j3")  # 不同会话 -> 并行
        j4 = _create_job(jstore, s3, title="j4")  # 超过用户并发 2 -> 排队

        await _wait_until(lambda: len([e for e in events if e[0] == "start"]) == 2)
        assert {e[1] for e in events if e[0] == "start"} == {j1.id, j3.id}
        assert jstore.get_job(j2.id).status == "queued"
        assert jstore.get_job(j4.id).status == "queued"

        # 放行 j1：j2（同会话）与 j4（有空名额）应启动
        gates[j1.id].set()
        await _wait_until(lambda: jstore.get_job(j1.id).status == "succeeded")
        await _wait_until(lambda: jstore.get_job(j2.id).status == "running")
        assert jstore.get_job(j4.id).status == "queued"  # 用户上限仍是 2（j2 + j3）

        gates[j3.id].set()
        await _wait_until(lambda: jstore.get_job(j4.id).status == "running")
        gates[j2.id].set()
        gates[j4.id].set()
        await _wait_until(lambda: all(jstore.get_job(x.id).is_terminal for x in (j1, j2, j3, j4)))
    finally:
        await job_service.shutdown()


async def test_3_and_9_cancel_blocked_command_does_not_block_loop_and_holds_artifacts(svc_env):
    jstore, sstore, fake_modal = svc_env["jstore"], svc_env["sstore"], svc_env["modal"]
    s_chat = _new_session(sstore, title="chat")
    s_web = _new_session(sstore, title="web")
    started = asyncio.Event()

    async def handler(_text, _cfg):
        sb = modal_sandbox.get_routed_sandbox()
        # 往 /work/outputs/ 放一个文件供取消后补收
        sb.execute("true")  # 确保创建 FakeSandbox
        cur_sb = fake_modal.created[-1]
        cur_sb.filesystem.put("/work/outputs/partial_report.csv", b"col\n1\n")
        cur_sb.on_exec("sleep_hang", Hang())
        started.set()
        await asyncio.to_thread(sb.execute, "sleep_hang")
        return {"messages": [AIMessage(content="unreachable")]}

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        j_chat = _create_job(jstore, s_chat, channel="chat", title="长命令")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        await _wait_until(lambda: bool(fake_modal.created and fake_modal.created[-1].hanging()))
        sb_chat = fake_modal.created[-1]

        # 取消同时发起一个协程，断言事件循环不被堵住
        t0 = time.monotonic()
        assert job_service.cancel_job(j_chat.id) is True

        async def tick():
            await asyncio.sleep(0.01)
            return time.monotonic() - t0

        elapsed = await asyncio.wait_for(tick(), timeout=1.0)
        assert elapsed < 0.5

        await _wait_until(lambda: jstore.get_job(j_chat.id).status == "cancelled")
        assert len(sb_chat.softkill_scripts) >= 1
        assert jstore.get_job(j_chat.id).error_code == "cancelled_by_user"
        deliveries = jstore.get_deliveries(j_chat.id)
        assert not any(d.kind == "text" for d in deliveries)
        held = [d for d in deliveries if d.status == "held"]
        assert len(held) == 1 and held[0].filename == "partial_report.csv"

        evs = sstore.get_events(s_chat, types=(session_store.EVENT_JOB_RESULT,))
        assert len(evs) == 1
        assert evs[0].payload["status"] == "cancelled"
        assert evs[0].payload["text"] == ""
        assert evs[0].payload["file_names"] == ["partial_report.csv"]
        assert evs[0].payload["artifacts"] == []

        # Web 渠道取消：同样写空 text job_result 且 held 文件落盘
        started.clear()
        j_web = _create_job(jstore, s_web, channel="web", title="网页长命令")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        await _wait_until(lambda: bool(fake_modal.created[-1].hanging()))
        assert job_service.cancel_job(j_web.id) is True
        await _wait_until(lambda: jstore.get_job(j_web.id).status == "cancelled")
        web_held = [d for d in jstore.get_deliveries(j_web.id) if d.status == "held"]
        assert len(web_held) == 1 and web_held[0].filename == "partial_report.csv"

        # 排队中被停在 test_8 中单独断言，这里直接收尾
        await job_service.shutdown()
    finally:
        await job_service.shutdown()


async def test_4_timeout_collects_partial_artifacts(svc_env, monkeypatch):
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    monkeypatch.setattr(config, "JOB_TIMEOUT_SECONDS", 1)
    sid = _new_session(sstore)

    async def handler(_text, _cfg):
        outbox.push_file({"name": "half.txt", "data": b"partial-data", "mime": "text/plain"})
        await asyncio.sleep(30)
        return {"messages": [AIMessage(content="late")]}

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        job = _create_job(jstore, sid, title="超时任务")
        await _wait_until(lambda: jstore.get_job(job.id).is_terminal, timeout=8.0)
        done = jstore.get_job(job.id)
        assert done.status == "failed" and done.error_code == "timeout"
        deliveries = jstore.get_deliveries(job.id)
        texts = [d.text for d in deliveries if d.kind == "text"]
        assert texts == [f"⚠️ 任务 #{job.number}「超时任务」超时已停止，先把已有结果发给你。"]
        assert any(d.kind == "file" and d.filename == "half.txt" and d.status == "pending" for d in deliveries)
    finally:
        await job_service.shutdown()


async def test_5_7_10_17_outcomes_and_result_texts(svc_env):
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]

    async def run_one(mode: str, *, channel: str = "chat", title: str = "T"):
        sid = _new_session(sstore, title=mode)
        job_box: list[Any] = []

        async def handler(_text, _cfg):
            run = job_context.current()
            assert run is not None
            if mode == "done":
                run.try_set_report(
                    job_context.JobReport(user_reply="结论OK", status="done", unverified=("数据截至昨天",))
                )
                return {"messages": [AIMessage(content="Model call limits exceeded: run limit (48/48)")]}
            if mode == "partial_report":
                run.try_set_report(job_context.JobReport(user_reply="做了一半", status="partial"))
                return {"messages": [AIMessage(content="ignored")]}
            if mode == "model_failed":
                run.try_set_report(job_context.JobReport(user_reply="缺关键列", status="failed"))
                return {"messages": [AIMessage(content="ignored")]}
            if mode == "budget":
                return {"messages": [AIMessage(content="Model call limits exceeded: run limit (48/48)")]}
            if mode == "fallback_text":
                return {"messages": [AIMessage(content="正文兜底")]}
            if mode == "fallback_partial":
                return {
                    "messages": [
                        ToolMessage(content="Tool call limit exceeded", tool_call_id="c1", status="error"),
                        AIMessage(content="超预算正文"),
                    ]
                }
            if mode == "empty_fail":
                return {"messages": [AIMessage(content="   ")]}
            if mode == "sandbox_unavail":
                raise SandboxUnavailable("no quota")
            if mode == "boom":
                raise RuntimeError("boom")
            raise AssertionError(mode)

        job_service.configure(_FuncAgent(handler))
        job_service.start()
        try:
            job = _create_job(jstore, sid, channel=channel, title=title)
            job_box.append(job)
            await _wait_until(lambda: jstore.get_job(job.id).is_terminal)
            return (
                jstore.get_job(job.id),
                jstore.get_deliveries(job.id),
                sstore.get_events(sid, types=(session_store.EVENT_JOB_RESULT,)),
            )
        finally:
            await job_service.shutdown()

    j, ds, _ = await run_one("done", title="日报")
    assert j.status == "succeeded" and j.error_code is None
    assert ds[0].text == f"✅ 任务 #{j.number}「日报」完成：\n结论OK\n未核实：数据截至昨天"

    j, ds, _ = await run_one("partial_report", title="半成品")
    assert j.status == "succeeded" and json.loads(j.report_json)["status"] == "partial"
    assert ds[0].text == f"✅ 任务 #{j.number}「半成品」部分完成：\n做了一半"

    j, ds, _ = await run_one("model_failed", title="缺数据")
    assert j.status == "failed" and j.error_code == "model_reported"
    assert ds[0].text == f"❌ 任务 #{j.number}「缺数据」没有完成：\n缺关键列"

    j, ds, _ = await run_one("budget", title="超步数")
    assert j.status == "failed" and j.error_code == "budget"
    assert ds[0].text == f"⚠️ 任务 #{j.number}「超步数」步数用完还没做完，先把已有结果发给你。"

    j, ds, _ = await run_one("fallback_text", title="兜底")
    assert j.status == "succeeded" and json.loads(j.report_json)["status"] == "done"
    assert ds[0].text == f"✅ 任务 #{j.number}「兜底」完成：\n正文兜底"

    j, ds, _ = await run_one("fallback_partial", title="超限兜底")
    assert j.status == "succeeded" and json.loads(j.report_json)["status"] == "partial"
    assert ds[0].text == f"✅ 任务 #{j.number}「超限兜底」部分完成：\n超预算正文"

    j, ds, _ = await run_one("empty_fail", title="空结果")
    assert j.status == "failed" and j.error_code == "exception"
    assert ds[0].text == f"❌ 任务 #{j.number}「空结果」执行出错，没有完成。"

    j, ds, _ = await run_one("sandbox_unavail", title="沙箱挂")
    assert j.status == "failed" and j.error_code == "sandbox_unavailable"
    assert ds[0].text == f"❌ 任务 #{j.number}「沙箱挂」没有完成：代码沙箱暂时不可用，请稍后再试。"

    j, ds, _ = await run_one("boom", title="异常")
    assert j.status == "failed" and j.error_code == "exception"
    assert ds[0].text == f"❌ 任务 #{j.number}「异常」执行出错，没有完成。"

    # Web 渠道不建非 held 投递记录，但写 job_result 事件
    j, ds, evs = await run_one("done", channel="web", title="网页")
    assert j.status == "succeeded" and ds == [] and len(evs) == 1
    assert evs[0].payload["text"].startswith(f"✅ 任务 #{j.number}「网页」完成：")


async def test_8_startup_recovery_and_shutdown_semantics(svc_env):
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    sid = _new_session(sstore)

    # 造崩溃残留：queued 与 running
    j_q = _create_job(jstore, sid, title="重启排队")
    j_r = _create_job(jstore, sid, title="重启运行")
    jstore.transition_status(j_r.id, "running")
    jstore.add_inbox_item(j_r.id, "未读补充")

    started = asyncio.Event()
    rotations: list[str] = []
    orig_rotate = modal_sandbox.rotate_session_outputs
    modal_sandbox.rotate_session_outputs = lambda u, s, l: rotations.append(l) or orig_rotate(u, s, l)  # type: ignore[assignment]
    try:

        async def handler(_text, _cfg):
            started.set()
            await asyncio.sleep(30)
            return {"messages": []}

        job_service.configure(_FuncAgent(handler))
        job_service.start()

        # 启动恢复将两个残留任务标为 process_restart 并写通知
        for old in (j_q, j_r):
            rec = jstore.get_job(old.id)
            assert rec.status == "failed" and rec.error_code == "process_restart"
            ds = jstore.get_deliveries(old.id)
            assert ds and ds[0].text.startswith(f"⚠️ 服务重启，任务 #{old.number}「{old.title}」被中断")
        assert "没有用上" in jstore.get_deliveries(j_r.id)[0].text

        # 起一个新运行任务和一个新排队任务，停机时只标 running 为 shutdown、跳过轮转、queued 保持 queued
        j_live = _create_job(jstore, sid, title="停机运行")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        j_pending = _create_job(jstore, sid, title="停机排队")
        rotations.clear()

        await job_service.shutdown()
        live_done = jstore.get_job(j_live.id)
        assert live_done.status == "failed" and live_done.error_code == "shutdown"
        assert jstore.get_deliveries(j_live.id)[0].text == (
            f"⚠️ 服务重启，任务 #{j_live.number}「停机运行」被中断，需要的话请重新发一次。"
        )
        assert jstore.get_job(j_pending.id).status == "queued"
        assert rotations == []  # 停机路径跳过轮转

        # 单独测 queued 任务被 cancel_job 时也写空 text 的 job_result 事件（评审结论 4）
        assert job_service.cancel_job(j_pending.id) is True
        q_evs = [
            e
            for e in sstore.get_events(sid, types=(session_store.EVENT_JOB_RESULT,))
            if e.payload["job_id"] == j_pending.id
        ]
        assert len(q_evs) == 1 and q_evs[0].payload["status"] == "cancelled" and q_evs[0].payload["text"] == ""
    finally:
        modal_sandbox.rotate_session_outputs = orig_rotate  # type: ignore[assignment]


async def test_12_inbox_notice_and_unused_on_finish(svc_env):
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    sid = _new_session(sstore)

    async def handler(_text, cfg):
        jid = cfg["configurable"]["thread_id"]
        run = job_context.current()
        assert run is not None
        # 模拟吸收一条并写过程回执（评审结论 11）
        run.emit_notice("inbox_received", f"✅ 任务 #{run.number} 已收到你的补充。")
        # 结束瞬间仍有一条未吸收补充
        assert jstore.add_inbox_item(jid, "临结束补充").ok
        run.try_set_report(job_context.JobReport(user_reply="先这样", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        job = _create_job(jstore, sid, channel="chat", title="收件箱")
        await _wait_until(lambda: jstore.get_job(job.id).is_terminal)
        ds = jstore.get_deliveries(job.id)
        by_key = {d.dedupe_key: d for d in ds}
        assert "notice:inbox_received:1" in by_key
        assert "没有用上" in by_key["report"].text
        assert jstore.count_unabsorbed_inbox(job.id) == 0
    finally:
        await job_service.shutdown()


async def test_13_session_reset_filters_history_and_queued_sees_previous(svc_env):
    jstore, sstore, fake_modal = svc_env["jstore"], svc_env["sstore"], svc_env["modal"]
    sid = _new_session(sstore)

    # reset 前的旧消息、旧文件、旧任务
    sstore.emit_event(sid, "user_message", {"text": "重置前问题"})
    sstore.emit_event(sid, "assistant_message", {"text": "重置前回答"})
    sstore.emit_event(
        sid,
        session_store.EVENT_FILE_UPLOADED,
        {"name": "old.csv", "path": "/work/uploads/old.csv", "size": 10, "gen": "g1"},
    )
    old_job = _create_job(jstore, sid, title="重置前任务", spawn_seq=sstore.last_seq(sid))
    jstore.transition_status(old_job.id, "running")
    jstore.finish_job(old_job.id, "succeeded", report_json=json.dumps({"user_reply": "旧任务摘要"}, ensure_ascii=False))

    sstore.emit_event(sid, "session_reset", {})
    sstore.emit_event(sid, "user_message", {"text": "重置后第一句"})
    sstore.emit_event(sid, "assistant_message", {"text": "重置后回复"})
    sstore.emit_event(sid, "user_message", {"text": "触发本任务"})
    spawn_seq = sstore.last_seq(sid)

    seen_inputs: dict[str, str] = {}

    async def handler(text, cfg):
        jid = cfg["configurable"]["thread_id"]
        seen_inputs[jid] = text
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply=f"摘要-{run.number}", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        j1 = _create_job(jstore, sid, title="新任务1", request_text="触发本任务", spawn_seq=spawn_seq)
        j2 = _create_job(jstore, sid, title="新任务2", request_text="接续", spawn_seq=spawn_seq)
        await _wait_until(lambda: jstore.get_job(j1.id).is_terminal and jstore.get_job(j2.id).is_terminal)
    finally:
        await job_service.shutdown()

    in1 = seen_inputs[j1.id]
    assert "重置前问题" not in in1 and "重置前回答" not in in1 and "重置前任务" not in in1 and "old.csv" not in in1
    assert "重置后第一句" in in1 and "重置后回复" in in1
    assert "触发本任务" not in in1.split("</recent_conversation>")[0].split("<recent_conversation>")[-1]

    # 排队的 j2 开始执行时能看到 j1 的结果和历史目录提示
    in2 = seen_inputs[j2.id]
    assert f"#{j1.number}「新任务1」" in in2 and f"摘要-{j1.number}" in in2 and "用前先 ls" in in2
    assert fake_modal is not None


async def test_14_cancel_from_worker_thread_and_no_interrupt_during_finalizing(svc_env):
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    sid = _new_session(sstore)

    started = asyncio.Event()
    finalizing_entered = asyncio.Event()
    allow_finalize_end = asyncio.Event()

    async def handler(_text, _cfg):
        started.set()
        await asyncio.sleep(30)
        return {"messages": []}

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        j1 = _create_job(jstore, sid, title="跨线程取消")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        res_holder: list[bool] = []
        th = threading.Thread(target=lambda: res_holder.append(job_service.cancel_job(j1.id)))
        th.start()
        th.join(2.0)
        assert res_holder == [True]
        await _wait_until(lambda: jstore.get_job(j1.id).status == "cancelled")
    finally:
        await job_service.shutdown()

    # 收尾期间来的取消不打断收尾（含 shutdown）
    sid2 = _new_session(sstore, title="finalizing")
    orig_rotate = modal_sandbox.rotate_session_outputs

    def blocking_rotate(u, s, label):
        if label.startswith("job-"):
            finalizing_entered.set()
            while not allow_finalize_end.is_set():
                time.sleep(0.01)
        return orig_rotate(u, s, label)

    async def fast_handler(_text, _cfg):
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply="已完", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    modal_sandbox.rotate_session_outputs = blocking_rotate  # type: ignore[assignment]
    try:
        job_service.configure(_FuncAgent(fast_handler))
        job_service.start()
        j2 = _create_job(jstore, sid2, title="收尾中")
        await asyncio.wait_for(finalizing_entered.wait(), timeout=5.0)
        # 收尾中调用 cancel_job：只置标志，不打断，也不改变最终状态
        assert job_service.cancel_job(j2.id) is False or jstore.get_job(j2.id).status == "succeeded"
        allow_finalize_end.set()
        await _wait_until(lambda: jstore.get_job(j2.id).is_terminal)
        assert jstore.get_job(j2.id).status == "succeeded"
        await job_service.shutdown()
    finally:
        modal_sandbox.rotate_session_outputs = orig_rotate  # type: ignore[assignment]


async def test_16_same_name_image_delivers_only_latest_version(svc_env):
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    sid = _new_session(sstore)

    async def handler(_text, _cfg):
        from app.infra.sandbox_types import SandboxImage

        code_tools.publish_images([SandboxImage(name="plot.png", data=_png_bytes((255, 0, 0)))], deferred_delivery=True)
        code_tools.publish_images([SandboxImage(name="plot.png", data=_png_bytes((0, 0, 255)))], deferred_delivery=True)
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply="已出图", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        job = _create_job(jstore, sid, title="同名图")
        await _wait_until(lambda: jstore.get_job(job.id).is_terminal)
        imgs = [d for d in jstore.get_deliveries(job.id) if d.kind == "image"]
        assert len(imgs) == 1
    finally:
        await job_service.shutdown()


async def test_18_finalize_error_still_releases_pin_and_unblocks_next_job(svc_env):
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    sid = _new_session(sstore)

    pin_released: list[int] = []
    orig_pin = modal_sandbox.pin_session
    orig_rotate = modal_sandbox.rotate_session_outputs

    def spy_pin(u, s):
        real = orig_pin(u, s)

        def rel():
            pin_released.append(1)
            real()

        return rel

    def flaky_rotate(u, s, label):
        if label.startswith("job-"):
            raise RuntimeError("rotate boom")
        return False

    modal_sandbox.pin_session = spy_pin  # type: ignore[assignment]
    modal_sandbox.rotate_session_outputs = flaky_rotate  # type: ignore[assignment]
    try:

        async def handler(text, _cfg):
            run = job_context.current()
            assert run is not None
            run.try_set_report(job_context.JobReport(user_reply=f"ok-{run.number}", status="done"))
            return {"messages": [AIMessage(content="ok")]}

        job_service.configure(_FuncAgent(handler))
        job_service.start()
        j1 = _create_job(jstore, sid, title="第一个")
        j2 = _create_job(jstore, sid, title="第二个")
        await _wait_until(lambda: jstore.get_job(j1.id).is_terminal and jstore.get_job(j2.id).is_terminal)
        assert jstore.get_job(j1.id).status == "succeeded"
        assert jstore.get_job(j2.id).status == "succeeded"
        assert len(pin_released) == 2
        await job_service.shutdown()
    finally:
        modal_sandbox.pin_session = orig_pin  # type: ignore[assignment]
        modal_sandbox.rotate_session_outputs = orig_rotate  # type: ignore[assignment]


async def test_long_session_recent_conversation_uses_latest_events_and_skips_running_share(svc_env):
    """超过 500 条事件的长会话里，job 输入含最后一轮对话、不含很早的，且跳过 running 分享事件。"""
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    sid = _new_session(sstore)

    # 写 300 轮（600 条消息事件），超过旧的 limit=500
    for i in range(300):
        sstore.emit_event(sid, "user_message", {"text": f"问题第{i}轮"})
        sstore.emit_event(sid, "assistant_message", {"text": f"回答第{i}轮"})
    # 夹入一条 running 状态的 share_now job_result，不应挤占最近对话窗口
    sstore.emit_event(
        sid,
        session_store.EVENT_JOB_RESULT,
        {"job_id": "job_000000000001", "number": 1, "title": "旧任务", "status": "running", "text": "阶段性分享"},
    )
    # 触发本次派活的用户消息
    sstore.emit_event(sid, "user_message", {"text": "触发最新任务"})
    spawn_seq = sstore.last_seq(sid)

    # 同时写入 >200 条上传文件事件，验证也取最新那批（按代次过滤后能拿到最新上传）
    for i in range(210):
        sstore.emit_event(
            sid,
            session_store.EVENT_FILE_UPLOADED,
            {"name": f"f{i}.csv", "path": f"/work/uploads/f{i}.csv", "size": 10, "gen": "g-cur"},
        )
    # 保持 spawn_seq 涵盖上传事件
    spawn_seq = sstore.last_seq(sid)

    orig_gen = modal_sandbox.session_sandbox_generation
    modal_sandbox.session_sandbox_generation = lambda _u, _s: "g-cur"  # type: ignore[assignment]
    seen_input = ""

    async def handler(text, _cfg):
        nonlocal seen_input
        seen_input = text
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply="ok", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    try:
        job_service.configure(_FuncAgent(handler))
        job_service.start()
        job = _create_job(jstore, sid, title="长会话", request_text="触发最新任务", spawn_seq=spawn_seq)
        await _wait_until(lambda: jstore.get_job(job.id).is_terminal)
        await job_service.shutdown()
    finally:
        modal_sandbox.session_sandbox_generation = orig_gen  # type: ignore[assignment]

    assert "问题第299轮" in seen_input
    assert "回答第299轮" in seen_input
    assert "问题第0轮" not in seen_input
    assert "回答第0轮" not in seen_input
    assert "阶段性分享" not in seen_input
    assert "f209.csv" in seen_input
    assert "f0.csv" not in seen_input


async def test_cancel_before_first_step_cancels_cleanly_and_unblocks_next_job(svc_env):
    """_dispatch_ready_jobs() 之后不让出事件循环就调 cancel_job，任务以 cancelled 结束且同会话下一个能启动。"""
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    sid = _new_session(sstore)

    executed: list[str] = []

    async def handler(_text, cfg):
        executed.append(cfg["configurable"]["thread_id"])
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply="second ok", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    svc = job_service.get_job_service()
    job_service.configure(_FuncAgent(handler))
    svc._loop = asyncio.get_running_loop()
    svc._wake = asyncio.Event()
    svc._stopping = False

    j1 = _create_job(jstore, sid, title="未开跑就取消")
    j2 = _create_job(jstore, sid, title="排队等接续")

    # 直接派发但不让出事件循环，立刻取消 j1
    svc._dispatch_ready_jobs()
    assert jstore.get_job(j1.id).status == "running"
    assert job_service.cancel_job(j1.id) is True

    # 等待 j1 收尾并确认不会卡死
    await _wait_until(lambda: jstore.get_job(j1.id).is_terminal, timeout=5.0)
    assert jstore.get_job(j1.id).status == "cancelled"
    assert jstore.get_job(j1.id).error_code == "cancelled_by_user"
    assert j1.id not in executed

    # 同会话下一个任务应能被正常派发并完成
    svc._dispatch_ready_jobs()
    await _wait_until(lambda: jstore.get_job(j2.id).status == "succeeded", timeout=5.0)
    assert executed == [j2.id]


async def test_error_detail_is_redacted_before_truncation(svc_env):
    """异常文本先脱敏再截断，不把密钥写进 jobs.error_detail。"""
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    sid = _new_session(sstore)
    secret = "sk-1234567890abcdef1234567890"

    async def handler(_text, _cfg):
        raise RuntimeError(f"upstream failed with Bearer topsecret-tok and {secret} " + ("x" * 600))

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        job = _create_job(jstore, sid, title="脱敏测试")
        await _wait_until(lambda: jstore.get_job(job.id).is_terminal)
        done = jstore.get_job(job.id)
        assert done.status == "failed" and done.error_code == "exception"
        assert done.error_detail is not None
        assert secret not in done.error_detail
        assert "topsecret-tok" not in done.error_detail
        assert "Bearer ***" in done.error_detail
        assert "sk-***" in done.error_detail
        assert len(done.error_detail) <= job_store.ERROR_DETAIL_MAX_CHARS
    finally:
        await job_service.shutdown()


async def test_inner_timeout_error_recorded_as_exception_not_task_timeout(svc_env, monkeypatch):
    """模型客户端等内部抛出的 TimeoutError 不误判为任务总时限超时。"""
    jstore, sstore = svc_env["jstore"], svc_env["sstore"]
    monkeypatch.setattr(config, "JOB_TIMEOUT_SECONDS", 60)
    sid = _new_session(sstore)

    async def handler(_text, _cfg):
        raise TimeoutError("client read timeout")

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        job = _create_job(jstore, sid, title="内部超时")
        await _wait_until(lambda: jstore.get_job(job.id).is_terminal)
        done = jstore.get_job(job.id)
        assert done.status == "failed"
        assert done.error_code == "exception"
        assert "TimeoutError: client read timeout" in (done.error_detail or "")
    finally:
        await job_service.shutdown()
