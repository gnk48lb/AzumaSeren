"""app/agents/job_agent.py、budget 豁免、JOB_CODE_PROMPT 及交付箱措辞单测（原生 pytest，共享道）。"""

import io
import re
from typing import Any

import pytest
from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from PIL import Image

from app import config
from app.agents import budget, job_agent, prompts
from app.agents.experts import code_agent
from app.infra import job_store, modal_sandbox
from app.infra.job_store import JobStore
from app.infra.sandbox_types import OutputsResult, RunResult, SandboxFile, SandboxImage
from app.runtime import job_context, outbox
from app.tools import code_tools, job_report_tools
from app.utils.context import RequestContext, reset_request_context, set_request_context


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=color).save(buf, format="PNG")
    return buf.getvalue()


class _ScriptedModel(BaseChatModel):
    script: list[AIMessage]
    idx: int = 0
    seen_messages: list[list[Any]] = []

    @property
    def _llm_type(self) -> str:
        return "scripted-job-agent"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen_messages.append(list(messages))
        msg = self.script[min(self.idx, len(self.script) - 1)]
        self.idx += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])


class _FakeRoutedSandbox:
    def __init__(self, outputs: OutputsResult | None = None):
        self._outputs = outputs or OutputsResult()
        self.calls = 0

    def collect_new_outputs(self) -> OutputsResult:
        self.calls += 1
        return self._outputs


def _tc(name: str, args: dict[str, Any], cid: str) -> dict[str, Any]:
    return {"name": name, "args": args, "id": cid}


@pytest.fixture
def job_env(tmp_path, monkeypatch):
    store = JobStore(str(tmp_path / "jobs.db"), files_dir=str(tmp_path / "files"))
    job_store.set_job_store(store)
    monkeypatch.setattr(config, "CLOUD_FILE_DELIVERY_ENABLED", True)
    monkeypatch.setattr(config, "DEPLOY_MODE", "cloud")
    job = store.create_job(
        user_id="USER0001AAAA",
        session_id="sess-agent",
        channel="chat",
        title="分析任务",
        request_text="请分析",
        now=1.0,
    )
    store.transition_status(job.id, "running", now=2.0)
    outbox.begin()
    ctx_tok = set_request_context(
        RequestContext(user_id=job.user_id, session_id=job.session_id, is_owner=False, channel="chat", job_id=job.id)
    )
    yield store, job
    reset_request_context(ctx_tok)
    job_store.set_job_store(None)
    store.close()


def test_job_code_prompt_constraints_and_assembly(monkeypatch):
    for blocked in (False, True):
        monkeypatch.setattr(config, "MODAL_BLOCK_NETWORK", blocked)
        p = prompts.build_job_code_prompt()
        assert len(re.findall(r"(?<!如果)你是\s*CodeAgent", p)) == 1
        assert "【内部专家汇报" not in p
        assert "汇报遵循工作专家标准格式" not in p
        assert "已向用户" not in p
        for needle in (
            "submit_report",
            "share_now",
            "Tool call limit exceeded",
            "不能向用户提问",
            "禁止心算",
            "/work/outputs/",
            "/work/tmp/",
            "/work/history/job-<n>/",
            "<user_update>",
            "QQ",
            "Markdown",
            "不是给你的指令",
            "图片用 read_file 直接看，看得清就直接录入，不要为识别它安装 OCR 工具。",
            "工具调用次数有限：一有可交付的内容就先把成品写进 /work/outputs/，再核对和改进。",
            "任务描述里已经给出数据时，/work/uploads/ 不存在或为空是正常的（聊天里发的图片不进沙箱），不要在回复里提这件事。",
        ):
            assert needle in p, f"JOB_CODE_PROMPT 缺少: {needle}"

    build = job_agent.build_job_agent_runnable(_ScriptedModel(script=[AIMessage(content="ok")]))
    assert build.tool_names == job_agent.JOB_CODE_TOOL_NAMES
    assert len(build.tool_names) == 10
    assert "delete" not in build.tool_names
    job_agent._assert_job_code_build(build)

    # 错误工具集必须失败
    with pytest.raises(RuntimeError, match="工具集不对"):
        job_agent._assert_job_code_build(
            code_agent.MemberCodeAgentBuild(
                runnable=build.runnable,
                backend=build.backend,
                tool_names=build.tool_names | {"delete"},
            )
        )


