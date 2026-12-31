"""S1-8：spawn_job 上传文件核对（在途等待、中途新文件拒一次、steering 游标、/reset 与代次校验）与提示词断言。"""

import asyncio
import types
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app import config
from app.agents import prompts
from app.infra import checkpointer, job_store, modal_sandbox, session_store
from app.infra.job_store import JobStore
from app.infra.session_store import SessionStore
from app.runtime import steering, turn_info
from app.services import chat_round, chat_state, file_staging, job_service
from app.tools import job_tools
from app.utils.context import RequestContext, reset_request_context, set_request_context
from app.utils.identity import resolve_platform_user

U1 = resolve_platform_user("OID0001S18")


class _NoopJobAgent:
    async def ainvoke(self, inp, cfg):
        return {"messages": [AIMessage(content="ok")]}


def _emit_upload(
    sstore: SessionStore,
    sid: str,
    name: str,
    path: str,
    *,
    gen: str = "gen-1",
    size: int = 123,
) -> int:
    seq = sstore.emit_event(
        sid,
        session_store.EVENT_FILE_UPLOADED,
        {"name": name, "path": path, "size": size, "role": "member", "gen": gen},
    )
    assert seq is not None
    return seq


def _emit_user(sstore: SessionStore, sid: str, text: str) -> int:
    seq = sstore.emit_event(sid, "user_message", {"text": text, "has_image": False})
    assert seq is not None
    return seq


@pytest.fixture
async def upload_env(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "DEPLOY_MODE", "cloud")
    monkeypatch.setattr(config, "SCHEDULER_ENABLED", False)
    monkeypatch.setattr(config, "STEERING_ENABLED", False)
    monkeypatch.setattr(config, "JOB_MAX_RUNNING_PER_USER", 3)
    monkeypatch.setattr(config, "JOB_MAX_QUEUED_PER_USER", 10)
    monkeypatch.setattr(config, "JOB_DAILY_MINUTES_PER_MEMBER", 0)
    monkeypatch.setattr(config, "QQ_FILE_ENABLED", True)
    monkeypatch.setattr(config, "QQ_FILE_DOWNLOAD_TIMEOUT_SECONDS", 5)

    jstore = JobStore(str(tmp_path / "jobs.db"), files_dir=str(tmp_path / "job_files"))
    sstore = SessionStore(str(tmp_path / "sessions.db"))
    job_store.set_job_store(jstore)
    session_store.set_store(sstore)

    file_staging.reset_runtime_state()
    job_service.reset_for_tests()
    job_service.configure(_NoopJobAgent())
    job_service.start()

    gen_holder: dict[str, Any] = {"value": "gen-1", "error": None}

    def _fake_gen(_u: str, _s: str, *, check_remote: bool = True) -> str | None:
        if gen_holder["error"] is not None:
            raise gen_holder["error"]
        return gen_holder["value"]

    monkeypatch.setattr(modal_sandbox, "session_sandbox_generation", _fake_gen)
    monkeypatch.setattr(modal_sandbox, "pin_session", lambda _u, _s: lambda: None)
    monkeypatch.setattr(modal_sandbox, "rotate_session_outputs", lambda *a, **k: True)

    sid = sstore.create_session("upload-checks", user_id=U1.user_id).id
    ctx_tok = set_request_context(
        RequestContext(user_id=U1.user_id, session_id=sid, is_owner=False, raw_id=U1.raw_id, channel="chat")
    )
    try:
        yield {
            "jstore": jstore,
            "sstore": sstore,
            "sid": sid,
            "gen": gen_holder,
            "tmp_path": tmp_path,
        }
    finally:
        reset_request_context(ctx_tok)
        await job_service.shutdown()
        job_service.reset_for_tests()
        file_staging.reset_runtime_state()
        job_store.set_job_store(None)
        session_store.set_store(None)
        jstore.close()
        sstore.close()


