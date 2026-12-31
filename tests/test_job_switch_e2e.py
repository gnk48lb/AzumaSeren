"""S1-6 切换端到端离线测试：派活、聊天、插话、判重、并发工具、多行原话、装配失败降级与真实 provider 工具可见性。"""

import asyncio
import base64
import dataclasses
import types
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app import config
from app.agents import job_agent, orchestrator, prompts, running_jobs
from app.infra import checkpointer, job_store, modal_sandbox, models, schedule_store, session_store
from app.infra.job_store import JobStore
from app.infra.session_store import SessionStore
from app.runtime import job_context, outbox, steering, turn_info
from app.services import chat_round, chat_service, chat_state, job_delivery, job_service
from app.tools import job_report_tools, job_tools
from app.utils.context import RequestContext, reset_request_context, set_request_context
from app.utils.identity import resolve_platform_user

U1 = resolve_platform_user("OID0001S16")
U2 = resolve_platform_user("OID0002S16")

_EXPECTED_SUPERVISOR_TOOLS_CODE = {
    "rag",
    "web_search",
    "read_webpage_content",
    "av_graph_rag",
    "execute_sql",
    "search_places",
    "plan_route",
    "weather",
    "place_detail",
    "get_current_time",
    "search_session_history",
    "get_session_events",
    "spawn_job",
    "send_to_job",
    "stop_job",
    "list_jobs",
    "read_file",  # deepagents 保留的只读转存回读工具
}


class _ScriptedMainAgent:
    """可控的假主管图：记录收到的最后一条用户消息文本，按脚本执行异步工具调用或直接返回文本。"""

    def __init__(self, handler=None):
        self.handler = handler
        self.seen_inputs: list[str] = []
        self.threads: dict[str, list[BaseMessage]] = {}

    async def aget_state(self, cfg):
        tid = cfg["configurable"]["thread_id"]
        msgs = list(self.threads.get(tid, []))
        return types.SimpleNamespace(values={"messages": msgs}, next=(), tasks=())

    async def ainvoke(self, inp, cfg):
        tid = cfg["configurable"]["thread_id"]
        msgs = list(inp.get("messages") or [])
        last = msgs[-1] if msgs else None
        text = str(getattr(last, "content", "") or "")
        self.seen_inputs.append(text)
        thread = self.threads.setdefault(tid, [])
        thread.extend(msgs)
        if self.handler is not None:
            reply_text = await self.handler(text, cfg)
        else:
            reply_text = "收到。"
        ai = AIMessage(content=reply_text)
        thread.append(ai)
        return {"messages": list(thread)}


class _FuncJobAgent:
    def __init__(self, fn):
        self._fn = fn
        self.seen_texts: list[str] = []

    async def ainvoke(self, inp, cfg):
        msgs = inp.get("messages") or []
        text = str(getattr(msgs[0], "content", "") or "") if msgs else ""
        self.seen_texts.append(text)
        return await self._fn(text, cfg)


class _RecordingAdapter:
    def __init__(self):
        self.events: list[tuple[str, str, Any]] = []

    async def push_text(self, openid: str, text: str) -> None:
        self.events.append(("text", openid, text))

    async def push_image(self, openid: str, data: bytes) -> None:
        self.events.append(("image", openid, data))

    async def push_file(self, openid: str, filename: str, data: bytes, mime: str) -> None:
        self.events.append(("file", openid, (filename, data, mime)))


class _ProviderSpyModel(BaseChatModel):
    """返回生产同款 provider 标识（anthropic / google_genai），记录实际绑定到模型的工具名集合。"""

    provider_name: str
    bound_tools: list[str] = []

    @property
    def _llm_type(self) -> str:
        return f"spy-{self.provider_name}"

    def _get_ls_params(self, stop=None, **kwargs):
        return {"ls_provider": self.provider_name, "ls_model_name": "spy-model"}

    def bind_tools(self, tools, **kwargs):
        names = [getattr(t, "name", None) or (t.get("name") if isinstance(t, dict) else str(t)) for t in tools]
        self.bound_tools.clear()
        self.bound_tools.extend(names)
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


async def _wait_until(pred, *, timeout: float = 5.0, interval: float = 0.02) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if pred():
            return
        await asyncio.sleep(interval)
    raise AssertionError("等待条件超时")


