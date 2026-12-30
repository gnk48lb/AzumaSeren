"""S1-5 命令、联动取消、启停接线、Web /api/stop 与进度 SSE 事件测试。"""

import asyncio
import importlib.util
import io
import json
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from PIL import Image

from app import config
from app.agents import job_agent
from app.infra import checkpointer, job_store, modal_sandbox, session_store, web_store
from app.infra.job_store import JobStore
from app.infra.session_store import SessionStore
from app.infra.web_store import WebStore
from app.runtime import job_context
from app.services import (
    chat_round,
    chat_service,
    chat_state,
    job_delivery,
    job_service,
    web_auth,
    web_hub,
)
from app.services.chat_types import _TurnHandle
from app.services.web_contract import StopResponse
from app.utils.identity import OWNER_USER_ID, Identity, owner_identity
from plugins import _web_app

ROOT = Path(__file__).resolve().parents[1]
OWNER = owner_identity()
OWNER_OID = "OWNEROPENIDS1500001"
U1 = Identity(user_id="USER0001S15A", is_owner=False, raw_id="OID0001S15A")
U2 = Identity(user_id="USER0002S15B", is_owner=False, raw_id="OID0002S15B")


def _png_bytes(color: tuple[int, int, int] = (20, 140, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=color).save(buf, format="PNG")
    return buf.getvalue()


class _FuncAgent:
    def __init__(self, handler):
        self._handler = handler

    async def ainvoke(self, inp, cfg):
        text = str(inp["messages"][-1].content)
        return await self._handler(text, cfg)


class _DummyMainAgent:
    def __init__(self, delay: float = 0.0, reply: str = "好的"):
        self.delay = delay
        self.reply = reply
        self.seen_inputs: list[str] = []
        self.threads: dict[str, list[Any]] = {}

    async def aget_state(self, cfg):
        tid = cfg["configurable"]["thread_id"]
        return types.SimpleNamespace(values={"messages": list(self.threads.get(tid, []))}, interrupts=(), tasks=())

    async def ainvoke(self, inp, cfg):
        tid = cfg["configurable"]["thread_id"]
        self.seen_inputs.append(str(inp["messages"][-1].content))
        if self.delay:
            await asyncio.sleep(self.delay)
        thread = self.threads.setdefault(tid, [])
        thread.extend(inp["messages"])
        thread.append(AIMessage(content=self.reply, id=f"ai-{len(self.seen_inputs)}"))
        return {"messages": list(thread)}


class _FakeRoutedSandbox:
    def collect_new_outputs(self):
        return types.SimpleNamespace(images=[], notes=[], files=[])


@pytest.fixture
def env(tmp_path, monkeypatch):
    jstore = JobStore(str(tmp_path / "jobs.db"), files_dir=str(tmp_path / "job_files"))
    sstore = SessionStore(str(tmp_path / "sessions.db"))
    wstore = WebStore(str(tmp_path / "web.db"), artifacts_dir=str(tmp_path / "web_artifacts"))
    job_store.set_job_store(jstore)
    session_store.set_store(sstore)
    web_store.set_web_store(wstore)
    web_hub.reset_hub()
    job_delivery.reset_for_tests()
    job_service.reset_for_tests()

    main_agent = _DummyMainAgent()
    saved_init = (chat_state._initialized, dict(chat_state._agents), chat_state._checkpointer)
    chat_state._reset_runtime_state()
    chat_state._agents = {"owner": main_agent, "member": main_agent}
    chat_state._checkpointer = None
    chat_state._initialized = True
    chat_state._member_code_enabled = True

    modal_calls: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(modal_sandbox, "pin_session", lambda u, s: lambda: None)
    monkeypatch.setattr(
        modal_sandbox, "interrupt_session_nowait", lambda u, s: modal_calls.append(("interrupt", (u, s)))
    )
    monkeypatch.setattr(
        modal_sandbox,
        "reset_session",
        lambda u, s: modal_calls.append(("reset_session", (u, s))),
    )
    monkeypatch.setattr(modal_sandbox, "reset_user", lambda u: (modal_calls.append(("reset_user", (u,))), 1)[1])
    monkeypatch.setattr(modal_sandbox, "rotate_session_outputs", lambda u, s, label: True)
    monkeypatch.setattr(modal_sandbox, "get_routed_sandbox", lambda: _FakeRoutedSandbox())
    monkeypatch.setattr(modal_sandbox, "shutdown_pool", lambda *a, **k: modal_calls.append(("shutdown_pool", ())))
    monkeypatch.setattr(modal_sandbox, "member_code_status", lambda: (True, ""))
    monkeypatch.setattr(config, "WEB_ENABLED", True)
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(config, "OWNER_USER_IDS", frozenset({OWNER_OID}))
    monkeypatch.setattr(config, "DEPLOY_MODE", "cloud")
    monkeypatch.setattr(config, "STEERING_ENABLED", True)
    monkeypatch.setattr(chat_round.injector, "build_initial_messages", lambda q, user_id: [HumanMessage(content=q)])
    monkeypatch.setattr(chat_round, "_run_memory_extract", lambda *a, **k: asyncio.sleep(0))

    yield {
        "jstore": jstore,
        "sstore": sstore,
        "wstore": wstore,
        "main_agent": main_agent,
        "modal_calls": modal_calls,
        "tmp_path": tmp_path,
    }

    chat_state._reset_runtime_state()
    chat_state._initialized, chat_state._agents, chat_state._checkpointer = saved_init
    job_delivery.reset_for_tests()
    job_service.reset_for_tests()
    web_hub.reset_hub()
    job_store.set_job_store(None)
    session_store.set_store(None)
    web_store.set_web_store(None)
    jstore.close()
    sstore.close()
    wstore.close()


async def _wait_until(pred, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")


def _mk_job(
    jstore: JobStore,
    sid: str,
    *,
    user_id: str = U1.user_id,
    channel: str = "chat",
    title: str = "任务",
    target_id: str = "OID0001S15A",
):
    return jstore.create_job(
        user_id=user_id,
        session_id=sid,
        channel=channel,
        title=title,
        request_text="do work",
        target_id=target_id,
    )


async def test_jobs_list_isolation_and_resend_chat_and_web(env):
    """/jobs 列表与隔离；/jobs resend 对 QQ 重排队、对 Web 幂等取回 held 文件并提示已在对话里。"""
    jstore, sstore = env["jstore"], env["sstore"]
    s1 = sstore.create_session("u1", user_id=U1.user_id).id
    s2 = sstore.create_session("u2", user_id=U2.user_id).id
    sstore.touch_user(U1.user_id)
    sstore.touch_user(U2.user_id)

    # 空列表
    assert (await chat_service.process_message("/jobs", None, identity=U1)).text == "你现在没有后台任务。"

    # 造 1 个 running、1 个 queued、6 个已结束（列表只显示最近 5 个）
    j_run = _mk_job(jstore, s1, title="运行中任务")
    jstore.transition_status(j_run.id, "running")
    jstore.update_progress(j_run.id, last_step="execute_python_code", tool_calls=3)
    j_q = _mk_job(jstore, s1, title="排队任务")
    finished = []
    for i in range(6):
        jf = _mk_job(jstore, s1, title=f"历史{i}")
        jstore.transition_status(jf.id, "running")
        jstore.finish_job(
            jf.id,
            "failed" if i == 5 else "succeeded",
            error_code="timeout" if i == 5 else None,
        )
        finished.append(jf)
    for idx in range(10):
        jt = _mk_job(jstore, s2, user_id=U2.user_id, title=f"u2占位{idx}", target_id="OID0002S15B")
        jstore.transition_status(jt.id, "running")
        jstore.finish_job(jt.id, "succeeded")
    j_other = _mk_job(jstore, s2, user_id=U2.user_id, title="别人的任务", target_id="OID0002S15B")

    listing = (await chat_service.process_message("/jobs", None, identity=U1)).text
    assert f"#{j_run.number} [运行中]" in listing and "execute_python_code" in listing
    assert f"#{j_q.number} [排队中]" in listing
    assert "历史5" in listing and "超时" in listing
    assert "历史1" in listing
    assert "历史0" not in listing  # 只列最近 5 个
    assert "别人的任务" not in listing

    # 非法用法与跨用户隔离
    assert "用法" in (await chat_service.process_message("/jobs bogus", None, identity=U1)).text
    assert "用法" in (await chat_service.process_message("/jobs resend abc", None, identity=U1)).text
    assert (
        f"没有找到任务 #{j_other.number}"
        in (await chat_service.process_message(f"/jobs resend {j_other.number}", None, identity=U1)).text
    )
    assert "还在处理中" in (await chat_service.process_message(f"/jobs resend {j_run.number}", None, identity=U1)).text

    # QQ 渠道重发（failed / held / sent 重置为 pending）
    j_chat = finished[4]
    jstore.enqueue_delivery(job_id=j_chat.id, dedupe_key="report", kind="text", text="结果", status="failed")
    jstore.enqueue_delivery(
        job_id=j_chat.id, dedupe_key="file:a.csv:1", kind="file", data=b"a,b\n", filename="a.csv", status="sent"
    )
    jstore.enqueue_delivery(
        job_id=j_chat.id, dedupe_key="notice:inbox_received:1", kind="text", text="已收到", status="failed"
    )
    r_resend = await chat_service.process_message(f"/jobs resend #{j_chat.number}", None, identity=U1)
    assert "正在重新发送" in r_resend.text and "共 2 条" in r_resend.text
    deliveries = {d.dedupe_key: d for d in jstore.get_deliveries(j_chat.id)}
    assert deliveries["report"].status == "pending"
    assert deliveries["file:a.csv:1"].status == "pending"
    assert deliveries["notice:inbox_received:1"].status == "failed"
    r_again = await chat_service.process_message(f"/jobs resend {j_chat.number}", None, identity=U1)
    assert "已经在发送队列中" in r_again.text

    # 仅有过程回执 pending/failed 时，/jobs resend 不重发也不报“已经在发送队列中”
    j_notice_only = _mk_job(jstore, s1, title="仅回执")
    jstore.transition_status(j_notice_only.id, "running")
    jstore.finish_job(j_notice_only.id, "succeeded")
    jstore.enqueue_delivery(
        job_id=j_notice_only.id, dedupe_key="notice:inbox_received:1", kind="text", text="已收到", status="pending"
    )
    r_no = await chat_service.process_message(f"/jobs resend {j_notice_only.number}", None, identity=U1)
    assert "没有可重发的内容" in r_no.text

    # Web 渠道：无 held 文件 -> 提示在对话记录里
    j_web_plain = _mk_job(jstore, s1, channel="web", title="网页完成", target_id="")
    jstore.transition_status(j_web_plain.id, "running")
    jstore.finish_job(j_web_plain.id, "succeeded")
    assert (
        "已经在对话记录里"
        in (await chat_service.process_message(f"/jobs resend {j_web_plain.number}", None, identity=U1)).text
    )

    # Web 渠道：有 held 文件，第一次发布，第二次幂等不新增事件且提示已在对话里
    j_web_held = _mk_job(jstore, s1, channel="web", title="网页已停", target_id="")
    jstore.transition_status(j_web_held.id, "running")
    jstore.finish_job(j_web_held.id, "cancelled", error_code="cancelled_by_user")
    jstore.enqueue_delivery(
        job_id=j_web_held.id,
        dedupe_key="file:held.txt:abc",
        kind="file",
        data=b"hello",
        filename="held.txt",
        mime="text/plain",
        status="held",
    )
    r_h1 = await chat_service.process_message(f"/jobs resend {j_web_held.number}", None, identity=U1)
    assert "发回原对话" in r_h1.text
    r_h2 = await chat_service.process_message(f"/jobs resend {j_web_held.number}", None, identity=U1)
    assert "已经在对话里" in r_h2.text
    held_evs = [
        e
        for e in sstore.get_events(s1, types=(session_store.EVENT_JOB_RESULT,))
        if e.event_key == f"job:{j_web_held.id}:held"
    ]
    assert len(held_evs) == 1
    assert len(held_evs[0].payload["artifacts"]) == 1


async def test_stop_job_number_finalizing_idle_jobs_and_discarded_followups(env):
    """/stop n 兼容 #n、隔离、收尾中文案；无回合有 job 不回“没有运行”；/stop 说明丢弃插话数量。"""
    jstore, sstore = env["jstore"], env["sstore"]
    s1 = sstore.create_session("u1", user_id=U1.user_id).id
    s2 = sstore.create_session("u2", user_id=U2.user_id).id
    sstore.touch_user(U1.user_id)
    sstore.touch_user(U2.user_id)

    started = asyncio.Event()
    finalizing_entered = asyncio.Event()
    allow_finalize_end = asyncio.Event()
    mode = {"val": "slow"}

    async def handler(_text, _cfg):
        if mode["val"] == "slow":
            started.set()
            await asyncio.sleep(30)
            return {"messages": []}
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply="做完了", status="done"))
        run.enter_finalizing()
        finalizing_entered.set()
        await allow_finalize_end.wait()
        return {"messages": [AIMessage(content="ok")]}

    try:
        job_service.configure(_FuncAgent(handler))
        job_service.start()

        # 1. /stop #n 只能停自己的，且不影响正在进行的主管回合
        # 给 U2 多造几个任务，保证 j_other.number > U1 的任何编号，验证跨用户隔离
        for idx in range(5):
            jt = _mk_job(jstore, s2, user_id=U2.user_id, title=f"别人占位{idx}", target_id="OID0002S15B")
            jstore.transition_status(jt.id, "running")
            jstore.finish_job(jt.id, "succeeded")
        j_other = _mk_job(jstore, s2, user_id=U2.user_id, title="别人的", target_id="OID0002S15B")
        j_run = _mk_job(jstore, s1, title="运行任务")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        j_queued = _mk_job(jstore, s1, title="排队任务")

        turn_task = asyncio.create_task(asyncio.sleep(30))
        chat_state._current_turns[U1.user_id] = _TurnHandle(
            task=turn_task, session_id=s1, user_id=U1.user_id, started_at=time.monotonic(), source="chat"
        )
        try:
            assert (
                f"没有找到任务 #{j_other.number}"
                in (await chat_service.process_message(f"/stop #{j_other.number}", None, identity=U1)).text
            )
            assert jstore.get_job(j_other.id).status in ("queued", "running")

            # 停排队任务：不碰主管回合
            r_q = await chat_service.process_message(f"/stop #{j_queued.number}", None, identity=U1)
            assert f"已停止任务 #{j_queued.number}" in r_q.text
            assert jstore.get_job(j_queued.id).status == "cancelled"
            assert not turn_task.done()

            # 停已完成任务
            assert (
                "已经结束" in (await chat_service.process_message(f"/stop {j_queued.number}", None, identity=U1)).text
            )

            # 停运行中任务：不碰主管回合
            r_r = await chat_service.process_message(f"/stop {j_run.number}", None, identity=U1)
            assert f"已停止任务 #{j_run.number}" in r_r.text
            await _wait_until(lambda: jstore.get_job(j_run.id).status == "cancelled")
            assert not turn_task.done()
        finally:
            chat_state._current_turns.pop(U1.user_id, None)
            turn_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn_task

        # 2. 没有主管回合、但有 job 时：/stop 不回“当前没有正在运行的任务”
        started.clear()
        j_idle_job = _mk_job(jstore, s1, title="孤立后台任务")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        r_stop_all = await chat_service.process_message("/stop", None, identity=U1)
        assert "当前没有正在运行的任务" not in r_stop_all.text
        assert f"已停止任务 #{j_idle_job.number}" in r_stop_all.text
        await _wait_until(lambda: jstore.get_job(j_idle_job.id).status == "cancelled")

        # 3. 收尾中的任务（status 仍为 running 但已进入 finalizing）：
        # 回“已经在收尾，结果马上发出”，不回“已停止”，结果照常交付
        mode["val"] = "finalizing"
        j_fin = _mk_job(jstore, s1, title="收尾中任务")
        await asyncio.wait_for(finalizing_entered.wait(), timeout=5.0)
        assert jstore.get_job(j_fin.id).status == "running"
        r_fin = await chat_service.process_message(f"/stop #{j_fin.number}", None, identity=U1)
        assert f"任务 #{j_fin.number}「收尾中任务」已经在收尾，结果马上发出" in r_fin.text
        assert "已停止" not in r_fin.text
        r_fin_all = await chat_service.process_message("/stop", None, identity=U1)
        assert "已经在收尾，结果马上发出" in r_fin_all.text
        assert "已停止" not in r_fin_all.text and "当前没有正在运行的任务" not in r_fin_all.text
        allow_finalize_end.set()
        await _wait_until(lambda: jstore.get_job(j_fin.id).is_terminal)
        assert jstore.get_job(j_fin.id).status == "succeeded"

        # 4. /stop 丢弃排队插话时说明几条没生效
        sstore.emit_event(s1, "user_message", {"text": "主消息"})
        sstore.emit_event(s1, "user_message", {"text": "插话1"})
        sstore.emit_event(s1, "user_message", {"text": "插话2"})
        ev_main = sstore.get_pending_events(s1)[0]
        slow_turn = asyncio.create_task(asyncio.sleep(30))
        chat_state._current_turns[U1.user_id] = _TurnHandle(
            task=slow_turn,
            session_id=s1,
            user_id=U1.user_id,
            started_at=time.monotonic(),
            source="chat",
            steer=types.SimpleNamespace(consumed_seq=ev_main.seq),
        )
        r_disc = await chat_service.process_message("/stop", None, identity=U1)
        assert "已中止当前任务。" in r_disc.text
        assert "另有 2 条排队的补充消息没有生效。" in r_disc.text
        with pytest.raises(asyncio.CancelledError):
            await slow_turn
    finally:
        allow_finalize_end.set()
        await job_service.shutdown()