async def test_mid_turn_upload_rejected_once_then_allowed(upload_env):
    jstore, sstore, sid = upload_env["jstore"], upload_env["sstore"], upload_env["sid"]
    user_seq = _emit_user(sstore, sid, "转成 Markdown")
    new_path = "/work/uploads/new_22222222.pdf"
    _emit_upload(sstore, sid, "new.pdf", new_path, gen="gen-1")

    info, ti_tok = turn_info.begin("t-mid", "chat", inputs=["转成 Markdown"], last_user_seq=user_seq)
    try:
        res1 = await job_tools.spawn_job.ainvoke({"title": "转换文档", "brief": "转成 md"})
        assert res1 == (
            f"本回合进行中用户又上传了 new.pdf（{new_path}）。要处理的是它，就用这个路径重新派活；不是就原样再派一次。"
        )
        assert info.receipts == []
        assert jstore.list_session_jobs(sid) == []

        # 原样再派一次 -> 放行
        res2 = await job_tools.spawn_job.ainvoke({"title": "转换文档", "brief": "转成 md"})
        assert "已创建后台任务 #1" in res2
        assert len(jstore.list_session_jobs(sid)) == 1
    finally:
        turn_info.end(ti_tok)


async def test_mid_turn_upload_with_path_in_brief_passes_immediately(upload_env):
    jstore, sstore, sid = upload_env["jstore"], upload_env["sstore"], upload_env["sid"]
    user_seq = _emit_user(sstore, sid, "转成 Markdown")
    new_path = "/work/uploads/report_33333333.pdf"
    _emit_upload(sstore, sid, "report.pdf", new_path, gen="gen-1")

    info, ti_tok = turn_info.begin("t-with-path", "chat", inputs=["转成 Markdown"], last_user_seq=user_seq)
    try:
        res = await job_tools.spawn_job.ainvoke({"title": "转换报告", "brief": f"请处理 {new_path}，转为 md。"})
        assert "已创建后台任务 #1" in res
        assert len(jstore.list_session_jobs(sid)) == 1
        assert len(info.receipts) == 1
    finally:
        turn_info.end(ti_tok)


async def test_mid_turn_upload_stale_gen_ignored_for_new_file_warning(upload_env):
    jstore, sstore, sid, gen = upload_env["jstore"], upload_env["sstore"], upload_env["sid"], upload_env["gen"]
    gen["value"] = "gen-2"
    user_seq = _emit_user(sstore, sid, "做个统计")
    _emit_upload(sstore, sid, "dead.pdf", "/work/uploads/dead_11111111.pdf", gen="gen-1")

    _info, ti_tok = turn_info.begin("t-stale-mid", "chat", inputs=["做个统计"], last_user_seq=user_seq)
    try:
        res = await job_tools.spawn_job.ainvoke({"title": "统计", "brief": "汇总数据"})
        assert "已创建后台任务 #1" in res
        assert len(jstore.list_session_jobs(sid)) == 1
    finally:
        turn_info.end(ti_tok)


async def test_spawn_job_waits_for_inflight_download(upload_env):
    jstore, sstore, sid = upload_env["jstore"], upload_env["sstore"], upload_env["sid"]
    user_seq = _emit_user(sstore, sid, "转成 Markdown")
    late_path = "/work/uploads/late_44444444.pdf"

    file_staging._register(U1.user_id)
    info, ti_tok = turn_info.begin("t-wait", "chat", inputs=["转成 Markdown"], last_user_seq=user_seq)
    try:
        task = asyncio.create_task(job_tools.spawn_job.ainvoke({"title": "转文件", "brief": "转换"}))
        await asyncio.sleep(0.05)
        assert not task.done(), "有在途下载时 spawn_job 必须先等待落地"

        _emit_upload(sstore, sid, "late.pdf", late_path, gen="gen-1")
        file_staging._unregister(U1.user_id)

        res = await asyncio.wait_for(task, timeout=2.0)
        assert res == (
            f"本回合进行中用户又上传了 late.pdf（{late_path}）。要处理的是它，就用这个路径重新派活；不是就原样再派一次。"
        )
        assert info.receipts == []
        assert jstore.list_session_jobs(sid) == []
    finally:
        file_staging.reset_runtime_state()
        turn_info.end(ti_tok)