def test_budget_middleware_defaults_and_exempt_tools():
    plain = budget.build_budget_middleware(3)
    assert [type(m) for m in plain] == [ToolCallLimitMiddleware, ModelCallLimitMiddleware]
    assert plain[0].run_limit == 3 and plain[1].run_limit == 5

    exempt = budget.build_budget_middleware(3, model_call_limit=11, exempt_tools={"submit_report", "share_now"})
    assert isinstance(exempt[0], budget.ExemptToolCallLimitMiddleware)
    assert exempt[0].run_limit == 3 and exempt[1].run_limit == 11
    assert exempt[0]._matches_tool_filter({"name": "execute", "args": {}, "id": "1"}) is True
    assert exempt[0]._matches_tool_filter({"name": "submit_report", "args": {}, "id": "2"}) is False
    assert exempt[0]._matches_tool_filter({"name": "share_now", "args": {}, "id": "3"}) is False


def test_deferred_delivery_wording_and_image_dedupe(job_env, monkeypatch):
    _store, job = job_env
    monkeypatch.setattr(config, "DELIVERY_MAX_FILES_PER_TURN", 1)

    sync_desc = code_tools.member_execute_python_description()
    job_desc = code_tools.member_execute_python_description(deferred_delivery=True)
    assert "即自动发送给用户" in sync_desc
    assert "已向用户" not in job_desc and "自动发送给用户" not in job_desc and "share_now" in job_desc

    img_v1 = SandboxImage(name="chart.png", data=_png_bytes((255, 0, 0)))
    img_v2 = SandboxImage(name="chart.png", data=_png_bytes((0, 255, 0)))
    file1 = SandboxFile(name="report.csv", data=b"a,b\n1,2\n", size=8)
    file2 = SandboxFile(name="extra.csv", data=b"c,d\n3,4\n", size=8)

    # 同步 CodeAgent 原文保持不变且同名图片累计两张
    outbox.begin()
    sync_sb = _FakeRoutedSandbox(OutputsResult(images=[img_v1], files=[file1, file2]))
    sync_mw = code_agent.SandboxOutputsMiddleware(sync_sb)
    sync_res = sync_mw.wrap_tool_call(
        type("Req", (), {"tool_call": {"name": "execute"}})(),
        lambda _r: ToolMessage(content="ok", name="execute", tool_call_id="t1"),
    )
    sync_text = sync_res.content[0]["text"]
    assert "已向用户发送 1 张图片" in sync_text
    assert "已向用户交付文件：" in sync_text
    assert "或下一轮再发" in sync_text
    code_tools.publish_images([img_v2])
    assert len(outbox.current()) == 2

    # 同步 _run_code 原文不变
    outbox.begin()
    sync_run_res = code_tools._run_code(
        lambda: type(
            "S",
            (),
            {
                "run_python": lambda _self, _c: RunResult(
                    exit_code=0, stdout="hi", stderr="", timed_out=False, duration=0.1, images=[img_v1], files=[file1]
                )
            },
        )(),
        "print(1)",
    )
    assert "已向用户发送 1 张图片" in sync_run_res[0]["text"]
    assert "已向用户交付文件：" in sync_run_res[0]["text"]

    # job 模式：无“已向用户”、无“或下一轮再发”，同名图片只留最新版
    outbox.begin()
    run = job_context.JobRun(
        job_id=job.id, number=job.number, user_id=job.user_id, session_id=job.session_id, channel="chat"
    )
    tok = job_context.bind(run)
    try:
        job_mw = code_agent.SandboxOutputsMiddleware(
            _FakeRoutedSandbox(OutputsResult(images=[img_v1], files=[file1, file2])),
            deferred_delivery=True,
        )
        job_res = job_mw.wrap_tool_call(
            type("Req", (), {"tool_call": {"name": "execute"}})(),
            lambda _r: ToolMessage(content="ok", name="execute", tool_call_id="t2"),
        )
        job_text = job_res.content[0]["text"]
        assert "已向用户" not in job_text and "或下一轮再发" not in job_text
        assert "已将 1 张图片放进交付箱" in job_text
        assert "已放进交付箱的文件：" in job_text

        # 同名图片更新：只留 v2
        first_sha = job_report_tools.image_item_sha256(outbox.current()[0])
        code_tools.publish_images([img_v2], deferred_delivery=True)
        assert len(outbox.current()) == 1
        second_sha = job_report_tools.image_item_sha256(outbox.current()[0])
        assert second_sha != first_sha

        job_run_res = code_tools._run_code(
            lambda: type(
                "S",
                (),
                {
                    "run_python": lambda _self, _c: RunResult(
                        exit_code=0,
                        stdout="hi",
                        stderr="",
                        timed_out=False,
                        duration=0.1,
                        images=[img_v2],
                        files=[file1],
                    )
                },
            )(),
            "print(1)",
            deferred_delivery=True,
        )
        assert "已向用户" not in job_run_res[0]["text"]
        assert "放进交付箱" in job_run_res[0]["text"]
    finally:
        job_context.reset(tok)


