"""app/runtime/turn_info.py 与 RequestContext.channel 的离线单测（原生 pytest，共享道）。"""

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app import config
from app.infra import session_store
from app.infra.session_store import SessionStore
from app.memory import extractor, injector
from app.runtime import steering, turn_info
from app.services import chat_round, chat_service, chat_state
from app.utils.context import RequestContext, get_request_context
from app.utils.identity import OWNER_USER_ID, owner_identity


class _RecordingAgent:
    """记录请求上下文与 TurnInfo 快照，并可选追加回执或抛异常。"""

    def __init__(
        self,
        *,
        reply_text: str = "模型回复",
        receipts: list[str] | None = None,
        exc: BaseException | None = None,
        on_invoke=None,
    ) -> None:
        self.reply_text = reply_text
        self.receipts = list(receipts or ())
        self.exc = exc
        self.on_invoke = on_invoke
        self.seen_ctx: list[RequestContext | None] = []
        self.seen_inputs: list[list[str]] = []
        self.seen_channels: list[str] = []

    async def aget_state(self, cfg: dict[str, Any]) -> Any:
        msgs = [AIMessage(content=self.reply_text)] if self.reply_text else []
        return SimpleNamespace(values={"messages": msgs}, tasks=(), next=())

    async def ainvoke(self, payload: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
        self.seen_ctx.append(get_request_context())
        info = turn_info.current()
        if info is not None:
            self.seen_channels.append(info.channel)
            for r in self.receipts:
                turn_info.add_receipt(r)
            if self.on_invoke is not None:
                await self.on_invoke()
            self.seen_inputs.append(list(info.inputs))
        if self.exc is not None:
            raise self.exc
        msgs = [AIMessage(content=self.reply_text)] if self.reply_text else []
        return {"messages": msgs}


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = SessionStore(str(tmp_path / "sessions.db"))
    session_store.set_store(store)
    monkeypatch.setattr(config, "DEPLOY_MODE", "cloud")
    monkeypatch.setattr(config, "STEERING_ENABLED", True)
    monkeypatch.setattr(config, "PROGRESS_ENABLED", False)
    monkeypatch.setattr(config, "QQ_FILE_ENABLED", False)
    monkeypatch.setattr(config, "SCHEDULER_ENABLED", False)
    monkeypatch.setattr(config, "CHECKPOINT_PRUNE_NESTED", False)
    monkeypatch.setattr(injector, "build_initial_messages", lambda q, **kw: [HumanMessage(content=q, name="user")])

    async def _noop_extract(text: str, *, user_id: str) -> None:
        return None

    monkeypatch.setattr(extractor, "extract_and_store_memory", _noop_extract)

    saved_init = chat_state._initialized
    saved_agents = dict(chat_state._agents)
    saved_cp = chat_state._checkpointer
    saved_tasks = set(chat_state._background_tasks)
    chat_state._initialized = True
    chat_state._agents.clear()
    chat_state._checkpointer = None
    chat_state._background_tasks.clear()
    try:
        yield store
    finally:
        new_tasks = list(chat_state._background_tasks)
        chat_state._background_tasks.clear()
        chat_state._background_tasks.update(saved_tasks)
        for t in new_tasks:
            t.cancel()
        chat_state._initialized = saved_init
        chat_state._agents.clear()
        chat_state._agents.update(saved_agents)
        chat_state._checkpointer = saved_cp
        session_store.set_store(None)
        store.close()


def test_request_context_channel_and_job_id_defaults():
    old = RequestContext("owner", "sid", True)
    assert old.channel == "chat" and old.job_id == ""
    full = RequestContext("u1", "s1", False, "raw", False, "web", "job_1234567890ab")
    assert full.channel == "web" and full.job_id == "job_1234567890ab"


def test_append_receipts_rules():
    assert turn_info.append_receipts("正文", []) == "正文"
    assert turn_info.append_receipts("正文", ["回执1", "  回执2  ", ""]) == "正文\n回执1\n回执2"
    assert turn_info.append_receipts("", ["回执1", "回执2"]) == "回执1\n回执2"
    assert turn_info.append_receipts("   ", ["回执1"]) == "回执1"


async def test_steering_middleware_appends_merged_followups_to_inputs():
    class _FakeStore:
        def __init__(self, events):
            self.events = events

        def get_pending_events(self, sid):
            return self.events

    events = [
        SimpleNamespace(seq=2, type="user_message", payload={"text": "再加个柱状图", "has_image": False}),
        SimpleNamespace(seq=3, type="user_message", payload={"text": "按这张图的配色", "has_image": True}),
    ]
    mw = steering.build_steering_middleware()
    info, ti_token = turn_info.begin("t1", "chat", inputs=["画折线图"])
    steer, st_token = steering.begin("s1", _FakeStore(events), initial_seq=1)
    try:
        res = await mw.abefore_model({}, None)
        assert res is not None and len(res["messages"]) == 2
        assert info.inputs == ["画折线图", "再加个柱状图", "按这张图的配色"]
        assert steer.injected_texts == ["再加个柱状图"]
    finally:
        steering.end(st_token)
        turn_info.end(ti_token)


async def test_wake_sets_web_channel_and_appends_receipts(env):
    store = env
    sid = store.get_active_session_id(user_id=OWNER_USER_ID)
    agent = _RecordingAgent(reply_text="好的，已开始。", receipts=["📋 任务 #1「分析」已开始处理，做完直接发给你。"])
    chat_state._agents["owner"] = agent

    src_token = chat_service.bind_turn_source("web")
    try:
        store.emit_event(sid, "user_message", {"text": "帮我分析表格"})
        reply = await chat_round.wake(sid, turn_start=time.perf_counter(), raw_id="web")
        pending_bg = list(chat_state._background_tasks)
        if pending_bg:
            await asyncio.gather(*pending_bg, return_exceptions=True)
    finally:
        chat_service.reset_turn_source(src_token)

    assert reply is not None
    assert agent.seen_ctx[0] is not None and agent.seen_ctx[0].channel == "web"
    assert agent.seen_channels == ["web"]
    assert agent.seen_inputs == [["帮我分析表格"]]
    assert reply.text == "好的，已开始。\n📋 任务 #1「分析」已开始处理，做完直接发给你。"
    assert turn_info.current() is None


async def test_empty_reply_with_receipts_omits_placeholder(env):
    store = env
    sid = store.get_active_session_id(user_id=OWNER_USER_ID)
    agent = _RecordingAgent(reply_text="", receipts=["📋 任务 #1「导出」已开始处理。"])
    chat_state._agents["owner"] = agent

    store.emit_event(sid, "user_message", {"text": "导出 CSV"})
    reply = await chat_round.wake(sid, turn_start=time.perf_counter(), raw_id="qq")
    pending_bg = list(chat_state._background_tasks)
    if pending_bg:
        await asyncio.gather(*pending_bg, return_exceptions=True)

    assert reply is not None
    assert agent.seen_ctx[0] is not None and agent.seen_ctx[0].channel == "chat"
    assert reply.text == "📋 任务 #1「导出」已开始处理。"
    assert "没有生成回复" not in reply.text


async def test_failure_and_timeout_replies_preserve_receipts(env):
    chat_state._agents["owner"] = _RecordingAgent(
        receipts=["📋 任务 #2「重算」已开始处理。"],
        exc=RuntimeError("boom"),
    )
    reply_err = await chat_service.process_message("重算一下", identity=owner_identity())
    assert reply_err is not None
    assert reply_err.text == "处理时出了点问题，请稍后再试\n📋 任务 #2「重算」已开始处理。"
    assert turn_info.current() is None

    chat_state._agents["owner"] = _RecordingAgent(
        receipts=["📋 任务 #3「超时任务」已开始处理。"],
        exc=TimeoutError(),
    )
    reply_to = await chat_service.process_message("再跑一次", identity=owner_identity())
    assert reply_to is not None
    assert reply_to.text.endswith("\n📋 任务 #3「超时任务」已开始处理。")
    assert "超过" in reply_to.text
    assert turn_info.current() is None