@pytest.fixture
async def e2e_env(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "DEPLOY_MODE", "cloud")
    monkeypatch.setattr(config, "SCHEDULER_ENABLED", False)
    monkeypatch.setattr(config, "STEERING_ENABLED", True)
    monkeypatch.setattr(config, "JOB_MAX_RUNNING_PER_USER", 3)
    monkeypatch.setattr(config, "JOB_MAX_QUEUED_PER_USER", 5)
    monkeypatch.setattr(config, "JOB_DAILY_MINUTES_PER_MEMBER", 0)
    monkeypatch.setattr(config, "MODAL_MAX_SANDBOXES_PER_USER", 4)
    monkeypatch.setattr(config, "MODAL_MAX_SANDBOXES_TOTAL", 10)
    monkeypatch.setattr(config, "JOBS_DB_PATH", str(tmp_path / "jobs.db"))
    monkeypatch.setattr(config, "JOB_FILES_DIR", str(tmp_path / "job_files"))
    monkeypatch.setattr(config, "SCHEDULES_DB_PATH", str(tmp_path / "sched.db"))

    jstore = JobStore(str(tmp_path / "jobs.db"), files_dir=str(tmp_path / "job_files"))
    sstore = SessionStore(str(tmp_path / "sessions.db"))
    sc_store = schedule_store.ScheduleStore(str(tmp_path / "sched.db"))
    job_store.set_job_store(jstore)
    session_store.set_store(sstore)
    schedule_store.set_schedule_store(sc_store)

    class _FakeRoutedSandbox:
        def current_generation(self, _u: str, _s: str) -> str:
            return "gen-1"

    modal_calls: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(modal_sandbox, "pin_session", lambda u, s: lambda: None)
    monkeypatch.setattr(modal_sandbox, "rotate_session_outputs", lambda *a, **k: True)
    monkeypatch.setattr(modal_sandbox, "get_routed_sandbox", lambda: _FakeRoutedSandbox())
    monkeypatch.setattr(
        modal_sandbox, "interrupt_session_nowait", lambda u, s: modal_calls.append(("interrupt", (u, s)))
    )
    monkeypatch.setattr(modal_sandbox, "reset_session", lambda u, s: modal_calls.append(("reset_session", (u, s))))
    monkeypatch.setattr(modal_sandbox, "reset_user", lambda u: (modal_calls.append(("reset_user", (u,))), 0)[1])
    monkeypatch.setattr(
        chat_round.injector,
        "build_initial_messages",
        lambda q, user_id=None, **kw: [HumanMessage(content=q, name="user")],
    )

    async def _noop_extract(*_a, **_k):
        return None

    monkeypatch.setattr(chat_round, "_run_memory_extract", _noop_extract)

    adapter = _RecordingAdapter()
    saver = await checkpointer.open_checkpointer(str(tmp_path / "cp.db"))
    chat_state._checkpointer = saver
    chat_state._initialized = True
    chat_state._member_code_enabled = True
    chat_state._current_turns.clear()
    chat_state._waiting_followups.clear()

    job_service.reset_for_tests()
    job_delivery.reset_for_tests()

    yield {
        "jstore": jstore,
        "sstore": sstore,
        "sc_store": sc_store,
        "adapter": adapter,
        "modal_calls": modal_calls,
        "saver": saver,
        "tmp_path": tmp_path,
    }

    await job_service.shutdown()
    await job_delivery.shutdown()
    job_service.reset_for_tests()
    job_delivery.reset_for_tests()
    await checkpointer.close_checkpointer(saver)
    chat_state._checkpointer = None
    chat_state._agents = {}
    chat_state._initialized = False
    chat_state._current_turns.clear()
    chat_state._waiting_followups.clear()
    schedule_store.close_schedule_store()
    session_store.close_store()
    job_store.close_job_store()


def _install_main(agent: _ScriptedMainAgent) -> None:
    chat_state._agents = {"owner": agent, "member": agent}