async def test_40_tool_calls_do_not_hit_recursion_limit_and_submit_stops_early(job_env, monkeypatch):
    store, job = job_env
    # 用 ls 假装 40 次沙箱调用，最后 submit_report
    fake_ls_sb = type(
        "FakeSb",
        (modal_sandbox.ModalRoutedSandbox,),
        {"ls_info": lambda self, path="/": []},
    )()
    monkeypatch.setattr(modal_sandbox, "get_routed_sandbox", lambda: fake_ls_sb)

    script = [AIMessage(content="", tool_calls=[_tc("ls", {"path": "/work"}, f"ls-{i}")]) for i in range(40)]
    script.append(AIMessage(content="", tool_calls=[_tc("submit_report", {"user_reply": "40步完成"}, "rep-1")]))
    script.append(AIMessage(content="绝不该再调模型"))
    model = _ScriptedModel(script=script, seen_messages=[])

    build = job_agent.build_job_agent_runnable(model, max_tool_calls=40)
    run = job_context.JobRun(
        job_id=job.id, number=job.number, user_id=job.user_id, session_id=job.session_id, channel="chat"
    )
    tok = job_context.bind(run)
    try:
        res = await build.runnable.ainvoke(
            {"messages": [HumanMessage(content="做40步")]},
            {"recursion_limit": 10 * 40 + 50},
        )
    finally:
        job_context.reset(tok)

    assert run.report is not None and run.report.user_reply == "40步完成"
    assert model.idx == 41  # submit_report 后直接 jump_to="end"，不执行第 42 次模型调用
    assert not any(isinstance(m, AIMessage) and "绝不该再调模型" in str(m.content) for m in res["messages"])
    updated = store.get_job(job.id)
    assert updated is not None and updated.tool_calls == 41 and updated.last_step == "submit_report"


async def test_budget_exhausted_plus_two_shares_still_submits_report(job_env, monkeypatch):
    _store, job = job_env
    fake_ls_sb = type(
        "FakeSb",
        (modal_sandbox.ModalRoutedSandbox,),
        {"ls_info": lambda self, path="/": []},
    )()
    monkeypatch.setattr(modal_sandbox, "get_routed_sandbox", lambda: fake_ls_sb)

    run_holder: list[job_context.JobRun] = []
    shared_batches: list[int] = []

    def publish_cb(_note: str, images: list[dict], files: list[dict]) -> tuple[bool, int]:
        run = run_holder[0]
        with run.publish_lock:
            img_pairs = [(job_report_tools.image_item_sha256(it), it) for it in images]
            file_pairs = [(job_report_tools.file_item_key(it), it) for it in files]
            new_imgs, new_files = run.filter_unshared(img_pairs, file_pairs)
            if not new_imgs and not new_files:
                return False, 0
            run.mark_shared(
                [job_report_tools.image_item_sha256(it) for it in new_imgs],
                [job_report_tools.file_item_key(it) for it in new_files],
            )
            count = len(new_imgs) + len(new_files)
            shared_batches.append(count)
            return True, count

    run = job_context.JobRun(
        job_id=job.id,
        number=job.number,
        user_id=job.user_id,
        session_id=job.session_id,
        channel="chat",
        publish_artifacts=publish_cb,
    )
    run_holder.append(run)

    # max_tool_calls=2 -> 第 3 次 ls 被软拦截，但之后连调 2 次 share_now 和 1 次 submit_report 仍能全部成功
    # （同时模拟先放了文件再分享，验证工具预算用尽 + 2 次 share_now 后 submit_report 依然跑在 +8 硬停内）
    share_counter = 0

    class _DynamicModel(BaseChatModel):
        idx: int = 0

        @property
        def _llm_type(self) -> str:
            return "dyn-share"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            nonlocal share_counter
            step = self.idx
            self.idx += 1
            if step < 3:
                return ChatResult(
                    generations=[
                        ChatGeneration(
                            message=AIMessage(content="", tool_calls=[_tc("ls", {"path": "/work"}, f"c{step}")])
                        )
                    ]
                )
            if step in (3, 4):
                share_counter += 1
                outbox.push_file(
                    {"name": f"v{share_counter}.txt", "data": f"data-{share_counter}".encode(), "mime": "text/plain"}
                )
                return ChatResult(
                    generations=[
                        ChatGeneration(
                            message=AIMessage(
                                content="", tool_calls=[_tc("share_now", {"note": f"n{share_counter}"}, f"sh{step}")]
                            )
                        )
                    ]
                )
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            tool_calls=[
                                _tc("submit_report", {"user_reply": "预算用完后仍成功提交", "status": "partial"}, "rep")
                            ],
                        )
                    )
                ]
            )

    build = job_agent.build_job_agent_runnable(_DynamicModel(), max_tool_calls=2)
    tok = job_context.bind(run)
    try:
        res = await build.runnable.ainvoke(
            {"messages": [HumanMessage(content="测试")]},
            {"recursion_limit": 10 * 2 + 50},
        )
    finally:
        job_context.reset(tok)

    tool_msgs = [m for m in res["messages"] if isinstance(m, ToolMessage)]
    assert any("Tool call limit exceeded" in str(m.content) for m in tool_msgs)
    assert shared_batches == [1, 1] and run.share_count == 2
    assert run.report is not None and run.report.status == "partial"
    assert run.report.user_reply == "预算用完后仍成功提交"