async def test_web_stop_matches_stop_semantics(env):
    """Web /api/stop（停止按钮）：仅停匹配会话的当前回合，不影响后台任务；job 继续运行并完成交付。"""
    jstore, sstore = env["jstore"], env["sstore"]
    s1 = sstore.create_session("w1", user_id=OWNER_USER_ID).id
    s2 = sstore.create_session("w2", user_id=OWNER_USER_ID, activate=False).id
    code = web_auth.issue_login_code(OWNER_OID)
    token = web_auth.redeem_login_code(code).token
    app = _web_app.build_app()
    headers = {"Origin": "http://testserver", "Content-Type": "application/json"}

    started = asyncio.Event()
    release_job = asyncio.Event()

    async def handler(_text, _cfg):
        started.set()
        await release_job.wait()
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply="后台任务顺利完成", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    cancelled = asyncio.Event()

    async def _slow_turn():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    turn_task = asyncio.create_task(_slow_turn())
    chat_state._current_turns[OWNER_USER_ID] = chat_service._TurnHandle(
        task=turn_task,
        session_id=s1,
        user_id=OWNER_USER_ID,
        started_at=time.monotonic(),
        source="web",
    )
    try:
        j_web = _mk_job(jstore, s1, user_id=OWNER_USER_ID, channel="web", title="后台图", target_id="")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            cookies={_web_app.cookie_name(): token},
        ) as client:
            # 另一会话按停止按钮：既不停 s1 回合也不停后台任务
            r_miss = await client.post("/api/stop", json={"session_id": s2}, headers=headers)
            assert r_miss.status_code == 200
            assert StopResponse.model_validate(r_miss.json()).status == "idle"
            assert not turn_task.done() and jstore.get_job(j_web.id).status == "running"

            # s1 按停止按钮：只停 s1 当前回合，后台任务继续运行
            r_hit = await client.post("/api/stop", json={"session_id": s1}, headers=headers)
            assert r_hit.status_code == 200
            assert StopResponse.model_validate(r_hit.json()).status == "stopped"
        assert cancelled.is_set()
        assert jstore.get_job(j_web.id).status == "running"

        release_job.set()
        await _wait_until(lambda: jstore.get_job(j_web.id).status == "succeeded")
        res_evs = [
            e
            for e in sstore.get_events(s1, types=(session_store.EVENT_JOB_RESULT,))
            if e.event_key == f"job:{j_web.id}:result"
        ]
        assert len(res_evs) == 1 and "后台任务顺利完成" in res_evs[0].payload["text"]
    finally:
        chat_state._current_turns.pop(OWNER_USER_ID, None)
        release_job.set()
        if not turn_task.done():
            turn_task.cancel()
        await job_service.shutdown()