async def test_e2e_spawn_immediate_chat_during_job_q04_q06_and_job_results_once(e2e_env, monkeypatch):
    """覆盖：派活立即返回并交付、长任务中聊天、Q04 插话双回执、Q06 建提醒、追问 <job_results> 只注入一次。"""
    jstore, sstore, adapter = e2e_env["jstore"], e2e_env["sstore"], e2e_env["adapter"]
    started = asyncio.Event()
    release_job = asyncio.Event()
    seen_inbox: list[str] = []

    async def job_handler(text: str, _cfg):
        started.set()
        run = job_context.current()
        assert run is not None
        await release_job.wait()
        drained = jstore.drain_inbox(run.job_id)
        seen_inbox.extend(item.text for item in drained)
        if drained:
            run.emit_notice("inbox_received", job_report_tools.INBOX_RECEIVED_NOTICE_TEMPLATE.format(number=run.number))
        run.try_set_report(
            job_context.JobReport(user_reply="分析结果是 42", status="done", key_points=("关键数字 42",))
        )
        return {"messages": [AIMessage(content="done")]}

    job_service.configure(_FuncJobAgent(job_handler))
    job_service.start()
    job_delivery.start(adapter)

    monkeypatch.setattr(config, "SCHEDULER_ENABLED", True)
    from app.tools import schedule_tools

    step = {"n": 0}

    async def main_handler(_text: str, _cfg):
        step["n"] += 1
        n = step["n"]
        if n == 1:
            await job_tools.spawn_job.ainvoke({"title": "分析销量", "brief": "给出汇总"})
            return "好的，已安排。"
        if n == 2:
            # 长任务中聊天
            return "今天天气不错。"
        if n == 3:
            # Q04 插话
            await job_tools.send_to_job.ainvoke({"job_number": 1, "note": "改看华东"})
            return "已帮你转达。"
        if n == 4:
            # Q06 建提醒
            res = schedule_tools.create_scheduled_task.invoke(
                {"title": "喝水提醒", "mode": "reminder", "prompt": "记得喝水", "in_minutes": 30}
            )
            assert "已创建" in res or "喝水提醒" in res
            return "提醒建好了。"
        return "根据结果，答案是 42。"

    agent = _ScriptedMainAgent(main_handler)
    _install_main(agent)

    # 1. 派活立即返回，末尾带回执
    r1 = await chat_service.process_message("帮我分析销量", None, identity=U1)
    assert "好的，已安排。" in r1.text
    assert "📋 任务 #1「分析销量」已开始处理，做完直接发给你。" in r1.text
    await asyncio.wait_for(started.wait(), timeout=5.0)

    # 2. 长任务中聊天，在 job 结束前得到回复
    r2 = await chat_service.process_message("顺便聊聊", None, identity=U1)
    assert "今天天气不错。" in r2.text

    # 3. Q04 插话：先有“已转给”，job 吸收后有“已收到”，原话进收件箱
    r3 = await chat_service.process_message("换成华东区", None, identity=U1)
    assert "↪️ 已把你的补充转给任务 #1。" in r3.text

    # 4. Q06 长任务中建提醒：定时任务建成，job 不受影响
    r4 = await chat_service.process_message("30分钟后提醒我喝水", None, identity=U1)
    assert "提醒建好了。" in r4.text
    assert jstore.get_job_by_number(U1.user_id, 1).status == "running"
    assert len(e2e_env["sc_store"].list_jobs(U1.user_id)) == 1

    # 放行 job，等交付
    release_job.set()
    await _wait_until(lambda: jstore.get_job_by_number(U1.user_id, 1).status == "succeeded")
    await _wait_until(lambda: sum(1 for k, _, _ in adapter.events if k == "text") >= 2)
    texts = [payload for kind, _oid, payload in adapter.events if kind == "text"]
    assert any("✅ 任务 #1 已收到你的补充。" in t for t in texts), texts
    assert any("分析结果是 42" in t for t in texts), texts
    assert any("换成华东区" in item and "主管备注：改看华东" in item for item in seen_inbox), seen_inbox

    # 5. 追问结果：<job_results> 只注入一次
    await chat_service.process_message("刚才分析的结论是什么？", None, identity=U1)
    assert "<job_results>" in agent.seen_inputs[-1] and "42" in agent.seen_inputs[-1]
    await chat_service.process_message("再问一个别的问题", None, identity=U1)
    assert "<job_results>" not in agent.seen_inputs[-1]