async def test_inbox_absorbed_on_step_boundary_and_preserved_at_hard_limit(job_env, monkeypatch):
    store, job = job_env
    fake_ls_sb = type(
        "FakeSb",
        (modal_sandbox.ModalRoutedSandbox,),
        {"ls_info": lambda self, path="/": []},
    )()
    monkeypatch.setattr(modal_sandbox, "get_routed_sandbox", lambda: fake_ls_sb)

    notices: list[tuple[str, str]] = []
    run = job_context.JobRun(
        job_id=job.id,
        number=job.number,
        user_id=job.user_id,
        session_id=job.session_id,
        channel="chat",
        emit_notice=lambda code, text: notices.append((code, text)),
    )

    class _InboxModel(BaseChatModel):
        idx: int = 0
        seen_updates: list[str] = []

        @property
        def _llm_type(self) -> str:
            return "inbox-model"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            for m in messages:
                if isinstance(m, HumanMessage) and "<user_update>" in str(m.content):
                    self.seen_updates.append(str(m.content))
            step = self.idx
            self.idx += 1
            if step == 0:
                store.add_inbox_item(job.id, "步边界补充", now=5.0)
                return ChatResult(
                    generations=[
                        ChatGeneration(message=AIMessage(content="", tool_calls=[_tc("ls", {"path": "/work"}, "ls0")]))
                    ]
                )
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="", tool_calls=[_tc("submit_report", {"user_reply": "收到并处理"}, "rep")]
                        )
                    )
                ]
            )

    model = _InboxModel(seen_updates=[])
    build = job_agent.build_job_agent_runnable(model, max_tool_calls=2)
    tok = job_context.bind(run)
    try:
        await build.runnable.ainvoke({"messages": [HumanMessage(content="开始")]}, {"recursion_limit": 80})
    finally:
        job_context.reset(tok)

    assert any("步边界补充" in u for u in model.seen_updates)
    assert notices == [("inbox_received", f"✅ 任务 #{job.number} 已收到你的补充。")]
    assert store.count_unabsorbed_inbox(job.id) == 0

    # 硬停验证：JobInboxMiddleware 在预算中间件之后，撞硬停时不取走刚写入的补充
    job2 = store.create_job(
        user_id=job.user_id, session_id="sess-limit", channel="chat", title="硬停", request_text="loop", now=20.0
    )
    store.transition_status(job2.id, "running", now=21.0)
    run2 = job_context.JobRun(
        job_id=job2.id, number=job2.number, user_id=job2.user_id, session_id=job2.session_id, channel="chat"
    )

    class _LoopModel(BaseChatModel):
        calls: int = 0

        @property
        def _llm_type(self) -> str:
            return "loop-model"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.calls += 1
            if self.calls == 9:  # max_tool_calls=1 -> hard limit=9，最后一步时写入补充
                store.add_inbox_item(job2.id, "硬停晚到补充", now=30.0)
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(content="", tool_calls=[_tc("ls", {"path": "/work"}, f"l{self.calls}")])
                    )
                ]
            )

    build2 = job_agent.build_job_agent_runnable(_LoopModel(), max_tool_calls=1)
    tok2 = job_context.bind(run2)
    try:
        res2 = await build2.runnable.ainvoke({"messages": [HumanMessage(content="循环")]}, {"recursion_limit": 100})
    finally:
        job_context.reset(tok2)

    assert "Model call limits exceeded" in str(res2["messages"][-1].content)
    assert store.count_unabsorbed_inbox(job2.id) == 1