async def test_steering_merged_upload_no_longer_rejected(upload_env):
    jstore, sstore, sid = upload_env["jstore"], upload_env["sstore"], upload_env["sid"]
    seq1 = _emit_user(sstore, sid, "转成 Markdown")
    file_path = "/work/uploads/merged_55555555.pdf"
    _emit_upload(sstore, sid, "merged.pdf", file_path, gen="gen-1")

    seen_enrich: list[int] = []

    async def _enrich(msgs, ev):
        seen_enrich.append(ev.seq)
        return msgs

    steer, st_tok = steering.begin(sid, sstore, initial_seq=seq1, enrich=_enrich)
    _info, ti_tok = turn_info.begin("t-steer", "chat", inputs=["转成 Markdown"], last_user_seq=seq1)
    try:
        # 并入前：steer.consumed_seq=seq1 < file_seq -> 拒一次
        res_before = await job_tools.spawn_job.ainvoke({"title": "任务一", "brief": "先不提路径"})
        assert file_path in res_before
        assert jstore.list_session_jobs(sid) == []

        # 模拟用户在 file 落地之后发了第二条消息并被 steering 并入（其清单已包含该文件）
        seq2 = _emit_user(sstore, sid, "补充说明")
        pulled = await steering.pull_pending(steer)
        assert len(pulled) == 1 and seen_enrich == [seq2] and steer.consumed_seq == seq2

        # 即使清空 warned_upload_paths，也因为 consumed_seq >= file_seq 而不再拒
        turn_info.current().warned_upload_paths.clear()  # type: ignore[union-attr]
        res_after = await job_tools.spawn_job.ainvoke({"title": "任务二", "brief": "按补充做"})
        assert "已创建后台任务 #1" in res_after
        assert len(jstore.list_session_jobs(sid)) == 1

        # 并入之后又上传的新文件（seq > seq2）仍应拒一次
        later_path = "/work/uploads/after_66666666.pdf"
        _emit_upload(sstore, sid, "after.pdf", later_path, gen="gen-1")
        res_later = await job_tools.spawn_job.ainvoke({"title": "任务三", "brief": "另一件事"})
        assert later_path in res_later
    finally:
        turn_info.end(ti_tok)
        steering.end(st_tok)


async def test_brief_path_checks_reset_gen_and_unknown_gen(upload_env):
    jstore, sstore, sid, gen = upload_env["jstore"], upload_env["sstore"], upload_env["sid"], upload_env["gen"]
    _emit_upload(sstore, sid, "old.pdf", "/work/uploads/old_11111111.pdf", gen="gen-1")
    sstore.emit_event(sid, "session_reset", {})
    _emit_upload(sstore, sid, "stale.pdf", "/work/uploads/stale_22222222.pdf", gen="gen-old")
    _emit_upload(sstore, sid, "ok.pdf", "/work/uploads/ok_33333333.pdf", gen="gen-cur")
    user_seq = _emit_user(sstore, sid, "处理文件")

    gen["value"] = "gen-cur"
    info, ti_tok = turn_info.begin("t-path", "chat", inputs=["处理文件"], last_user_seq=user_seq)
    try:
        # /reset 之前的路径（且后面紧跟中文）-> 拒、报原始文件名且不加回执
        res_old = await job_tools.spawn_job.ainvoke(
            {"title": "旧文件", "brief": "把/work/uploads/old_11111111.pdf转成 Markdown"}
        )
        assert res_old == "old.pdf 已经不在云端工作区，请让用户重新发一次，不要换别的文件顶替。"
        assert info.receipts == []

        # 从未上传过的路径 -> 不拦
        res_ghost = await job_tools.spawn_job.ainvoke(
            {"title": "不存在", "brief": "处理 /work/uploads/ghost_99999999.pdf。"}
        )
        assert "已创建后台任务 #1" in res_ghost

        # 通配符路径 *.csv -> 不拦
        res_glob = await job_tools.spawn_job.ainvoke({"title": "通配符", "brief": "汇总 /work/uploads/*.csv"})
        assert "已创建后台任务 #2" in res_glob

        # 代次不符 -> 拒、报原始文件名且不加回执
        receipts_before_stale = len(info.receipts)
        res_stale = await job_tools.spawn_job.ainvoke(
            {"title": "旧代次", "brief": "处理 /work/uploads/stale_22222222.pdf"}
        )
        assert res_stale == "stale.pdf 已经不在云端工作区，请让用户重新发一次，不要换别的文件顶替。"
        assert len(info.receipts) == receipts_before_stale

        # 路径后紧跟中文（有效文件）-> 放行
        res_cjk = await job_tools.spawn_job.ainvoke(
            {"title": "紧跟中文", "brief": "把/work/uploads/ok_33333333.pdf转成 Markdown"}
        )
        assert "已创建后台任务 #3" in res_cjk

        # 查不到当前代次（返回 None）时，只按“上次 /reset 之后上传过”判断 -> stale_22222222.pdf 放行，old 仍拒
        gen["value"] = None
        res_none = await job_tools.spawn_job.ainvoke(
            {"title": "代次未知", "brief": "处理 /work/uploads/stale_22222222.pdf"}
        )
        assert "已创建后台任务 #4" in res_none

        res_none_old = await job_tools.spawn_job.ainvoke(
            {"title": "代次未知但旧", "brief": "把/work/uploads/old_11111111.pdf转成文本"}
        )
        assert res_none_old == "old.pdf 已经不在云端工作区，请让用户重新发一次，不要换别的文件顶替。"

        # 查询代次抛异常时同样视为查不到 -> 放行
        gen["error"] = RuntimeError("probe failed")
        res_err = await job_tools.spawn_job.ainvoke(
            {"title": "代次报错", "brief": "处理 /work/uploads/ok_33333333.pdf"}
        )
        assert "已创建后台任务 #5" in res_err

        # 仅提到目录名 /work/uploads/ 不误拒
        gen["error"] = None
        gen["value"] = "gen-cur"
        res_dir = await job_tools.spawn_job.ainvoke({"title": "看目录", "brief": "检查 /work/uploads/ 里有什么"})
        assert "已创建后台任务 #6" in res_dir
        assert len(jstore.list_session_jobs(sid)) == 6
    finally:
        turn_info.end(ti_tok)


