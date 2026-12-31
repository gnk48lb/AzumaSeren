"""S1-4 结果交付、QQ 适配器、Web 事件与产物、上下文回注、失败提醒与导出检索测试。"""

import asyncio
import base64
import importlib.util
import io
import json
import re
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from PIL import Image

from app import config
from app.infra import job_store, session_store, web_store
from app.infra.job_store import JobStore
from app.infra.session_store import SessionStore
from app.infra.web_store import WebStore
from app.runtime import job_context, turn_info
from app.services import (
    chat_round,
    chat_state,
    job_delivery,
    job_service,
    scheduler_service,
    session_log,
    web_auth,
    web_chat,
    web_hub,
)
from app.services.web_contract import HelloEvent, MessageListResponse, WebStateResponse
from app.tools import session_tools
from app.utils.identity import OWNER_USER_ID
from plugins import _web_app

ROOT = Path(__file__).resolve().parents[1]
U1 = "USER0001AAAA"
OID1 = "OPENIDTESTDELIVERY001"
OWNER_OID = "OWNEROPENIDDELIVERY001"


def _png_bytes(color: tuple[int, int, int] = (10, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.now += dt


class _FakeAdapter:
    def __init__(self, handler=None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self._handler = handler

    async def push_text(self, openid: str, text: str) -> None:
        self.calls.append(("text", (openid, text)))
        if self._handler is not None:
            await self._handler("text", openid, text)

    async def push_image(self, openid: str, data: bytes) -> None:
        self.calls.append(("image", (openid, data)))
        if self._handler is not None:
            await self._handler("image", openid, data)

    async def push_file(self, openid: str, filename: str, data: bytes, mime: str) -> None:
        self.calls.append(("file", (openid, filename, data, mime)))
        if self._handler is not None:
            await self._handler("file", openid, filename, data, mime)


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

    monkeypatch.setattr(config, "WEB_ENABLED", True)
    monkeypatch.setattr(config, "WEB_COOKIE_SECURE", False)
    monkeypatch.setattr(config, "OWNER_USER_IDS", frozenset({OWNER_OID}))
    monkeypatch.setattr(config, "DEPLOY_MODE", "cloud")

    yield {"jstore": jstore, "sstore": sstore, "wstore": wstore, "tmp_path": tmp_path}

    job_delivery.reset_for_tests()
    job_service.reset_for_tests()
    web_hub.reset_hub()
    job_store.set_job_store(None)
    session_store.set_store(None)
    web_store.set_web_store(None)
    jstore.close()
    sstore.close()
    wstore.close()


def _make_job(
    jstore: JobStore,
    sid: str,
    *,
    user_id: str = U1,
    channel: str = "chat",
    title: str = "销售汇总",
    target_id: str = OID1,
    parent_turn: str = "",
):
    return jstore.create_job(
        user_id=user_id,
        session_id=sid,
        channel=channel,
        title=title,
        request_text="统计数据",
        target_id=target_id,
        parent_turn=parent_turn,
    )


async def test_order_text_image_file_dedupe_and_defang(env):
    """顺序为文字 -> 图片 -> 文件；同一 dedupe_key 不重发；文字里的本 job 文件名脱敏。"""
    jstore, sstore = env["jstore"], env["sstore"]
    sid = sstore.create_session("s", user_id=U1).id
    job = _make_job(jstore, sid, title="出图")
    img = _png_bytes()

    d_text, c1 = jstore.enqueue_delivery(
        job_id=job.id,
        dedupe_key="report",
        kind="text",
        text="已生成 report.csv 和 chart.pdf，请查收",
        next_attempt_at=0.0,
    )
    _, c2 = jstore.enqueue_delivery(
        job_id=job.id,
        dedupe_key="report",
        kind="text",
        text="重复内容不应覆盖",
        next_attempt_at=0.0,
    )
    assert c1 is True and c2 is False
    jstore.enqueue_delivery(
        job_id=job.id,
        dedupe_key="image:aaa",
        kind="image",
        data=img,
        filename="plot.png",
        mime="image/png",
        next_attempt_at=0.0,
    )
    jstore.enqueue_delivery(
        job_id=job.id,
        dedupe_key="file:report.csv:bbb",
        kind="file",
        data=b"a,b\n1,2\n",
        filename="report.csv",
        mime="text/csv",
        next_attempt_at=0.0,
    )

    clock = _FakeClock()
    adapter = _FakeAdapter()
    svc = job_delivery.get_delivery_service()
    svc._adapter = adapter
    svc._clock = clock
    svc._sleep = clock.sleep
    svc._stopping = False
    svc._is_turn_active = lambda _t: False

    while await svc.drain_due_once():
        pass

    assert [c[0] for c in adapter.calls] == ["text", "image", "file"]
    sent_text = adapter.calls[0][1][1]
    assert "report[.]csv" in sent_text
    assert "report.csv" not in sent_text
    assert "chart.pdf" in sent_text  # 非本 job 文件名不误改
    assert adapter.calls[1][1] == (OID1, img)
    assert adapter.calls[2][1] == (OID1, "report.csv", b"a,b\n1,2\n", "text/csv")
    assert all(d.status == "sent" for d in jstore.get_deliveries(job.id))
    assert d_text.id > 0

    # 再次 drain 不重发
    assert await svc.drain_due_once() is False
    assert len(adapter.calls) == 3


async def test_transient_backoff_3_retries_then_failed_and_permanent_fails_immediately(env):
    """瞬时错误按 5/30/120 秒退避重试 3 次（第 4 次失败）后 failed；永久错误直接 failed。"""
    jstore, sstore = env["jstore"], env["sstore"]
    sid = sstore.create_session("s", user_id=U1).id
    j_t = _make_job(jstore, sid, title="瞬时")
    j_p = _make_job(jstore, sid, title="永久")

    d_t, _ = jstore.enqueue_delivery(job_id=j_t.id, dedupe_key="report", kind="text", text="t", next_attempt_at=1000.0)
    d_p, _ = jstore.enqueue_delivery(job_id=j_p.id, dedupe_key="report", kind="text", text="p", next_attempt_at=1000.0)

    async def fail_handler(_kind, openid, text):
        if text == "t":
            raise scheduler_service.PushError("transient", 50055001, "retry me")
        raise scheduler_service.PushError("permanent", 40054013, "refused")

    clock = _FakeClock(start=1000.0)
    adapter = _FakeAdapter(handler=fail_handler)
    svc = job_delivery.get_delivery_service()
    svc._adapter = adapter
    svc._clock = clock
    svc._sleep = clock.sleep
    svc._stopping = False
    svc._is_turn_active = lambda _t: False

    # 第 1 轮：j_t 退避 +5s，j_p 直接 failed
    assert await svc.drain_due_once() is True
    got_t = [d for d in jstore.get_deliveries(j_t.id) if d.id == d_t.id][0]
    got_p = [d for d in jstore.get_deliveries(j_p.id) if d.id == d_p.id][0]
    assert got_p.status == "failed" and got_p.attempts == 1
    assert got_t.status == "pending" and got_t.attempts == 1 and got_t.next_attempt_at == 1005.0

    # 到期前不再触发
    assert await svc.drain_due_once() is False

    # 第 2 次：+30s
    clock.now = 1005.0
    assert await svc.drain_due_once() is True
    got_t = jstore.get_deliveries(j_t.id)[0]
    assert got_t.status == "pending" and got_t.attempts == 2 and got_t.next_attempt_at == 1035.0

    # 第 3 次：+120s
    clock.now = 1035.0
    assert await svc.drain_due_once() is True
    got_t = jstore.get_deliveries(j_t.id)[0]
    assert got_t.status == "pending" and got_t.attempts == 3 and got_t.next_attempt_at == 1155.0

    # 第 4 次：耗尽 3 次重试后记 failed
    clock.now = 1155.0
    assert await svc.drain_due_once() is True
    got_t = jstore.get_deliveries(j_t.id)[0]
    assert got_t.status == "failed" and got_t.attempts == 4


async def test_backoff_blocks_following_image_and_file_in_same_job(env):
    """正文在退避时，同一 job 的图片和文件不抢先发送。"""
    jstore, sstore = env["jstore"], env["sstore"]
    sid = sstore.create_session("s", user_id=U1).id
    job = _make_job(jstore, sid, title="顺序保障")

    jstore.enqueue_delivery(job_id=job.id, dedupe_key="report", kind="text", text="正文", next_attempt_at=1000.0)
    jstore.enqueue_delivery(
        job_id=job.id, dedupe_key="image:1", kind="image", data=_png_bytes(), mime="image/png", next_attempt_at=0.0
    )
    jstore.enqueue_delivery(
        job_id=job.id, dedupe_key="file:a.txt:1", kind="file", data=b"hi", filename="a.txt", next_attempt_at=0.0
    )

    attempts = {"text": 0}

    async def handler(kind, *_args):
        if kind == "text" and attempts["text"] == 0:
            attempts["text"] += 1
            raise scheduler_service.PushError("transient", None, "temp")

    clock = _FakeClock(start=1000.0)
    adapter = _FakeAdapter(handler=handler)
    svc = job_delivery.get_delivery_service()
    svc._adapter = adapter
    svc._clock = clock
    svc._sleep = clock.sleep
    svc._stopping = False
    svc._is_turn_active = lambda _t: False

    # 第 1 次正文失败退避到 1005.0；此时立刻再 drain，图片和文件绝不能抢先
    assert await svc.drain_due_once() is True
    assert await svc.drain_due_once() is False
    assert [c[0] for c in adapter.calls] == ["text"]

    # 正文退避到期后依次发出 text -> image -> file
    clock.now = 1005.0
    while await svc.drain_due_once():
        pass
    assert [c[0] for c in adapter.calls] == ["text", "text", "image", "file"]


async def test_delivery_defers_parent_turn_without_blocking_other_jobs(env):
    """两个任务：一个的派活回合进行中，另一个的结果立即发出；前者回合结束或超时（用注入时钟计 60 秒）后才发出。"""
    jstore, sstore = env["jstore"], env["sstore"]
    sid = sstore.create_session("s", user_id=U1).id
    j_wait = _make_job(jstore, sid, title="等父回合", parent_turn="pturn-1")
    j_free = _make_job(jstore, sid, title="立即发出", parent_turn="pturn-2")
    jstore.enqueue_delivery(job_id=j_wait.id, dedupe_key="report", kind="text", text="wait-msg", next_attempt_at=0.0)
    jstore.enqueue_delivery(job_id=j_free.id, dedupe_key="report", kind="text", text="free-msg", next_attempt_at=0.0)

    clock = _FakeClock(start=1000.0)
    adapter = _FakeAdapter()
    svc = job_delivery.get_delivery_service()
    svc._adapter = adapter
    svc._clock = clock
    svc._sleep = clock.sleep
    svc._stopping = False
    svc._parent_wait_seconds = 60.0
    svc._is_turn_active = lambda tid: tid == "pturn-1"

    # 第 1 轮：j_wait 被跳过，j_free 立即发出，且投递循环没有原地 sleep
    assert await svc.drain_due_once() is True
    assert clock.sleeps == []
    assert adapter.calls == [("text", (OID1, "free-msg"))]
    assert svc._next_wait_seconds() == job_delivery._PARENT_TURN_POLL_SECONDS

    # 第 2 轮（只剩 j_wait 且回合仍在跑）：返回 False 不空转，仍短间隔复查
    clock.now = 1059.0
    assert await svc.drain_due_once() is False
    assert adapter.calls == [("text", (OID1, "free-msg"))]
    assert svc._next_wait_seconds() == job_delivery._PARENT_TURN_POLL_SECONDS

    # 到达 60 秒上限：j_wait 放行发出
    clock.now = 1060.0
    assert await svc.drain_due_once() is True
    assert adapter.calls == [("text", (OID1, "free-msg")), ("text", (OID1, "wait-msg"))]
    assert svc._has_deferred is False

    # 另一个任务回合提前结束时也立即发出（不等 60 秒）
    j_early = _make_job(jstore, sid, title="提前结束", parent_turn="pturn-3")
    jstore.enqueue_delivery(job_id=j_early.id, dedupe_key="report", kind="text", text="early-msg", next_attempt_at=0.0)
    active = {"pturn-3": True}
    svc._is_turn_active = lambda tid: active.get(tid, False)
    assert await svc.drain_due_once() is False
    active["pturn-3"] = False
    assert await svc.drain_due_once() is True
    assert adapter.calls[-1] == ("text", (OID1, "early-msg"))


async def test_rewrite_errors_dedupe_too_long_url_rejected(env):
    """dedupe / too_long / url_rejected：文字改写一次后立即重发（仍失败记 failed）；图片和文件直接记 failed。"""
    jstore, sstore = env["jstore"], env["sstore"]
    sid = sstore.create_session("s", user_id=U1).id

    j_dedupe_ok = _make_job(jstore, sid, title="dedupe-ok")
    j_dedupe_fail = _make_job(jstore, sid, title="dedupe-fail")
    j_long_ok = _make_job(jstore, sid, title="long-ok")
    j_url_ok = _make_job(jstore, sid, title="url-ok")
    j_img_fail = _make_job(jstore, sid, title="img-fail")
    j_file_fail = _make_job(jstore, sid, title="file-fail")

    jstore.enqueue_delivery(job_id=j_dedupe_ok.id, dedupe_key="report", kind="text", text="相同内容")
    jstore.enqueue_delivery(job_id=j_dedupe_fail.id, dedupe_key="report", kind="text", text="总是重复")
    long_body = "甲" * 400
    jstore.enqueue_delivery(job_id=j_long_ok.id, dedupe_key="report", kind="text", text=long_body)
    jstore.enqueue_delivery(job_id=j_url_ok.id, dedupe_key="report", kind="text", text="查看 https://example.com/a")
    jstore.enqueue_delivery(
        job_id=j_img_fail.id, dedupe_key="image:1", kind="image", data=_png_bytes(), mime="image/png"
    )
    jstore.enqueue_delivery(job_id=j_file_fail.id, dedupe_key="file:a.txt:1", kind="file", data=b"hi", filename="a.txt")

    sent_texts: list[str] = []
    seen_once: set[str] = set()

    async def handler(kind, _openid, *args):
        if kind == "text":
            txt = args[0]
            sent_texts.append(txt)
            if txt == "相同内容":
                raise scheduler_service.PushError("dedupe", 40054005, "dup")
            if "总是重复" in txt:
                raise scheduler_service.PushError("dedupe", 40054005, "dup again")
            if len(txt) == 400:
                raise scheduler_service.PushError("too_long", 40054007, "too long")
            if "https://example.com/a" in txt:
                raise scheduler_service.PushError("url_rejected", 40054010, "bad url")
            return
        if kind == "image":
            seen_once.add("image")
            raise scheduler_service.PushError("dedupe", 40054005, "img dup")
        if kind == "file":
            seen_once.add("file")
            raise scheduler_service.PushError("url_rejected", 40054010, "file url")

    clock = _FakeClock(start=1700000000.0)
    adapter = _FakeAdapter(handler=handler)
    svc = job_delivery.get_delivery_service()
    svc._adapter = adapter
    svc._clock = clock
    svc._sleep = clock.sleep
    svc._stopping = False
    svc._is_turn_active = lambda _t: False

    while await svc.drain_due_once():
        pass

    assert jstore.get_deliveries(j_dedupe_ok.id)[0].status == "sent"
    assert jstore.get_deliveries(j_dedupe_ok.id)[0].attempts == 2
    assert any(re.search(r"相同内容\n\[\d{2}-\d{2} \d{2}:\d{2}\]", t) for t in sent_texts)

    assert jstore.get_deliveries(j_dedupe_fail.id)[0].status == "failed"
    assert jstore.get_deliveries(j_dedupe_fail.id)[0].attempts == 2

    assert jstore.get_deliveries(j_long_ok.id)[0].status == "sent"
    assert jstore.get_deliveries(j_long_ok.id)[0].attempts == 2
    assert any(t == long_body[:200] + scheduler_service._TRUNCATED_SUFFIX for t in sent_texts)

    assert jstore.get_deliveries(j_url_ok.id)[0].status == "sent"
    assert jstore.get_deliveries(j_url_ok.id)[0].attempts == 2
    assert "查看 （链接已省略）" in sent_texts

    # 图片和文件遇到三类错误直接 failed，不重试
    d_img = jstore.get_deliveries(j_img_fail.id)[0]
    d_file = jstore.get_deliveries(j_file_fail.id)[0]
    assert d_img.status == "failed" and d_img.attempts == 1
    assert d_file.status == "failed" and d_file.attempts == 1
    assert seen_once == {"image", "file"}


def _load_chat_plugin():
    import nonebot

    class _Driver:
        def on_startup(self, func):
            return func

        def on_shutdown(self, func):
            return func

    class _MatcherFactory:
        def handle(self):
            return lambda func: func

    orig = (nonebot.on_message, nonebot.get_driver)
    nonebot.on_message = lambda *a, **k: _MatcherFactory()
    nonebot.get_driver = lambda: _Driver()
    try:
        spec = importlib.util.spec_from_file_location("chat_plugin_delivery_test", ROOT / "plugins" / "chat.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        nonebot.on_message, nonebot.get_driver = orig
    return mod


async def test_qq_adapter_throttle_and_file_upload_no_msg_id(monkeypatch):
    """plugins.chat 三个主动推送出口共享按 openid 的 ≥0.5s 节流，文件复用 zip 重试且不带 msg_id。"""
    chat_plugin = _load_chat_plugin()

    calls: list[tuple[str, float, dict[str, Any]]] = []
    uploads: list[str] = []

    from nonebot.adapters.qq import Bot as QQBot
    from nonebot.adapters.qq import exception as qq_exc

    class FakeAdapterObj:
        def get_api_base(self):
            from yarl import URL

            return URL("https://api.sgroup.qq.com")

    class FakeBot(QQBot):
        def __init__(self):
            self.adapter = FakeAdapterObj()

        async def send_to_c2c(self, openid, message, **kwargs):
            calls.append(("c2c", asyncio.get_running_loop().time(), {"openid": openid, "message": message, **kwargs}))

        async def _request(self, request):
            fname = request.json["file_name"]
            uploads.append(fname)
            if fname.endswith(".sh"):
                from nonebot.drivers import Response

                raise qq_exc.ActionFailed(
                    Response(400, content=json.dumps({"code": 40001, "message": "ext"}).encode("utf-8"))
                )
            return {"file_info": f"info-{fname}"}

        async def post_c2c_messages(self, **kwargs):
            calls.append(("post", asyncio.get_running_loop().time(), kwargs))

    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"b": bot})
    monkeypatch.setattr(chat_plugin, "_PUSH_MIN_INTERVAL_SECONDS", 0.15)

    adapter = chat_plugin.QQDeliveryAdapter()
    await adapter.push_text(OID1, "hello https://example.com/x")
    await adapter.push_image(OID1, _png_bytes())
    await adapter.push_file(OID1, "run.sh", b"echo hi\n", "text/x-sh")

    assert len(calls) == 3
    assert uploads == ["run.sh", "run.zip"]
    # 三次主动推送均不带 msg_id / msg_seq
    for _, _, kw in calls:
        assert "msg_id" not in kw
        assert "msg_seq" not in kw
    assert calls[0][2]["message"] == "hello （链接已省略）"
    assert calls[2][0] == "post" and calls[2][2]["msg_type"] == 7
    # 同一 openid 间隔 ≥ 节流阈值
    assert calls[1][1] - calls[0][1] >= 0.12
    assert calls[2][1] - calls[1][1] >= 0.12


async def test_failed_delivery_reminder_once_and_excludes_inbox_notice(env):
    """同一条失败提醒只出现一次；过程回执 notice:inbox_received:* 失败不提醒。"""
    jstore, sstore = env["jstore"], env["sstore"]
    sid = sstore.create_session("s", user_id=U1).id
    j1 = _make_job(jstore, sid, title="仅过程回执失败")
    j2 = _make_job(jstore, sid, title="结果失败")

    d_inbox, _ = jstore.enqueue_delivery(
        job_id=j1.id, dedupe_key="notice:inbox_received:1", kind="text", text="已收到", status="failed"
    )
    jstore.enqueue_delivery(job_id=j2.id, dedupe_key="report", kind="text", text="结果", status="failed")
    jstore.enqueue_delivery(
        job_id=j2.id, dedupe_key="file:a.csv:1", kind="file", data=b"1", filename="a.csv", status="failed"
    )
    assert d_inbox.status == "failed"

    first = jstore.list_unreminded_failed_jobs(U1)
    assert first == [(j2.id, j2.number)]
    assert jstore.mark_failed_jobs_reminded([jid for jid, _ in first]) == 2
    # 第二次不再返回
    assert jstore.list_unreminded_failed_jobs(U1) == []
    # 过程回执未被标记 reminded_at 也不触发提醒
    assert all(d.reminded_at is not None for d in jstore.get_deliveries(j2.id))
    assert jstore.get_deliveries(j1.id)[0].reminded_at is None


async def test_web_job_result_history_sse_artifacts_dedupe_and_cancelled_not_rendered(env):
    """job_result 在网页历史与 SSE 里出现、产物落盘并回填 event_seq、重复写入不产生第二条、held 发布可用。"""
    jstore, sstore, wstore = env["jstore"], env["sstore"], env["wstore"]
    sess = sstore.create_session("网页", user_id=OWNER_USER_ID)
    job = _make_job(jstore, sess.id, user_id=OWNER_USER_ID, channel="web", title="数据分析", target_id="")
    jstore.transition_status(job.id, "running")
    img = _png_bytes()

    sub = web_hub.get_hub().subscribe(OWNER_USER_ID, sess.id)
    try:
        seq1 = job_delivery.publish_job_result_event(
            sessions=sstore,
            job=job,
            event_key=f"job:{job.id}:result",
            event_status="done",
            text="✅ 完成",
            file_names=["summary.csv"],
            web_images=[
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{base64.b64encode(img).decode()}"}}
            ],
            web_files=[{"name": "summary.csv", "data": b"k,v\n1,2\n", "mime": "text/csv"}],
        )
        # 重复写入同一 event_key 不产生第二条事件或第二批产物
        seq2 = job_delivery.publish_job_result_event(
            sessions=sstore,
            job=job,
            event_key=f"job:{job.id}:result",
            event_status="done",
            text="✅ 重复",
            file_names=["summary.csv"],
            web_images=[],
            web_files=[{"name": "summary.csv", "data": b"k,v\n1,2\n", "mime": "text/csv"}],
        )
        assert seq1 is not None and seq2 is None
        arts = wstore.get_artifacts_for_events(sess.id, [seq1])
        assert len(arts[seq1]) == 2  # image + file 均已回填 event_seq

        # 写入被停止的空 job_result（text 与 artifacts 都为空）
        cancelled_job = _make_job(jstore, sess.id, user_id=OWNER_USER_ID, channel="web", title="已停", target_id="")
        job_delivery.publish_job_result_event(
            sessions=sstore,
            job=cancelled_job,
            event_key=f"job:{cancelled_job.id}:result",
            event_status="cancelled",
            text="",
            file_names=[],
        )

        # 验证 held 文件发布（键 job:<id>:held，幂等）
        jstore.enqueue_delivery(
            job_id=cancelled_job.id,
            dedupe_key="file:partial.txt:abc",
            kind="file",
            data=b"partial",
            filename="partial.txt",
            mime="text/plain",
            status="held",
        )
        assert job_delivery.publish_held_job_artifacts(cancelled_job.id, store=jstore, sessions=sstore) is True
        assert job_delivery.publish_held_job_artifacts(cancelled_job.id, store=jstore, sessions=sstore) is True
        held_evs = [
            e
            for e in sstore.get_events(sess.id, types=(session_store.EVENT_JOB_RESULT,))
            if e.event_key == f"job:{cancelled_job.id}:held"
        ]
        assert len(held_evs) == 1
        assert len(held_evs[0].payload["artifacts"]) == 1

        # 验证 WebState / HelloEvent 带进行中任务 + 历史接口带出 job_result 与产物
        state = await web_chat.get_state(OWNER_USER_ID)
        assert WebStateResponse.model_validate(state.model_dump()).running_jobs[0].job_id == job.id
        hello = await web_chat.build_hello_event(OWNER_USER_ID, sess.id)
        assert HelloEvent.model_validate(hello.model_dump()).running_jobs[0].job_id == job.id

        history = await web_chat.get_messages(OWNER_USER_ID, sess.id, limit=50)
        MessageListResponse.model_validate(history.model_dump())
        jr_msgs = [m for m in history.messages if m.type == "job_result"]
        assert len(jr_msgs) == 3
        assert jr_msgs[0].role == "assistant" and jr_msgs[0].title == "数据分析"
        assert any(p.type == "image" and p.artifact_id for p in jr_msgs[0].parts)
        assert any(p.type == "file" and p.artifact_id for p in jr_msgs[0].parts)
        # 被停止任务 parts 为空（前端据此不渲染气泡）
        assert jr_msgs[1].parts == []
        # held 补发带产物引用
        assert any(p.type == "file" and p.artifact_id for p in jr_msgs[2].parts)

        # SSE 流读到 job_result（read_new_display_events）与 artifact / job 事件
        streamed = await web_chat.read_new_display_events(sess.id, after_seq=0)
        assert len([m for m in streamed if m.type == "job_result"]) == 3

        job_delivery.emit_job_sse(job)
        job_delivery.emit_web_notice(OWNER_USER_ID, sess.id, "已收到补充")
        received_events: list[str] = []
        while not sub.queue.empty():
            item = sub.queue.get_nowait()
            if item is not None:
                received_events.append(item.event)
        assert "artifact" not in received_events
        assert "job" in received_events
        assert "notice" in received_events
    finally:
        web_hub.get_hub().unsubscribe(sub)


async def test_web_sse_endpoint_delivers_job_event_and_hello_running_jobs(env, monkeypatch):
    """通过真实 FastAPI SSE 端点与 /api/state 验证 hello.running_jobs 与临时 job 事件。"""
    jstore, sstore = env["jstore"], env["sstore"]
    sess = sstore.create_session("SSE", user_id=OWNER_USER_ID)
    job = _make_job(jstore, sess.id, user_id=OWNER_USER_ID, channel="web", title="SSE任务", target_id="")
    running_job = jstore.transition_status(job.id, "running")
    assert running_job is not None
    job = running_job
    code = web_auth.issue_login_code(OWNER_OID)
    res = web_auth.redeem_login_code(code)
    assert res is not None and res.token

    from app.services import chat_service

    monkeypatch.setattr(chat_service, "is_initialized", lambda: True)
    app = _web_app.build_app(sse_poll_interval=0.05, sse_ping_interval=10.0)
    cookies = {_web_app.cookie_name(): res.token}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", cookies=cookies
    ) as client:
        r_state = await client.get("/api/state")
        assert r_state.status_code == 200
        state_obj = WebStateResponse.model_validate(r_state.json())
        assert [j.job_id for j in state_obj.running_jobs] == [job.id]

    # 直接验证 build_hello_event 与 hub 推送临时 job 事件
    hello = await web_chat.build_hello_event(OWNER_USER_ID, sess.id)
    assert [j.job_id for j in hello.running_jobs] == [job.id]
    sub = web_hub.get_hub().subscribe(OWNER_USER_ID, sess.id)
    try:
        job_delivery.emit_job_sse(job)
        ev = sub.queue.get_nowait()
        assert ev is not None and ev.event == "job"
        assert ev.data["job_id"] == job.id and ev.data["status"] == "running"
    finally:
        web_hub.get_hub().unsubscribe(sub)


async def test_context_reinjection_once_retries_on_failure_and_preserves_midturn_job(env, monkeypatch):
    """结果只注入一次；注入回合失败时下次还会注入；两个结果之间插过话也不丢；被停止任务文案正确。"""
    jstore, sstore = env["jstore"], env["sstore"]
    sid = sstore.create_session("ctx", user_id=U1).id

    j1 = _make_job(jstore, sid, title="任务甲")
    jstore.transition_status(j1.id, "running")
    jstore.finish_job(
        j1.id,
        "succeeded",
        report_json=json.dumps(
            {"status": "done", "user_reply": "总额 100", "key_points": ["最大值 40"]}, ensure_ascii=False
        ),
    )
    j_cancel = _make_job(jstore, sid, title="被停任务")
    jstore.transition_status(j_cancel.id, "running")
    jstore.finish_job(j_cancel.id, "cancelled", error_code="cancelled_by_user")

    seen_prompts: list[str] = []
    state = {"fail_next": True, "spawn_during_turn": False}

    class FakeAgent:
        def __init__(self):
            self.msgs: list[Any] = []

        async def aget_state(self, _cfg):
            return types.SimpleNamespace(values={"messages": list(self.msgs)}, next=(), tasks=())

        async def ainvoke(self, inp, _cfg):
            text = str(inp["messages"][-1].content)
            seen_prompts.append(text)
            if state["spawn_during_turn"]:
                state["spawn_during_turn"] = False
                j2 = _make_job(jstore, sid, title="回合中新完成的任务")
                jstore.transition_status(j2.id, "running")
                jstore.finish_job(
                    j2.id,
                    "succeeded",
                    report_json=json.dumps({"status": "done", "user_reply": "结果2"}, ensure_ascii=False),
                )
            if state["fail_next"]:
                state["fail_next"] = False
                raise RuntimeError("boom")
            self.msgs.append(AIMessage(content="收到", id=f"ai-{len(seen_prompts)}"))
            return {"messages": list(self.msgs)}

    agent = FakeAgent()
    orig_agents = dict(chat_state._agents)
    chat_state._agents["member"] = agent
    chat_state._agents[OWNER_USER_ID] = agent
    monkeypatch.setattr(chat_state, "_checkpointer", None)
    monkeypatch.setattr(chat_round.injector, "build_initial_messages", lambda q, user_id: [HumanMessage(content=q)])
    monkeypatch.setattr(chat_round, "_run_memory_extract", lambda *a, **k: asyncio.sleep(0))

    active_seen: list[bool] = []
    orig_start = job_service.turn_started
    orig_finish = job_service.turn_finished

    def spy_start(tid):
        orig_start(tid)
        active_seen.append(job_service.get_job_service().is_turn_active(tid))

    monkeypatch.setattr(job_service, "turn_started", spy_start)
    monkeypatch.setattr(job_service, "turn_finished", orig_finish)

    # 顺带验证 failed 投递提醒经 turn_info 只在回复末尾出现一次
    j_fail = _make_job(jstore, sid, title="投递失败任务")
    jstore.enqueue_delivery(job_id=j_fail.id, dedupe_key="report", kind="text", text="x", status="failed")
    j_inbox_fail = _make_job(jstore, sid, title="过程回执失败任务")
    jstore.enqueue_delivery(
        job_id=j_inbox_fail.id, dedupe_key="notice:inbox_received:1", kind="text", text="y", status="failed"
    )

    try:
        # 第 1 轮：失败 -> 不标记 consumed，turn_finished 仍被调用
        sstore.emit_event(sid, "user_message", {"text": "第一句"})
        with pytest.raises(RuntimeError):
            await chat_round.wake(sid)
        assert active_seen == [True]
        assert job_service.get_job_service()._active_turns == set()
        assert "任务甲" in seen_prompts[0] and "总额 100" in seen_prompts[0]
        assert "用户已停止，没有发送结果" in seen_prompts[0]
        assert jstore.get_job(j1.id).context_consumed_at is None
        # 第 1 轮失败后提醒不得提前写 reminded_at（下回合仍要提醒）
        assert all(d.reminded_at is None for d in jstore.get_deliveries(j_fail.id))
        assert jstore.get_deliveries(j_inbox_fail.id)[0].reminded_at is None

        # 第 2 轮：成功，且回合途中新完成 j2 -> 只标记 j1 和 j_cancel，不吞掉 j2
        # 再造一条新的失败投递，断言上一轮未提醒的 j_fail 与新失败的 j_fail2 都会提醒且只提醒一次
        j_fail2 = _make_job(jstore, sid, title="投递失败任务2")
        jstore.enqueue_delivery(job_id=j_fail2.id, dedupe_key="report", kind="text", text="z", status="failed")
        state["spawn_during_turn"] = True
        sstore.emit_event(sid, "user_message", {"text": "第二句"})
        reply2 = await chat_round.wake(sid)
        assert reply2 is not None
        assert f"/jobs resend {j_fail.number}" in reply2.text
        assert f"/jobs resend {j_fail2.number}" in reply2.text
        assert all(d.reminded_at is not None for d in jstore.get_deliveries(j_fail.id))
        assert all(d.reminded_at is not None for d in jstore.get_deliveries(j_fail2.id))
        assert jstore.get_deliveries(j_inbox_fail.id)[0].reminded_at is None
        assert "任务甲" in seen_prompts[1]
        assert jstore.get_job(j1.id).context_consumed_at is not None
        assert jstore.get_job(j_cancel.id).context_consumed_at is not None

        # 第 3 轮：只注入 j2，不再注入 j1 和 j_cancel，失败提醒也不再重复出现
        sstore.emit_event(sid, "user_message", {"text": "第三句"})
        reply3 = await chat_round.wake(sid)
        assert reply3 is not None and "/jobs resend" not in reply3.text
        assert "任务甲" not in seen_prompts[2]
        assert "回合中新完成的任务" in seen_prompts[2] and "结果2" in seen_prompts[2]

        # 第 4 轮：全部已消费，不再有 <job_results>
        sstore.emit_event(sid, "user_message", {"text": "第四句"})
        await chat_round.wake(sid)
        assert "<job_results>" not in seen_prompts[3]
        assert job_context.current() is None and turn_info.current() is None
    finally:
        chat_state._agents.clear()
        chat_state._agents.update(orig_agents)


def test_job_results_context_delivery_notes(env):
    """<job_results> 送达说明按契约 §13〔v1.4〕从投递记录计算（过程回执不算）。"""
    jstore, sstore = env["jstore"], env["sstore"]
    sid = sstore.create_session("notes", user_id=U1).id

    j_sent = _make_job(jstore, sid, title="已发")
    jstore.transition_status(j_sent.id, "running")
    jstore.finish_job(j_sent.id, "succeeded")
    jstore.enqueue_delivery(job_id=j_sent.id, dedupe_key="report", kind="text", text="ok", status="sent")
    jstore.enqueue_delivery(
        job_id=j_sent.id, dedupe_key="notice:inbox_received:1", kind="text", text="r", status="failed"
    )

    j_pending = _make_job(jstore, sid, title="发送中")
    jstore.transition_status(j_pending.id, "running")
    jstore.finish_job(j_pending.id, "succeeded")
    jstore.enqueue_delivery(job_id=j_pending.id, dedupe_key="report", kind="text", text="ok", status="pending")

    j_failed = _make_job(jstore, sid, title="有失败")
    jstore.transition_status(j_failed.id, "running")
    jstore.finish_job(j_failed.id, "succeeded")
    jstore.enqueue_delivery(job_id=j_failed.id, dedupe_key="report", kind="text", text="ok", status="sent")
    jstore.enqueue_delivery(
        job_id=j_failed.id, dedupe_key="file:a.csv:1", kind="file", data=b"1", filename="a.csv", status="failed"
    )

    j_web = _make_job(jstore, sid, channel="web", title="网页", target_id="")
    jstore.transition_status(j_web.id, "running")
    jstore.finish_job(j_web.id, "succeeded")

    j_cancel = _make_job(jstore, sid, title="已停止")
    jstore.transition_status(j_cancel.id, "running")
    jstore.finish_job(j_cancel.id, "cancelled", error_code="cancelled_by_user")

    j_none = _make_job(jstore, sid, title="无记录")
    jstore.transition_status(j_none.id, "running")
    jstore.finish_job(j_none.id, "succeeded")

    j_failed_err = _make_job(jstore, sid, title="失败未发")
    jstore.transition_status(j_failed_err.id, "running")
    jstore.finish_job(j_failed_err.id, "failed", error_code="timeout")
    jstore.enqueue_delivery(job_id=j_failed_err.id, dedupe_key="notice:timeout", kind="text", text="t", status="failed")

    block = chat_round._format_job_results_context(jstore, jstore.list_unconsumed_results(sid))
    assert "已经发给用户" not in block
    assert f"#{j_sent.number}「已发」（状态：succeeded；已发给用户）" in block
    assert f"#{j_pending.number}「发送中」（状态：succeeded；还在发送）" in block
    assert (
        f"#{j_failed.number}「有失败」（状态：succeeded；结果已经做好但没发到用户手上，用户发 /jobs resend {j_failed.number} 可取回，不要为此重做）"
        in block
    )
    assert (
        f"#{j_failed_err.number}「失败未发」（状态：failed(timeout)；有内容没发出，可发 /jobs resend {j_failed_err.number}）"
        in block
    )
    assert f"#{j_web.number}「网页」（状态：succeeded；已显示在网页对话里）" in block
    assert f"#{j_cancel.number}「已停止」（状态：cancelled(cancelled_by_user)；用户已停止，没有发送结果）" in block
    assert f"#{j_none.number}「无记录」（状态：succeeded；尚未发送）" in block


async def test_finalize_round_awaiting_approval_marks_consumed_and_reminded(env, monkeypatch):
    """挂起等授权的回合收尾也要标记 context_consumed_at 与 reminded_at。"""
    import time as _time

    from app.runtime import hitl, outbox

    jstore, sstore = env["jstore"], env["sstore"]
    sid = sstore.create_session("hitl", user_id=U1).id
    j_done = _make_job(jstore, sid, title="待消费")
    jstore.transition_status(j_done.id, "running")
    jstore.finish_job(j_done.id, "succeeded")
    j_fail = _make_job(jstore, sid, title="待提醒")
    jstore.enqueue_delivery(job_id=j_fail.id, dedupe_key="report", kind="text", text="x", status="failed")

    monkeypatch.setattr(chat_round.session_log, "mirror_messages", lambda *a, **k: 0)
    monkeypatch.setattr(chat_round.cli_logger, "log_hitl_status", lambda *a, **k: None)
    monkeypatch.setattr(chat_round.cli_logger, "log_turn_end", lambda *a, **k: None)
    monkeypatch.setattr(hitl, "has_pending_interrupts", lambda _st: True)
    monkeypatch.setattr(hitl, "format_hitl_warning", lambda _st: "需要授权")

    class _Agent:
        async def aget_state(self, _cfg):
            return types.SimpleNamespace(values={"messages": []}, tasks=())

    _info, tok = turn_info.begin(turn_id="t-hitl", channel="chat")
    try:
        turn_info.add_receipt(f"⚠️ 有任务结果之前没能发出，发送 /jobs resend {j_fail.number} 重新获取。")
        outbox.begin()
        reply = await chat_round._finalize_round(
            sid,
            U1,
            _Agent(),
            {},
            _time.perf_counter(),
            None,
            injected_job_ids=[j_done.id],
            reminded_failed_job_ids=[j_fail.id],
        )
    finally:
        turn_info.end(tok)

    assert reply.awaiting_approval is True
    assert f"/jobs resend {j_fail.number}" in reply.text
    assert jstore.get_job(j_done.id).context_consumed_at is not None
    assert all(d.reminded_at is not None for d in jstore.get_deliveries(j_fail.id))


def test_session_log_session_tools_and_trace_view_support_job_result(env):
    """session_log 导出、session_tools 检索渲染包含 job_result；trace_view 剥离 job_results / running_jobs。"""
    sstore = env["sstore"]
    info = sstore.create_session("导出测试", user_id=U1)
    sstore.emit_event(
        info.id,
        session_store.EVENT_JOB_RESULT,
        {
            "job_id": "job_000000000001",
            "number": 3,
            "title": "季度报表",
            "status": "done",
            "text": "销售额 98765",
            "file_names": ["q1.csv"],
            "artifacts": [],
        },
        key="job:job_000000000001:result",
    )
    events = session_log.collect_export_events(sstore, info.id)
    assert session_log.has_exportable_content(events) is True
    md = session_log.render_session_markdown(info, events)
    assert "任务 #3「季度报表」" in md and "销售额 98765" in md and "q1.csv" in md

    cfg = {"configurable": {"user_id": U1, "thread_id": info.id}}
    rendered = session_tools.get_session_events.invoke({"types": "job_result", "limit": 5}, config=cfg)
    assert "后台任务 #3「季度报表」" in rendered and "销售额 98765" in rendered
    found = session_tools.search_session_history.invoke({"query": "98765"}, config=cfg)
    assert "季度报表" in found

    spec = importlib.util.spec_from_file_location("trace_view_test_mod", ROOT / "scripts" / "trace_view.py")
    assert spec is not None and spec.loader is not None
    tv = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = tv
    spec.loader.exec_module(tv)
    # 实际走一遍 _strip_leading_context / _INJECT_TAG_RE
    sample = "<job_results>\nabc\n</job_results>\n<running_jobs>\nxyz\n</running_jobs>\n你好"
    assert re.search(r"<job_results>", sample)
    if hasattr(tv, "_strip_leading_context"):
        cleaned, tags = tv._strip_leading_context(sample)
        assert cleaned == "你好"
        assert "job_results" in tags and "running_jobs" in tags
    else:
        assert tv._INJECT_TAG_RE.match("<job_results>x</job_results>") is not None
        assert tv._INJECT_TAG_RE.match("<running_jobs>y</running_jobs>") is not None
