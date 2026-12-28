"""app/runtime/job_context.py 与 app/tools/job_report_tools.py 单测（原生 pytest，共享道）。"""

import base64
import threading
import time

import pytest
from pydantic import ValidationError

from app import config
from app.infra import job_store
from app.infra.job_store import JobStore
from app.runtime import job_context, outbox
from app.tools import job_report_tools


def _img(raw: bytes) -> dict:
    b64 = base64.b64encode(raw).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = JobStore(str(tmp_path / "jobs.db"), files_dir=str(tmp_path / "files"))
    job_store.set_job_store(store)
    monkeypatch.setattr(config, "JOB_REPORT_MAX_CHARS", 200)
    job = store.create_job(
        user_id="USER0001AAAA",
        session_id="sess-1",
        channel="chat",
        title="测试任务",
        request_text="算一个数",
        now=10.0,
    )
    store.transition_status(job.id, "running", now=11.0)
    outbox.begin()
    yield store, job
    job_store.set_job_store(None)
    store.close()


def test_submit_report_rejects_when_inbox_has_items_then_accepts(env):
    store, job = env
    notices: list[tuple[str, str]] = []
    run = job_context.JobRun(
        job_id=job.id,
        number=job.number,
        user_id=job.user_id,
        session_id=job.session_id,
        channel=job.channel,
        emit_notice=lambda code, text: notices.append((code, text)),
    )
    assert store.add_inbox_item(job.id, "改用中位数", now=12.0).ok

    token = job_context.bind(run)
    try:
        tools = {t.name: t for t in job_report_tools.build_job_report_tools()}
        rejected = tools["submit_report"].invoke({"user_reply": "旧结论", "status": "done"})
        assert "尚未处理的用户补充" in rejected and "改用中位数" in rejected
        assert run.report is None
        assert store.count_unabsorbed_inbox(job.id) == 0
        assert notices == [("inbox_received", f"✅ 任务 #{job.number} 已收到你的补充。")]

        # 截断与字段上限
        accepted = tools["submit_report"].invoke(
            {
                "user_reply": "答" * 500,
                "status": "partial",
                "key_points": [f"k{i}" + "x" * 250 for i in range(15)],
                "unverified": [f"u{i}" + "y" * 250 for i in range(8)],
            }
        )
        assert "已接收" in accepted
        assert run.report is not None
        assert run.report.status == "partial"
        assert len(run.report.user_reply) == 200
        assert len(run.report.key_points) == 10 and all(len(p) == 200 for p in run.report.key_points)
        assert len(run.report.unverified) == 5 and all(len(u) == 200 for u in run.report.unverified)

        # 重复提交不覆盖首份汇报
        dup = tools["submit_report"].invoke({"user_reply": "覆盖尝试", "status": "failed"})
        assert "无需重复提交" in dup
        assert run.report.status == "partial"
    finally:
        job_context.reset(token)


def test_submit_report_outside_context_and_invalid_inputs(env):
    tools = {t.name: t for t in job_report_tools.build_job_report_tools()}
    assert "不在后台任务上下文" in tools["submit_report"].invoke({"user_reply": "hi"})
    assert "不在后台任务上下文" in tools["share_now"].invoke({})

    _store, job = env
    run = job_context.JobRun(
        job_id=job.id, number=job.number, user_id=job.user_id, session_id=job.session_id, channel=job.channel
    )
    token = job_context.bind(run)
    try:
        assert "user_reply 不能为空" in tools["submit_report"].invoke({"user_reply": "   ", "status": "done"})
        with pytest.raises(ValidationError):
            tools["submit_report"].invoke({"user_reply": "hi", "status": "unknown"})
        assert "status 必须" in job_report_tools._submit_report("hi", status="unknown")  # type: ignore[arg-type]
    finally:
        job_context.reset(token)