async def test_reset_archive_block_new_switch_lifecycle(env):
    """/reset 先取消并等终态再重置沙箱且清未消费结果；/archive 先取消再重置；/block 取消全部；/new /switch 不影响。"""
    jstore, sstore, main_agent = env["jstore"], env["sstore"], env["main_agent"]
    modal_calls = env["modal_calls"]
    s1 = sstore.create_session("s1", user_id=U1.user_id).id
    sstore.touch_user(OWNER_USER_ID)
    sstore.touch_user(U1.user_id)

    order: list[str] = []
    started = asyncio.Event()

    async def handler(_text, _cfg):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            order.append("job_cancelled")
            raise
        return {"messages": []}

    orig_reset = modal_sandbox.reset_session

    def spy_reset(u, s):
        j_now = jstore.get_job(j_reset.id) if "j_reset" in locals() else None
        order.append(f"reset_session:{j_now.status if j_now else 'none'}")
        return orig_reset(u, s)

    job_service.configure(_FuncAgent(handler))
    job_service.start()
    try:
        # 1. 先放一条之前完成但未消费的 job
        j_old = _mk_job(jstore, s1, title="旧结果")
        jstore.transition_status(j_old.id, "running")
        jstore.finish_job(
            j_old.id,
            "succeeded",
            report_json=json.dumps({"status": "done", "user_reply": "旧值"}, ensure_ascii=False),
        )

        # 2. 起一个运行中任务和一个排队任务
        j_reset = _mk_job(jstore, s1, title="待重置任务")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        j_q = _mk_job(jstore, s1, title="待重置排队")

        # 3. /new 和 /switch 不影响后台任务
        r_new = await chat_service.process_message("/new 临时", None, identity=U1)
        assert "已新建会话" in r_new.text
        assert jstore.get_job(j_reset.id).status == "running"
        assert jstore.get_job(j_q.id).status == "queued"
        r_sw = await chat_service.process_message(f"/switch {s1[:8]}", None, identity=U1)
        assert "已切换到会话" in r_sw.text
        assert jstore.get_job(j_reset.id).status == "running"
        assert jstore.get_job(j_q.id).status == "queued"

        # 4. /reset：先取消并等终态，再 reset_session，并把本会话全部结果标为已消费
        modal_sandbox.reset_session = spy_reset  # type: ignore[assignment]
        r_reset = await chat_service.process_message("/reset", None, identity=U1)
        assert "对话上下文已清空" in r_reset.text
        assert f"已停止任务 #{j_reset.number}" in r_reset.text
        assert f"已停止任务 #{j_q.number}" in r_reset.text
        assert jstore.get_job(j_reset.id).status == "cancelled"
        assert jstore.get_job(j_q.id).status == "cancelled"
        assert jstore.get_job(j_old.id).context_consumed_at is not None
        assert jstore.get_job(j_reset.id).context_consumed_at is not None
        assert order[0] == "job_cancelled" and any(x == "reset_session:cancelled" for x in order), order

        # 5. /reset 后下一条消息上下文里没有 <job_results>
        await chat_service.process_message("你好", None, identity=U1)
        assert "<job_results>" not in main_agent.seen_inputs[-1]

        # 6. /archive：先取消任务并等终态再 reset_session
        started.clear()
        modal_calls.clear()
        j_arch = _mk_job(jstore, s1, title="归档任务")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        r_arch = await chat_service.process_message("/archive", None, identity=U1)
        assert "已归档会话" in r_arch.text and f"已停止任务 #{j_arch.number}" in r_arch.text
        assert jstore.get_job(j_arch.id).status == "cancelled"
        assert any(name == "reset_session" and args == (U1.user_id, s1) for name, args in modal_calls)

        # 7. /block：取消被封禁用户的全部进行中任务
        s_b = sstore.get_active_session_id(user_id=U1.user_id)
        started.clear()
        j_blk = _mk_job(jstore, s_b, title="封禁任务")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        r_blk = await chat_service.process_message(f"/block {U1.user_id[:8]}", None, identity=OWNER)
        assert "已封禁" in r_blk.text and f"已停止任务 #{j_blk.number}" in r_blk.text
        await _wait_until(lambda: jstore.get_job(j_blk.id).status == "cancelled")
    finally:
        modal_sandbox.reset_session = orig_reset  # type: ignore[assignment]
        await job_service.shutdown()