async def test_wake_sets_last_user_seq_without_steering(upload_env, monkeypatch):
    """没开插话时，chat_round.wake 应把当前 user_message 的 seq 写入 turn_info.last_user_seq。"""
    sstore, sid = upload_env["sstore"], upload_env["sid"]
    monkeypatch.setattr(config, "STEERING_ENABLED", False)
    monkeypatch.setattr(
        chat_round.injector,
        "build_initial_messages",
        lambda q, user_id=None, **kw: [HumanMessage(content=q, name="user")],
    )

    async def _noop_extract(*_a, **_k):
        return None

    monkeypatch.setattr(chat_round, "_run_memory_extract", _noop_extract)
    seen_seqs: list[int] = []

    class _FakeAgent:
        async def aget_state(self, _cfg):
            return types.SimpleNamespace(values={"messages": [AIMessage(content="ok")]}, next=(), tasks=())

        async def ainvoke(self, _inp, _cfg):
            cur = turn_info.current()
            assert cur is not None
            seen_seqs.append(cur.last_user_seq)
            return {"messages": [AIMessage(content="ok")]}

    saver = await checkpointer.open_checkpointer(str(upload_env["tmp_path"] / "cp.db"))
    old_cp = chat_state._checkpointer
    old_agents = dict(chat_state._agents)
    chat_state._checkpointer = saver
    chat_state._agents = {"owner": _FakeAgent(), "member": _FakeAgent()}
    try:
        seq = _emit_user(sstore, sid, "你好")
        await chat_round.wake(sid)
        assert seen_seqs == [seq]
    finally:
        chat_state._checkpointer = old_cp
        chat_state._agents = old_agents
        await checkpointer.close_checkpointer(saver)


async def test_shutdown_clears_pending_files_waiter(upload_env):
    assert job_tools._pending_files_waiter is file_staging.wait_for_pending
    await job_service.shutdown()
    assert job_tools._pending_files_waiter is None


def test_s18_prompt_updates():
    assert "同名文件以前处理过也一样，重新发来就按这次的要求处理。" in file_staging._MEMBER_RULES
    code_prompt = prompts.CLOUD_MAIN_AGENT_PROMPT_CODE
    assert "它看不到图片和长期记忆" not in code_prompt
    assert "它看不到聊天里发的图片和长期记忆" in code_prompt
    assert "用户以文件方式上传的图片它能直接打开看，brief 只写要什么结果，不要指定 OCR 工具或安装步骤。" in code_prompt
    assert (
        "本条消息没有 <uploaded_files> 清单、又看不出用户指哪个文件时，问一句（和文字一起发的文件可能晚几秒到），"
        "不要从更早的历史里挑一个顶替。沙箱里的文件你读不到，要看内容就派给任务。"
    ) in code_prompt