async def test_e2e_q02_dedupe_split_and_send_to_ended_job(e2e_env):
    """覆盖：Q02 重发（跨回合 + 并入当前回合）、一句话拆两个任务、任务刚结束时插话。"""
    jstore = e2e_env["jstore"]
    sstore = e2e_env["sstore"]
    started = asyncio.Event()
    release_job = asyncio.Event()

    async def slow_job(_text: str, _cfg):
        started.set()
        await release_job.wait()
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply="完成", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    job_service.configure(_FuncJobAgent(slow_job))
    job_service.start()

    mode = {"val": "spawn"}

    async def main_handler(_text: str, _cfg):
        if mode["val"] == "spawn":
            await job_tools.spawn_job.ainvoke({"title": "画折线图", "brief": "用蓝线"})
        elif mode["val"] == "split":
            await job_tools.spawn_job.ainvoke({"title": "画图", "brief": "柱状图"})
            await job_tools.spawn_job.ainvoke({"title": "导出表格", "brief": "汇总 csv"})
        elif mode["val"] == "send_ended":
            await job_tools.send_to_job.ainvoke({"job_number": 1, "note": ""})
        return "好的。"

    _install_main(_ScriptedMainAgent(main_handler))

    # 1. Q02 跨回合重发同一句
    r1 = await chat_service.process_message("画一个销售折线图", None, identity=U1)
    assert "任务 #1「画折线图」已开始处理" in r1.text
    await asyncio.wait_for(started.wait(), timeout=5.0)
    r2 = await chat_service.process_message("画一个销售折线图", None, identity=U1)
    assert "任务 #1「画折线图」已经在处理中，没有重复开始。" in r2.text
    assert len(jstore.list_active_jobs(U1.user_id)) == 1

    # 2. Q02 重发被并进当前回合（steering 合并同句后再 spawn_job）
    sid = sstore.get_active_session_id(user_id=U1.user_id)
    ctx_tok = set_request_context(
        RequestContext(user_id=U1.user_id, session_id=sid, is_owner=False, raw_id=U1.raw_id, channel="chat")
    )
    info, ti_tok = turn_info.begin("turn-merged", "chat", inputs=["重新分析一遍"])
    try:
        await job_tools.spawn_job.ainvoke({"title": "分析A", "brief": "初版"})
        # 模拟 steering 并入完全相同的重发消息
        turn_info.add_input("重新分析一遍")
        res_dup = await job_tools.spawn_job.ainvoke({"title": "分析B", "brief": "不同标题也应判重"})
        assert "已经在处理中" in res_dup
        assert len(jstore.list_active_jobs(U1.user_id)) == 2  # #1 与 #2，没有建 #3
    finally:
        turn_info.end(ti_tok)
        reset_request_context(ctx_tok)

    # 3. 一句话拆两个任务
    mode["val"] = "split"
    r_split = await chat_service.process_message("帮我画图并导出表格", None, identity=U1)
    assert "已排队" in r_split.text
    assert len(jstore.list_active_jobs(U1.user_id)) == 4  # 原 2 + 新拆 2

    # 4. 任务刚结束时插话：回执说明没转成，不会无声无息
    release_job.set()
    await _wait_until(lambda: jstore.get_job_by_number(U1.user_id, 1).status == "succeeded")
    mode["val"] = "send_ended"
    r_ended = await chat_service.process_message("顺便改颜色", None, identity=U1)
    assert "⚠️ 任务 #1 已经结束，这条补充没有转给它。" in r_ended.text