async def test_init_shutdown_restart_wiring_and_progress_sse(env, monkeypatch):
    """init_service 装配 job agent；shutdown 先停 job/投递再关沙箱池且写停机通知；重启恢复标记残留；进度发 SSE。"""
    jstore, sstore, tmp_path = env["jstore"], env["sstore"], env["tmp_path"]
    s1 = sstore.create_session("life", user_id=OWNER_USER_ID).id
    modal_calls = env["modal_calls"]

    # 1. init_service 直接消费 build_main_agents 返回的 job_build（共用 checkpointer）与装配失败降级
    seen_build: list[dict[str, Any]] = []
    fake_runnable = object()

    real_open = checkpointer.open_checkpointer

    async def open_tmp(*_a, **_k):
        return await real_open(str(tmp_path / "cp.db"))

    async def fake_main_build(*, checkpointer):
        seen_build.append({"checkpointer": checkpointer})
        a = _DummyMainAgent()
        return types.SimpleNamespace(
            owner=a,
            member=a,
            owner_experts=("KnowledgeAgent", "MediaAgent", "MapAgent"),
            member_experts=("KnowledgeAgent", "MediaAgent", "MapAgent"),
            job_build=types.SimpleNamespace(runnable=fake_runnable),
        )

    async def fake_main_build_degraded(*, checkpointer):
        a = _DummyMainAgent()
        return types.SimpleNamespace(
            owner=a,
            member=a,
            owner_experts=("KnowledgeAgent", "MediaAgent", "MapAgent"),
            member_experts=("KnowledgeAgent", "MediaAgent", "MapAgent"),
            job_build=None,
        )

    monkeypatch.setattr(chat_service.startup, "run_global_database_init", lambda: None)
    monkeypatch.setattr(chat_service.models, "validate_required_keys", lambda: None)
    monkeypatch.setattr(checkpointer, "open_checkpointer", open_tmp)
    monkeypatch.setattr(chat_service.orchestrator, "build_main_agents", fake_main_build)

    await chat_service.init_service()
    assert len(seen_build) == 1 and seen_build[0]["checkpointer"] is chat_state._checkpointer
    assert chat_state._member_code_enabled is True
    assert job_service.get_job_service()._agent is fake_runnable
    assert job_service.get_job_service()._checkpointer is chat_state._checkpointer

    # job_build 为 None（如装配失败）时按无代码能力降级，不拖垮 init_service
    await chat_service.shutdown_service()
    monkeypatch.setattr(chat_service.orchestrator, "build_main_agents", fake_main_build_degraded)
    await chat_service.init_service()
    assert chat_service.is_initialized() is True
    assert chat_state._member_code_enabled is False
    assert job_service.get_job_service()._agent is None
    await chat_service.shutdown_service()

    # shutdown_service 会关闭 session_store 单例连接，重新打开同一个 db 文件继续测阶段 2–5
    sstore = SessionStore(str(tmp_path / "sessions.db"))
    session_store.set_store(sstore)
    try:
        # 2. 停机顺序：job_service -> job_delivery -> shutdown_pool；运行中任务标 failed(shutdown) 并产生通知
        shutdown_order: list[str] = []
        real_job_shutdown = job_service.shutdown
        real_deliv_shutdown = job_delivery.shutdown

        async def spy_job_shutdown():
            shutdown_order.append("job_service")
            return await real_job_shutdown()

        async def spy_deliv_shutdown():
            shutdown_order.append("job_delivery")
            return await real_deliv_shutdown()

        monkeypatch.setattr(job_service, "shutdown", spy_job_shutdown)
        monkeypatch.setattr(job_delivery, "shutdown", spy_deliv_shutdown)
        monkeypatch.setattr(modal_sandbox, "shutdown_pool", lambda *a, **k: shutdown_order.append("shutdown_pool"))

        started = asyncio.Event()

        async def slow_handler(_text, _cfg):
            started.set()
            await asyncio.sleep(30)
            return {"messages": []}

        job_service.configure(_FuncAgent(slow_handler))
        job_service.start()
        j_shut = _mk_job(jstore, s1, user_id=OWNER_USER_ID, channel="chat", title="停机任务", target_id="OID0001")
        await asyncio.wait_for(started.wait(), timeout=5.0)

        await chat_service.shutdown_service()
        assert shutdown_order == ["job_service", "job_delivery", "shutdown_pool"]
        got_shut = jstore.get_job(j_shut.id)
        assert got_shut.status == "failed" and got_shut.error_code == "shutdown"
        delivs = jstore.get_deliveries(j_shut.id)
        assert any(d.dedupe_key == "notice:shutdown" and d.status == "pending" for d in delivs)

        # 3. 重启恢复：残留 queued / running 任务标 failed(process_restart) 并产生通知
        sstore = SessionStore(str(tmp_path / "sessions.db"))
        session_store.set_store(sstore)
        j_left_q = _mk_job(jstore, s1, user_id=OWNER_USER_ID, channel="chat", title="残留排队", target_id="OID0001")
        j_left_r = _mk_job(jstore, s1, user_id=OWNER_USER_ID, channel="chat", title="残留运行", target_id="OID0001")
        jstore.transition_status(j_left_r.id, "running")

        import nonebot

        class _Driver:
            def on_startup(self, f):
                return f

            def on_shutdown(self, f):
                return f

        class _Matcher:
            def handle(self):
                return lambda f: f

        orig_nb = (nonebot.on_message, nonebot.get_driver)
        nonebot.on_message = lambda *a, **k: _Matcher()
        nonebot.get_driver = lambda: _Driver()
        try:
            spec = importlib.util.spec_from_file_location("chat_plugin_s15_test", ROOT / "plugins" / "chat.py")
            assert spec is not None and spec.loader is not None
            plugin = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(plugin)
        finally:
            nonebot.on_message, nonebot.get_driver = orig_nb

        plugin_order: list[str] = []

        async def fake_chat_init():
            plugin_order.append("init_service")
            chat_state._initialized = True

        monkeypatch.setattr(plugin.chat_service, "init_service", fake_chat_init)
        monkeypatch.setattr(plugin.chat_service, "is_initialized", lambda: True)
        monkeypatch.setattr(config, "SCHEDULER_ENABLED", False)

        real_recover = job_service.recover_and_purge
        real_start = job_service.start
        real_dstart = job_delivery.start

        def spy_recover():
            plugin_order.append("recover")
            return real_recover()

        def spy_start(**kw):
            plugin_order.append("job_start")
            return real_start(**kw)

        def spy_dstart(adapter):
            plugin_order.append("delivery_start")
            return real_dstart(adapter)

        monkeypatch.setattr(plugin.job_service, "recover_and_purge", spy_recover)
        monkeypatch.setattr(plugin.job_service, "start", spy_start)
        monkeypatch.setattr(plugin.job_delivery, "start", spy_dstart)

        await plugin.init_system()
        try:
            assert plugin_order == ["init_service", "recover", "job_start", "delivery_start"]
            for jid in (j_left_q.id, j_left_r.id):
                got = jstore.get_job(jid)
                assert got.status == "failed" and got.error_code == "process_restart"
                assert any(d.dedupe_key == "notice:process_restart" for d in jstore.get_deliveries(jid))
        finally:
            await real_job_shutdown()
            await real_deliv_shutdown()

        # 4. 启动失败只记日志并降级，不拖垮 init_system
        with monkeypatch.context() as m:
            m.setattr(plugin.job_service, "recover_and_purge", lambda: (_ for _ in ()).throw(RuntimeError("r")))
            m.setattr(plugin.job_service, "start", lambda **kw: (_ for _ in ()).throw(RuntimeError("s")))
            m.setattr(plugin.job_delivery, "start", lambda a: (_ for _ in ()).throw(RuntimeError("d")))
            await plugin.init_system()

        # 5. job agent 更新进度时顺带发网页 job SSE 事件
        sub = web_hub.get_hub().subscribe(OWNER_USER_ID, s1)
        try:
            step_done = asyncio.Event()

            async def tool_handler(_text, _cfg):
                mw = job_agent.JobInboxMiddleware()
                req = types.SimpleNamespace(tool_call={"name": "execute_python_code"})

                async def _noop_handler(_r):
                    return "ok"

                await mw.awrap_tool_call(req, _noop_handler)
                step_done.set()
                run = job_context.current()
                assert run is not None
                run.try_set_report(job_context.JobReport(user_reply="ok", status="done"))
                return {"messages": [AIMessage(content="ok")]}

            job_service.configure(_FuncAgent(tool_handler))
            job_service.start()
            j_prog = _mk_job(jstore, s1, user_id=OWNER_USER_ID, channel="web", title="进度任务", target_id="")
            await asyncio.wait_for(step_done.wait(), timeout=5.0)
            await _wait_until(lambda: jstore.get_job(j_prog.id).is_terminal)
            events = []
            while not sub.queue.empty():
                ev = sub.queue.get_nowait()
                if ev is not None and ev.event == "job" and ev.data["job_id"] == j_prog.id:
                    events.append(ev.data)
            assert any(e["status"] == "running" and e["last_step"] == "execute_python_code" for e in events), events
        finally:
            web_hub.get_hub().unsubscribe(sub)
            await real_job_shutdown()
    finally:
        session_store.set_store(None)
        sstore.close()
    assert modal_calls is not None