def test_share_now_incremental_sha256_limit_and_finalizing_guard(env):
    _store, job = env
    published: list[tuple[str, list[dict], list[dict]]] = []

    run_holder: list[job_context.JobRun] = []

    def publish_cb(note: str, images: list[dict], files: list[dict]) -> tuple[bool, int]:
        run = run_holder[0]
        with run.publish_lock:
            img_pairs = [(job_report_tools.image_item_sha256(it), it) for it in images]
            file_pairs = [(job_report_tools.file_item_key(it), it) for it in files]
            new_imgs, new_files = run.filter_unshared(img_pairs, file_pairs)
            if not new_imgs and not new_files:
                return False, 0
            published.append((note, new_imgs, new_files))
            run.mark_shared(
                [job_report_tools.image_item_sha256(it) for it in new_imgs],
                [job_report_tools.file_item_key(it) for it in new_files],
            )
            return True, len(new_imgs) + len(new_files)

    run = job_context.JobRun(
        job_id=job.id,
        number=job.number,
        user_id=job.user_id,
        session_id=job.session_id,
        channel="chat",
        publish_artifacts=publish_cb,
    )
    run_holder.append(run)
    token = job_context.bind(run)
    try:
        tools = {t.name: t for t in job_report_tools.build_job_report_tools()}

        # 空产物不消耗次数
        msg_empty = tools["share_now"].invoke({"note": "空"})
        assert "没有新的可交付" in msg_empty and run.share_count == 0

        # 第一次分享：图 v1 + 文件 v1
        outbox.replace(run.record_image("chart.png", _img(b"png-v1")))
        outbox.push_file({"name": "report.csv", "data": b"a,b\n1,2\n", "mime": "text/csv"})
        msg1 = tools["share_now"].invoke({"note": "初稿"})
        assert "2 个新产物" in msg1 and "1/2" in msg1 and run.share_count == 1
        assert len(published) == 1 and published[0][0] == "初稿"

        # 没有改动再调：不消耗次数
        msg_dup = tools["share_now"].invoke({"note": "重复"})
        assert "没有新的可交付" in msg_dup and run.share_count == 1

        # 同名图/文件改内容后再分享（第 2 次）
        outbox.replace(run.record_image("chart.png", _img(b"png-v2")))
        outbox.push_file({"name": "report.csv", "data": b"a,b\n1,9\n", "mime": "text/csv"})
        msg2 = tools["share_now"].invoke({"note": "修订版"})
        assert "2 个新产物" in msg2 and "2/2" in msg2 and run.share_count == 2
        assert published[1][0] == "修订版"

        # 超出 2 次上限
        outbox.push_file({"name": "extra.txt", "data": b"more", "mime": "text/plain"})
        msg3 = tools["share_now"].invoke({"note": "第三次"})
        assert "已达到中途分享上限" in msg3 and len(published) == 2

        # entering finalizing 之后拒绝
        run2 = job_context.JobRun(
            job_id=job.id, number=job.number, user_id=job.user_id, session_id=job.session_id, channel="chat"
        )
        assert run2.enter_finalizing() is True
        assert run2.enter_finalizing() is False
        t2 = job_context.bind(run2)
        try:
            assert "正在收尾" in tools["share_now"].invoke({})
        finally:
            job_context.reset(t2)
    finally:
        job_context.reset(token)


def test_wait_inflight_shares_does_not_hang():
    run = job_context.JobRun(
        job_id="job_111122223333", number=1, user_id="USER0001AAAA", session_id="s1", channel="chat"
    )
    assert run.try_begin_share() is None
    assert run.has_inflight_shares() is True

    def finish():
        time.sleep(0.05)
        run.end_share(consumed=True)

    th = threading.Thread(target=finish)
    th.start()
    try:
        assert run.wait_inflight_shares(2.0) is True
        assert run.has_inflight_shares() is False
        assert run.share_count == 1
        assert run.enter_finalizing() is True
        assert run.try_begin_share() == "finalizing"
    finally:
        th.join(2.0)