async def test_e2e_w10_share_now_and_overwrite_same_filename(e2e_env):
    """W10：share_now 的文件先投递，更新后的同名文件能再次投递。"""
    jstore, adapter = e2e_env["jstore"], e2e_env["adapter"]
    first_sent = asyncio.Event()
    proceed = asyncio.Event()

    async def job_handler(_text: str, _cfg):
        run = job_context.current()
        assert run is not None
        share_tool = next(t for t in job_report_tools.build_job_report_tools() if t.name == "share_now")
        outbox.push_file({"name": "report.csv", "data": b"v1\n", "mime": "text/csv"})
        await asyncio.to_thread(share_tool.invoke, {"note": "先交可用版"})
        first_sent.set()
        await proceed.wait()
        outbox.push_file({"name": "report.csv", "data": b"v2\n", "mime": "text/csv"})
        run.try_set_report(job_context.JobReport(user_reply="更新版已完成", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    job_service.configure(_FuncJobAgent(job_handler))
    job_service.start()
    job_delivery.start(adapter)

    async def main_handler(_text: str, _cfg):
        await job_tools.spawn_job.ainvoke({"title": "导出报告", "brief": ""})
        return "开始导出。"

    _install_main(_ScriptedMainAgent(main_handler))
    await chat_service.process_message("导出一份报告", None, identity=U1)
    await asyncio.wait_for(first_sent.wait(), timeout=5.0)
    await _wait_until(lambda: any(k == "file" and p[1] == b"v1\n" for k, _, p in adapter.events))
    proceed.set()
    await _wait_until(lambda: jstore.get_job_by_number(U1.user_id, 1).status == "succeeded")
    await _wait_until(lambda: any(k == "file" and p[1] == b"v2\n" for k, _, p in adapter.events))


async def test_e2e_stop_command_interrupts_job_sandbox(e2e_env):
    """/stop：job 停止，沙箱命令被中断（仅 job 触发中断，主管回合本身不触发）。"""
    jstore, modal_calls = e2e_env["jstore"], e2e_env["modal_calls"]
    started = asyncio.Event()

    async def slow_job(_text: str, _cfg):
        started.set()
        await asyncio.sleep(30)
        return {"messages": []}

    job_service.configure(_FuncJobAgent(slow_job))
    job_service.start()

    async def main_handler(_text: str, _cfg):
        await job_tools.spawn_job.ainvoke({"title": "长任务", "brief": ""})
        return "已开始。"

    _install_main(_ScriptedMainAgent(main_handler))
    await chat_service.process_message("跑一个长任务", None, identity=U1)
    await asyncio.wait_for(started.wait(), timeout=5.0)

    stop_reply = await chat_service.process_message("/stop", None, identity=U1)
    assert "⏹️ 已停止任务 #1「长任务」。" in stop_reply.text
    await _wait_until(lambda: jstore.get_job_by_number(U1.user_id, 1).status == "cancelled")
    assert any(kind == "interrupt" and args[0] == U1.user_id for kind, args in modal_calls)


async def test_e2e_job_agent_build_failure_disables_dispatch_tools(e2e_env, monkeypatch):
    """job agent 装配失败：按无代码能力处理，主管没有派活工具且提示词无派活说明。"""
    monkeypatch.setattr(modal_sandbox, "member_code_status", lambda: (True, ""))
    monkeypatch.setattr(
        job_agent, "build_job_agent_runnable", lambda **_kw: (_ for _ in ()).throw(RuntimeError("build failed"))
    )
    captured: dict[str, Any] = {}
    real_create = orchestrator.create_deep_agent

    def spy_create(*args, **kwargs):
        captured.update(kwargs)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "create_deep_agent", spy_create)
    built = await orchestrator.build_main_agents(checkpointer=e2e_env["saver"])
    assert built.job_build is None
    tool_names = {getattr(t, "name", str(t)) for t in captured["tools"]}
    assert not (tool_names & {"spawn_job", "send_to_job", "stop_job", "list_jobs"})
    assert captured["system_prompt"] is prompts.CLOUD_MAIN_AGENT_PROMPT


@pytest.mark.parametrize("provider_name", ["anthropic", "google_genai"])
async def test_e2e_provider_visible_tool_names(e2e_env, monkeypatch, provider_name: str):
    """用生产同款 provider 标识（anthropic / google_genai）的假模型记录模型实际看到的工具名集合。"""
    spy_model = _ProviderSpyModel(provider_name=provider_name)
    monkeypatch.setattr(models, "orchestrator_llm", spy_model)
    monkeypatch.setattr(modal_sandbox, "member_code_status", lambda: (True, ""))
    monkeypatch.setattr(config, "SCHEDULER_ENABLED", False)
    fake_build = types.SimpleNamespace(
        runnable=object(),
        tool_names=job_agent.JOB_CODE_TOOL_NAMES,
        backend=None,
    )
    monkeypatch.setattr(job_agent, "build_job_agent_runnable", lambda **_kw: fake_build)
    monkeypatch.setattr(job_agent, "_assert_job_code_build", lambda _b: None)

    built = await orchestrator.build_main_agents(checkpointer=e2e_env["saver"])
    await built.member.ainvoke(
        {"messages": [HumanMessage(content="你好")]},
        {"configurable": {"thread_id": f"probe-{provider_name}"}},
    )
    assert set(spy_model.bound_tools) == _EXPECTED_SUPERVISOR_TOOLS_CODE, (provider_name, spy_model.bound_tools)


async def test_e2e_multiline_request_text_and_inbox_preserved_verbatim(e2e_env):
    """评审 3：带换行与缩进的代码原样出现在 job 输入与收件箱里；recent_conversation 正确去重本回合原话。"""
    jstore = e2e_env["jstore"]
    sstore = e2e_env["sstore"]
    job_seen: list[str] = []
    inbox_seen: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def job_handler(text: str, _cfg):
        job_seen.append(text)
        started.set()
        await release.wait()
        run = job_context.current()
        assert run is not None
        inbox_seen.extend(it.text for it in jstore.drain_inbox(run.job_id))
        run.try_set_report(job_context.JobReport(user_reply="ok", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    job_service.configure(_FuncJobAgent(job_handler))
    job_service.start()

    code_msg = "请帮我检查这段代码：\n```python\ndef add(a, b):\n    if a > 0:\n        return a + b\n    return b\n```"
    followup_code = "改成下面这样：\ndef sub(a, b):\n    return a - b"

    step = {"n": 0}

    async def main_handler(_text: str, _cfg):
        step["n"] += 1
        if step["n"] == 1:
            await job_tools.spawn_job.ainvoke({"title": "检查代码", "brief": ""})
        else:
            await job_tools.send_to_job.ainvoke({"job_number": 1, "note": ""})
        return "好的。"

    _install_main(_ScriptedMainAgent(main_handler))
    await chat_service.process_message(code_msg, None, identity=U1)
    await asyncio.wait_for(started.wait(), timeout=5.0)
    assert job_seen and "    if a > 0:\n        return a + b" in job_seen[0]
    assert "<recent_conversation>" not in job_seen[0], "本回合多行原话不应再出现在 recent_conversation"

    await chat_service.process_message(followup_code, None, identity=U1)
    release.set()
    await _wait_until(lambda: jstore.get_job_by_number(U1.user_id, 1).status == "succeeded")
    assert any("def sub(a, b):\n    return a - b" in x for x in inbox_seen), inbox_seen

    # 验证 recent_conversation 对多行/空白合并后的包含去重
    sid = sstore.get_active_session_id(user_id=U1.user_id)
    ev1 = sstore.emit_event(sid, "user_message", {"text": "早期对话"})
    ev2 = sstore.emit_event(sid, "user_message", {"text": "第一行\n  第二行"})
    recent = job_service._collect_recent_conversation(
        sstore, sid, spawn_seq=ev2, last_reset_seq=0, request_text="第一行\n  第二行\n\n补充句"
    )
    assert any("早期对话" in line for line in recent)
    assert not any("第一行" in line for line in recent)
    assert ev1 < ev2


async def test_e2e_concurrent_spawn_and_send_serialized_per_user(e2e_env):
    """评审 4：同一回合并发两个相同的 spawn_job 只建一个；并发两个 send_to_job 原话只写一次。"""
    jstore, sstore = e2e_env["jstore"], e2e_env["sstore"]
    sid = sstore.create_session("concurrent", user_id=U1.user_id).id
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_job(_text: str, _cfg):
        started.set()
        await release.wait()
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply="ok", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    job_service.configure(_FuncJobAgent(slow_job))
    job_service.start()

    ctx_tok = set_request_context(
        RequestContext(user_id=U1.user_id, session_id=sid, is_owner=False, raw_id=U1.raw_id, channel="chat")
    )
    _info, ti_tok = turn_info.begin("turn-conc", "chat", inputs=["统计销售数据"])
    try:
        r1, r2 = await asyncio.gather(
            job_tools.spawn_job.ainvoke({"title": "统计销售", "brief": "按月汇总"}),
            job_tools.spawn_job.ainvoke({"title": "统计销售", "brief": "按月汇总"}),
        )
        assert len(jstore.list_active_jobs(U1.user_id)) == 1
        assert ("已经在处理中" in r1) != ("已经在处理中" in r2)

        await asyncio.wait_for(started.wait(), timeout=5.0)
        turn_info.add_input("补充：改按季度")
        s1, s2 = await asyncio.gather(
            job_tools.send_to_job.ainvoke({"job_number": 1, "note": "季度口径"}),
            job_tools.send_to_job.ainvoke({"job_number": 1, "note": "季度口径"}),
        )
        job = jstore.get_job_by_number(U1.user_id, 1)
        items = jstore.drain_inbox(job.id)
        assert len(items) == 1, items
        assert "补充：改按季度" in items[0].text
        assert ("没有重复写入" in s1) != ("没有重复写入" in s2)
    finally:
        turn_info.end(ti_tok)
        reset_request_context(ctx_tok)
        release.set()
        await _wait_until(lambda: jstore.get_job_by_number(U1.user_id, 1).status == "succeeded")


async def test_unit_job_tools_rejections_and_running_jobs_middleware(e2e_env, monkeypatch):
    """覆盖：调度器未就绪、brief 超长、stop_job 收尾中不发已停止回执、每日时长上限、RunningJobsMiddleware 多模态与转义。"""
    jstore, sstore = e2e_env["jstore"], e2e_env["sstore"]
    sid = sstore.create_session("misc", user_id=U1.user_id).id

    ctx_tok = set_request_context(
        RequestContext(user_id=U1.user_id, session_id=sid, is_owner=False, raw_id=U1.raw_id, channel="chat")
    )
    info, ti_tok = turn_info.begin("turn-misc", "chat", inputs=["做个图"])
    try:
        # 1. 调度器未就绪 -> 拒绝并写回执
        res_unready = await job_tools.spawn_job.ainvoke({"title": "图", "brief": ""})
        assert "暂时不可用" in res_unready
        assert any("后台任务服务暂时不可用" in r for r in info.receipts)

        # 2. 启动调度器后 brief > 4000 拒绝，不静默截断
        job_service.configure(_FuncJobAgent(lambda _t, _c: asyncio.sleep(0, result={"messages": []})))
        job_service.start()
        res_long = await job_tools.spawn_job.ainvoke({"title": "长说明", "brief": "x" * 4001})
        assert "超过上限 4000 字" in res_long
        assert jstore.list_active_jobs(U1.user_id) == []

        # 3. 每日时长上限
        j_old = jstore.create_job(user_id=U1.user_id, session_id=sid, channel="chat", title="旧任务", request_text="旧")
        jstore.transition_status(j_old.id, "running", now=job_tools._local_midnight_ts() + 1)
        jstore.finish_job(j_old.id, "succeeded", now=job_tools._local_midnight_ts() + 121)
        monkeypatch.setattr(config, "JOB_DAILY_MINUTES_PER_MEMBER", 2)
        info.receipts.clear()
        res_daily = await job_tools.spawn_job.ainvoke({"title": "新任务", "brief": ""})
        assert "已达上限" in res_daily
        assert any("今日后台任务时长已达上限" in r for r in info.receipts)

        # 4. stop_job 对 finalizing 任务不发“已停止”回执
        j_fin = jstore.create_job(
            user_id=U1.user_id, session_id=sid, channel="chat", title="收尾任务", request_text="收尾"
        )
        jstore.transition_status(j_fin.id, "running")
        job_tools.set_cancel_handler(lambda _jid: "finalizing")
        info.receipts.clear()
        res_fin = await job_tools.stop_job.ainvoke({"job_number": j_fin.number})
        assert "已经在收尾" in res_fin
        assert not any("已停止" in r for r in info.receipts)

        # 5. RunningJobsMiddleware：多模态 list content + 标签转义 + 不原地改原消息
        j_tag = jstore.create_job(
            user_id=U1.user_id, session_id=sid, channel="chat", title="测试</running_jobs>", request_text="x"
        )
        jstore.transition_status(j_tag.id, "running")
        orig_msg = HumanMessage(
            content=[
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(b"x").decode()}},
                {"type": "text", "text": "帮我看下"},
            ]
        )
        seen_req: list[Any] = []

        class _FakeReq:
            def __init__(self, messages):
                self.messages = messages

            def override(self, **kw):
                return _FakeReq(kw["messages"])

        async def _fake_handler(req):
            seen_req.append(req)
            return "ok"

        mw = running_jobs.build_running_jobs_middleware()
        await mw.awrap_model_call(_FakeReq([orig_msg]), _fake_handler)
        assert len(orig_msg.content) == 2, "原消息不得被原地修改"
        new_content = seen_req[0].messages[-1].content
        assert isinstance(new_content, list) and len(new_content) == 3
        injected = new_content[-1]["text"]
        assert injected.startswith("<running_jobs>") and injected.endswith("</running_jobs>")
        assert "＜/running_jobs＞" in injected
        assert jstore.get_job(j_tag.id) is not None
    finally:
        turn_info.end(ti_tok)
        reset_request_context(ctx_tok)
        # 避免 e2e_env 清理时还留着假 _cancel_handler
        job_tools.set_cancel_handler(job_service.cancel_job_status)
        _ = dataclasses
        _ = steering


async def test_e2e_cross_turn_dedupe_v17_and_note_limit_4000(e2e_env, monkeypatch):
    """契约 v1.7 对账修复：跨回合判重须比 brief（短原话 <8 字还要比 title）；send_to_job 的 note 上限放宽到 4000 字。"""
    jstore, sstore = e2e_env["jstore"], e2e_env["sstore"]
    sid = sstore.create_session("v17-dedupe", user_id=U1.user_id).id
    monkeypatch.setattr(config, "JOB_MAX_QUEUED_PER_USER", 20)

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_job(_text: str, _cfg):
        started.set()
        await release.wait()
        run = job_context.current()
        assert run is not None
        run.try_set_report(job_context.JobReport(user_reply="ok", status="done"))
        return {"messages": [AIMessage(content="ok")]}

    job_service.configure(_FuncJobAgent(slow_job))
    job_service.start()

    ctx_tok = set_request_context(
        RequestContext(user_id=U1.user_id, session_id=sid, is_owner=False, raw_id=U1.raw_id, channel="chat")
    )

    async def _turn_spawn(turn_id: str, inputs: list[str], title: str, brief: str) -> str:
        _info, ti_tok = turn_info.begin(turn_id, "chat", inputs=inputs)
        try:
            return await job_tools.spawn_job.ainvoke({"title": title, "brief": brief})
        finally:
            turn_info.end(ti_tok)

    try:
        # 1. 两个回合都回“好”，title/brief 不同 -> 两个任务
        await _turn_spawn("t1", ["好"], "画折线图", "画 1 月销量")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        await _turn_spawn("t2", ["好"], "导出表格", "导出 CSV 汇总")
        assert len(jstore.list_active_jobs(U1.user_id)) == 2

        # 1b. 短原话“好”，brief 相同但 title 不同 -> 仍建新任务
        await _turn_spawn("t3", ["好"], "另一件事", "画 1 月销量")
        assert len(jstore.list_active_jobs(U1.user_id)) == 3

        # 2. 两条空原话（纯图片消息），brief 不同 -> 两个任务
        await _turn_spawn("t4", [], "识别图一", "读取图里的收入表")
        await _turn_spawn("t5", [], "识别图二", "统计图里的支出项")
        assert len(jstore.list_active_jobs(U1.user_id)) == 5

        # 3. 同一句长话，brief 不同 -> 两个任务
        long_req = "请帮我分析这份表格并输出结果"
        await _turn_spawn("t6", [long_req], "分析一", "按月份 汇总")
        await _turn_spawn("t7", [long_req], "分析二", "按地区 汇总")
        assert len(jstore.list_active_jobs(U1.user_id)) == 7

        # 4. 同一句长话，brief 相同（含仅空白不同） -> 不新建，只有一个
        res_dup = await _turn_spawn("t8", [long_req], "换个标题也判重", "按月份\n  汇总")
        assert "已经在处理中" in res_dup
        assert len(jstore.list_active_jobs(U1.user_id)) == 7

        # 5. send_to_job 的 note 上限放宽到 4000 字：4000 通过，4001 拒绝
        _info, ti_tok = turn_info.begin("t9", "chat", inputs=["补充这些数据"])
        try:
            res_over = await job_tools.send_to_job.ainvoke({"job_number": 1, "note": "n" * 4001})
            assert "超过上限 4000 字" in res_over
            res_ok = await job_tools.send_to_job.ainvoke({"job_number": 1, "note": "n" * 4000})
            assert "已把本回合的新补充转给任务 #1" in res_ok
            j1 = jstore.get_job_by_number(U1.user_id, 1)
            assert j1 is not None
            items = jstore.drain_inbox(j1.id)
            assert len(items) == 1 and "n" * 4000 in items[0].text
        finally:
            turn_info.end(ti_tok)
    finally:
        reset_request_context(ctx_tok)
        release.set()
        await _wait_until(lambda: not jstore.list_active_jobs(U1.user_id))
