"""app.infra.sandbox_types 数据类与有界流式缓冲，以及云端共用代码工具/中间件回归（承接原 smoke_sandbox.py D/K/R/S）。"""

import io
from unittest.mock import MagicMock

from deepagents.backends.protocol import ExecuteResponse, FileDownloadResponse, FileUploadResponse
from deepagents.backends.sandbox import BaseSandbox
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import ToolMessage
from PIL import Image

from app import config
from app.agents.experts import code_agent
from app.infra import modal_sandbox
from app.infra.sandbox_types import (
    OutputsResult,
    RunResult,
    SandboxFile,
    SandboxImage,
    SandboxUnavailable,
    StreamingBuffer,
)
from app.runtime import outbox
from app.tools import code_tools


def _png_bytes(color="green", size=(40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def test_sandbox_dataclasses_defaults():
    err = SandboxUnavailable("down")
    assert isinstance(err, RuntimeError) and str(err) == "down"

    img = SandboxImage(name="a.png", data=b"png")
    f = SandboxFile(name="out.csv", data=b"1,2", size=3)
    out = OutputsResult(images=[img], files=[f])
    assert out.other_files == [] and out.notes == []

    res = RunResult(stdout="ok", stderr="", exit_code=0, timed_out=False, duration=0.5)
    assert res.images == [] and res.other_files == [] and res.work_listing == [] and res.notes == [] and res.files == []


def test_streaming_buffer_no_truncation():
    buf = StreamingBuffer(100)
    buf.feed("hello ")
    buf.feed("world")
    text, truncated = buf.get_result()
    assert text == "hello world"
    assert truncated is False


def test_streaming_buffer_truncates_large_output():
    max_chars = config.SANDBOX_MAX_STDOUT_CHARS
    buf = StreamingBuffer(max_chars)
    for _ in range(50):
        buf.feed("X" * 10000)
    text, truncated = buf.get_result()
    assert truncated is True
    assert len(text) < max_chars + 200
    assert "已省略中间" in text
    assert buf.total_chars == 500000


def test_code_tools_multimodal_outbox_and_error_text():
    """承接原 smoke_sandbox.py K：云端 execute_python_code 图片回传与不可用错误转文本。"""
    png_data = _png_bytes("green", (100, 100))

    class _FakeSandbox:
        def run_python(self, code):
            return RunResult(
                stdout="hi",
                stderr="",
                exit_code=0,
                timed_out=False,
                duration=0.1,
                images=[SandboxImage(name="chart.png", data=png_data)],
            )

    tool = code_tools.build_execute_python_code(lambda: _FakeSandbox(), description="cloud test")
    outbox.begin()
    try:
        res = tool.invoke({"code": "print('hi')"})
        assert isinstance(res, list)
        assert res[0]["type"] == "text"
        assert "Stdout:" in res[0]["text"] and "Stderr:" in res[0]["text"]
        assert "已向用户发送 1 张图片" in res[0]["text"]
        assert res[1]["type"] == "image_url" and "data:image/jpeg;base64," in res[1]["image_url"]["url"]
        assert len(outbox.current()) == 1
        assert "data:image/jpeg;base64," in outbox.current()[0]["image_url"]["url"]

        def _broken():
            raise SandboxUnavailable("down")

        err_tool = code_tools.build_execute_python_code(_broken, description="cloud test")
        err_res = err_tool.invoke({"code": "print(1)"})
        assert isinstance(err_res, str) and "代码执行沙箱不可用" in err_res
    finally:
        outbox.begin()


def test_member_code_agent_assembly_and_routing(monkeypatch):
    """承接原 smoke_sandbox.py R：云端 CodeAgent 装配 7 个文件工具 + execute_python_code，无 delete。"""

    class _MockSandbox(BaseSandbox):
        @property
        def id(self):
            return "mock-sb"

        def execute(self, cmd, *, timeout=None):
            return ExecuteResponse(output="ok\n", exit_code=0)

        def upload_files(self, files):
            return [FileUploadResponse(path=p, error=None) for p, _ in files]

        def download_files(self, paths):
            return [FileDownloadResponse(path=p, content=b"content", error=None) for p in paths]

    monkeypatch.setattr(modal_sandbox, "get_routed_sandbox", lambda: _MockSandbox())
    build = code_agent.build_member_code_agent_runnable(
        llm=FakeListChatModel(responses=["done"]),
        system_prompt=code_agent.CLOUD_CODE_PROMPT,
    )
    assert build.tool_names == {
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "grep",
        "execute",
        "execute_python_code",
    }
    assert "delete" not in build.tool_names
    assert "matplotlib-chart" in code_agent.CLOUD_CODE_PROMPT
    assert "data-analysis" in code_agent.CLOUD_CODE_PROMPT
    assert "你是 CodeAgent" in code_agent.CLOUD_CODE_PROMPT


def test_sandbox_outputs_middleware_multimodal_delivery():
    """承接原 smoke_sandbox.py S：SandboxOutputsMiddleware 拦截 execute 并投递图片，非 execute 透传。"""
    png_data = _png_bytes("red", (20, 20))

    class _FakeOutputsSandbox:
        def __init__(self):
            self.called = False

        def collect_new_outputs(self):
            self.called = True
            return OutputsResult(images=[SandboxImage(name="chart.png", data=png_data)])

    fos = _FakeOutputsSandbox()
    mw = code_agent.SandboxOutputsMiddleware(fos)
    req_execute = MagicMock()
    req_execute.tool_call = {"name": "execute", "args": {"command": "python chart.py"}, "id": "call_1"}

    outbox.begin()
    try:
        res = mw.wrap_tool_call(
            req_execute,
            lambda r: ToolMessage(content="stdout output", tool_call_id="call_1", artifact={"exit_code": 0}),
        )
        assert fos.called is True
        assert len(outbox.current()) == 1
        assert isinstance(res.content, list)
        assert "已向用户发送 1 张图片" in res.content[0]["text"]
        assert res.content[1]["type"] == "image_url"
        assert res.artifact == {"exit_code": 0}

        req_ls = MagicMock()
        req_ls.tool_call = {"name": "ls", "args": {"path": "/work"}, "id": "call_2"}
        fos.called = False
        res_ls = mw.wrap_tool_call(req_ls, lambda r: ToolMessage(content="file.txt", tool_call_id="call_2"))
        assert fos.called is False and res_ls.content == "file.txt"
    finally:
        outbox.begin()
