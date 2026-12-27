"""
tests/smoke_orchestrator.py

编排层装配离线冒烟测试（cloud 唯一形态）：用真实的 prompt / 工具 / 专家规格装配主图与定时任务图。
  A subagents 顺序（task 工具向 LLM 展示的顺序）
  B 各声明式专家的工具名顺序 / skills 与规格表一致
  C 生产模型(ChatAnthropic)解析到的 HarnessProfile 仍排除 write_file/edit_file/delete/execute，并禁用内置 general-purpose
  D 主管直接挂载 get_current_time + 两个会话回溯工具；各声明式专家挂载[软停止, 硬停止]预算中间件且数值与 config 一致
  E owner 与 member 共用同一张 cloud 主图（Knowledge / Media / Map），主管工具与预算齐全
  F 启动期断言：黑名单工具（13 个）逐个注入主管 / 声明式子专家、非法专家名、预编译子专家都会 RuntimeError
  I 启用云端 CodeAgent 的主图与各种不可用回退
  F2 预编译子专家的严格例外（非 ModalRoutedSandbox / 越权路由 / 非只读 /skills/ / 错误目录均拒绝）
  K 定时任务开关打开：cloud 主图（含云端 CodeAgent 变体）追加调度说明与三个 schedule 工具
  K2 CLOUD_*_SCHED 提示词常量与 with_scheduler_section 一致
  L 无人值守的 scheduled 图：三个声明式专家、监督者工具只有 get_current_time、启动期断言逐项拒绝违规
不需要真实 API Key / 网络:模型客户端用占位 key 构造,构造时不会发请求。
"""

import asyncio
import contextlib
import dataclasses
import importlib.metadata
import importlib.util
import os
import sys
import tempfile

for _k in ("GEMINI_API_KEY", "SILICON_FLOW_API_KEY", "HUGGINGFACEHUB_API_TOKEN", "AMAP_API_KEY", "MAGPIE_API_KEY"):
    os.environ[_k] = "dummy"
os.environ["MODAL_DISABLED"] = "true"
os.environ["SCHEDULER_ENABLED"] = "false"
os.environ["DEPLOY_MODE"] = "cloud"
os.environ["PROGRESS_ENABLED"] = "false"
for _role in ("WORKER_LLM", "ORCHESTRATOR_LLM", "KNOWLEDGE_LLM", "INGESTION_VLM"):
    os.environ[f"{_role}_PROVIDER"] = "magpie"
    os.environ.pop(f"{_role}_MODEL", None)

from langchain_core.tools import tool  # noqa: E402
from langgraph.checkpoint.memory import MemorySaver  # noqa: E402

from _fake_modal import FakeModal  # noqa: E402
from app import config  # noqa: E402
from app.agents import orchestrator  # noqa: E402
from app.agents.experts import code_agent  # noqa: E402
from app.agents.prompts import (  # noqa: E402
    CLOUD_MAIN_AGENT_PROMPT,
    CLOUD_MAIN_AGENT_PROMPT_CODE,
    CLOUD_MAIN_AGENT_PROMPT_CODE_FILES,
    CLOUD_MAIN_AGENT_PROMPT_CODE_FILES_SCHED,
    CLOUD_MAIN_AGENT_PROMPT_CODE_SCHED,
    CLOUD_MAIN_AGENT_PROMPT_SCHED,
    CLOUD_SCHEDULED_MAIN_AGENT_PROMPT,
    SCHEDULER_PROMPT_SECTION,
    with_scheduler_section,
)
from app.agents.skills import SKILLS_MEMBER_DIR, ReadOnlyFilesystemBackend  # noqa: E402
from app.infra import modal_sandbox, models  # noqa: E402

MEMBER_ORDER = ["KnowledgeAgent", "MediaAgent", "MapAgent"]
FORBIDDEN_TOOLS = {
    "run_host_command",
    "move_file",
    "create_directory",
    "convert_to_markdown",
    "take_grid_screenshot",
    "click_grid_center",
    "safe_input_text",
    "press_hotkey",
    "execute_complex_browser_action",
    "execute_python_code",
    "execute",
    "write_file",
    "edit_file",
}
EXPECTED_TOOLS = {
    "KnowledgeAgent": ["rag", "web_search", "read_webpage_content"],
    "MediaAgent": ["av_graph_rag", "execute_sql"],
}
BANNED = {"write_file", "edit_file", "delete", "execute", "ls", "glob", "grep"}
_CODE_TOOL_NAMES = {"execute_python_code", "ls", "read_file", "write_file", "edit_file", "glob", "grep", "execute"}
_CODE_FORBIDDEN_WORDS = ("FileAgent", "DesktopAgent", "BrowserAgent", "workspace", "宿主机", "Docker")
_SCHEDULE_TOOL_NAMES = ["create_scheduled_task", "list_scheduled_tasks", "cancel_scheduled_task"]
_SUPERVISOR_BASE_TOOLS = ["get_current_time", "get_session_events", "search_session_history"]
_SCHED_BANNED_WORDS = (
    "FileAgent",
    "CodeAgent",
    "DesktopAgent",
    "BrowserAgent",
    "SQLAgent",
    "workspace",
    "宿主机",
    "Docker",
    "沙箱",
    "文件",
    "电脑",
    "代码",
)

_captured = {}
_captured_sched = {}
_agents = None
_real_create = orchestrator.create_deep_agent


def _build():
    global _agents

    def spy(*args, **kwargs):
        prompt = kwargs.get("system_prompt")
        if prompt is CLOUD_MAIN_AGENT_PROMPT or prompt is CLOUD_MAIN_AGENT_PROMPT_CODE:
            _captured.update(kwargs)
        elif prompt in (
            CLOUD_MAIN_AGENT_PROMPT_SCHED,
            CLOUD_MAIN_AGENT_PROMPT_CODE_SCHED,
            CLOUD_MAIN_AGENT_PROMPT_CODE_FILES_SCHED,
        ):
            _captured_sched["main"] = dict(kwargs)
        elif prompt is CLOUD_SCHEDULED_MAIN_AGENT_PROMPT:
            _captured_sched["scheduled"] = dict(kwargs)
        else:
            raise AssertionError("未知的主图 system_prompt")
        return _real_create(*args, **kwargs)

    orchestrator.create_deep_agent = spy
    _agents = asyncio.run(orchestrator.build_main_agents())
    assert hasattr(_agents.owner, "ainvoke") and _agents.owner is _agents.member


def _name(sub):
    return sub["name"]


def _tool_names_of(subagent) -> set:
    return {getattr(t, "name", str(t)) for t in (subagent.get("tools") or [])}


def _dummy_tool(name):
    @tool(name)
    def _t(x: str = "") -> str:
        """dummy"""
        return "x"

    return _t


def _expect_runtime_error(fn, *args):
    try:
        fn(*args)
    except RuntimeError:
        return
    raise AssertionError(f"期望 RuntimeError: {fn.__name__}")


@contextlib.contextmanager
def _code_enabled(**cfg):
    saved = {k: getattr(config, k) for k in ("MODAL_DISABLED", "MODAL_TOKENS_PRESENT", *cfg)}
    config.MODAL_DISABLED, config.MODAL_TOKENS_PRESENT = False, True
    for k, v in cfg.items():
        setattr(config, k, v)
    real_spec, real_version = importlib.util.find_spec, importlib.metadata.version
    if not modal_sandbox.member_code_status()[0]:
        importlib.util.find_spec = lambda name, *a, **k: object() if name == "modal" else real_spec(name, *a, **k)
        importlib.metadata.version = lambda name: "1.6.4" if name == "modal" else real_version(name)
    fake = FakeModal()
    fake.publish_default_image()
    modal_sandbox.set_modal_module(fake)
    try:
        assert modal_sandbox.member_code_status() == (True, "")
        yield fake
    finally:
        modal_sandbox.set_modal_module(None)
        importlib.util.find_spec, importlib.metadata.version = real_spec, real_version
        for k, v in saved.items():
            setattr(config, k, v)


@contextlib.contextmanager
def _scheduler_enabled():
    saved = config.SCHEDULER_ENABLED
    config.SCHEDULER_ENABLED = True
    try:
        yield
    finally:
        config.SCHEDULER_ENABLED = saved


def _assert_sched_prompt(sched_prompt, base_prompt):
    assert sched_prompt is not base_prompt and sched_prompt != base_prompt
    assert (
        sched_prompt == base_prompt.rstrip() + "\n\n" + SCHEDULER_PROMPT_SECTION == with_scheduler_section(base_prompt)
    )
    assert sched_prompt.startswith(base_prompt.rstrip()), "追加在末尾，保住前缀缓存"
    appended = sched_prompt[len(base_prompt.rstrip()) :]
    assert appended.strip() == SCHEDULER_PROMPT_SECTION.strip()
    for word in _SCHED_BANNED_WORDS:
        assert word not in appended, f"追加的调度说明不应出现 {word!r}"
    for word in (
        "create_scheduled_task",
        "list_scheduled_tasks",
        "cancel_scheduled_task",
        "get_current_time",
        "reminder",
        "agent",
        "in_minutes",
        "run_at",
        "cron",
        "自包含",
        "不要委派给任何专家",
        "首次创建",
        "资料库、媒体、地图",
    ):
        assert word in appended, f"调度说明应含 {word!r}"


def _build_member_capturing():
    captured, built = {}, []
    real_create, real_build = orchestrator.create_deep_agent, code_agent.build_member_code_agent_runnable

    def spy_create(*args, **kwargs):
        captured.update(kwargs)
        return _real_create(*args, **kwargs)

    def spy_build(*args, **kwargs):
        built.append(real_build(*args, **kwargs))
        return built[-1]

    orchestrator.create_deep_agent, code_agent.build_member_code_agent_runnable = spy_create, spy_build
    try:
        agent, experts = orchestrator._build_member_agent(MemorySaver())
    finally:
        orchestrator.create_deep_agent, code_agent.build_member_code_agent_runnable = real_create, real_build
    return agent, experts, captured, (built[0] if built else None)


def _build_member_capturing_plain():
    captured = {}
    real_create = orchestrator.create_deep_agent

    def spy_create(*args, **kwargs):
        captured.update(kwargs)
        return _real_create(*args, **kwargs)

    orchestrator.create_deep_agent = spy_create
    try:
        agent, experts = orchestrator._build_member_agent(MemorySaver())
    finally:
        orchestrator.create_deep_agent = real_create
    return agent, experts, captured, None


def test_a_order():
    assert [_name(s) for s in _captured["subagents"]] == MEMBER_ORDER, [_name(s) for s in _captured["subagents"]]


def test_b_specs():
    by_name = {_name(s): s for s in _captured["subagents"]}
    for name, tools in EXPECTED_TOOLS.items():
        got = [t.name for t in by_name[name]["tools"]]
        assert got == tools, f"{name} 工具不一致: {got} != {tools}"
    assert len(by_name["MapAgent"]["tools"]) == 12, "MapAgent 应挂载 12 个高德工具"
    for name in MEMBER_ORDER:
        assert not by_name[name].get("skills"), f"{name} 不应挂 skills"


def test_c_harness_profile():
    try:
        from deepagents.graph import _harness_profile_for_model
    except ImportError as e:
        raise AssertionError(f"deepagents 内部 API 已变化({e!r}):请人工复核 excluded_tools 是否仍然生效!")
    for label in ("orchestrator_llm", "worker_llm", "knowledge_llm"):
        llm = getattr(models, label)
        assert llm._get_ls_params()["ls_provider"] == "anthropic", f"{label} 应走 Anthropic 协议"
        prof = _harness_profile_for_model(llm, None)
        missing = BANNED - set(prof.excluded_tools)
        assert not missing, f"{label} 的 HarnessProfile 未排除 {sorted(missing)}:LLM 将重新获得写工具!"
        assert "read_file" not in prof.excluded_tools, f"{label} 的 HarnessProfile 误排除了 read_file!"
        gp = prof.general_purpose_subagent
        assert gp is not None and gp.enabled is False, f"{label} 应禁用内置 general-purpose 子 Agent"


def test_d_time_tool_and_budgets():
    from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware

    from app.tools import session_tools

    assert [t.name for t in session_tools.TOOLS] == ["get_session_events", "search_session_history"]
    assert [t.name for t in _captured["tools"]] == _SUPERVISOR_BASE_TOOLS, _captured.get("tools")
    by_name = {_name(s): s for s in _captured["subagents"]}
    assert set(config.SUBAGENT_TOOL_LIMITS) == {*MEMBER_ORDER, "CodeAgent"}
    _TOOL_LIMITS = {"KnowledgeAgent": [("rag", 1, "continue")], "MediaAgent": [("av_graph_rag", 4, "continue")]}
    for name in MEMBER_ORDER:
        mws = by_name[name]["middleware"]
        limit = config.SUBAGENT_TOOL_LIMITS[name]
        assert [type(m) for m in mws[:2]] == [ToolCallLimitMiddleware, ModelCallLimitMiddleware], name
        assert mws[0].run_limit == limit and mws[0].tool_name is None and mws[1].run_limit == limit + 2, name
        extra = [(m.tool_name, m.run_limit, m.exit_behavior) for m in mws[2:]]
        assert extra == _TOOL_LIMITS.get(name, []), name


def test_e_owner_and_member_graphs():
    assert _agents.owner is _agents.member
    assert _agents.owner_experts == _agents.member_experts == tuple(MEMBER_ORDER)
    assert _captured["system_prompt"] is CLOUD_MAIN_AGENT_PROMPT
    subs = _captured["subagents"]
    assert [_name(s) for s in subs] == MEMBER_ORDER
    assert all("runnable" not in s for s in subs)
    names = {t.name for t in _captured["tools"]}
    for s in subs:
        names |= _tool_names_of(s)
    assert not (names & FORBIDDEN_TOOLS), names & FORBIDDEN_TOOLS


def test_f_startup_assertion():
    check = orchestrator._assert_member_graph_safe
    sup = [orchestrator.knowledge_tools.get_current_time, *orchestrator.session_tools.TOOLS]
    check(sup, orchestrator._member_subagents())
    assert set(orchestrator._MEMBER_FORBIDDEN_TOOL_NAMES) == FORBIDDEN_TOOLS
    assert orchestrator._MEMBER_EXPERT_NAMES == tuple(MEMBER_ORDER)

    for name in sorted(FORBIDDEN_TOOLS):
        bad = _dummy_tool(name)
        _expect_runtime_error(check, [*sup, bad], orchestrator._member_subagents())
        for i in range(len(MEMBER_ORDER)):
            subs = orchestrator._member_subagents()
            subs[i]["tools"] = [*subs[i]["tools"], bad]
            _expect_runtime_error(check, sup, subs)

    subs = orchestrator._member_subagents()
    subs.append({"name": "BrowserAgent", "description": "x", "system_prompt": "x", "tools": []})
    _expect_runtime_error(check, sup, subs)
    subs = orchestrator._member_subagents()
    subs.append({"name": "KnowledgeAgent", "description": "x", "runnable": object()})
    _expect_runtime_error(check, sup, subs)

    reached = []
    real_subs, real_create = orchestrator._member_subagents, orchestrator.create_deep_agent

    def poisoned(code=None, *, files=False):
        subs = real_subs(code, files=files)
        subs[0]["tools"] = [*subs[0]["tools"], _dummy_tool("run_host_command")]
        return subs

    orchestrator._member_subagents = poisoned
    orchestrator.create_deep_agent = lambda *a, **k: reached.append(1)
    try:
        _expect_runtime_error(orchestrator._build_member_agent, MemorySaver())
    finally:
        orchestrator._member_subagents, orchestrator.create_deep_agent = real_subs, real_create
    assert not reached, "断言失败后不应继续构建主图"


def test_i_member_graph_with_code():
    with _code_enabled():
        agent, experts, cap, build = _build_member_capturing()
        assert hasattr(agent, "ainvoke") and build is not None
        assert experts == (*MEMBER_ORDER, "CodeAgent"), experts
        assert cap["system_prompt"] is (
            CLOUD_MAIN_AGENT_PROMPT_CODE_FILES if config.file_delivery_active() else CLOUD_MAIN_AGENT_PROMPT_CODE
        )
        assert [t.name for t in cap["tools"]] == _SUPERVISOR_BASE_TOOLS
        subs = cap["subagents"]
        assert [_name(s) for s in subs] == [*MEMBER_ORDER, "CodeAgent"]
        pre = [s for s in subs if "runnable" in s]
        assert len(pre) == 1 and pre[0]["name"] == "CodeAgent" and pre[0]["runnable"] is build.runnable
        want_desc = (
            code_agent.CLOUD_CODE_DESCRIPTION if config.file_delivery_active() else code_agent.MEMBER_DESCRIPTION
        )
        assert pre[0]["description"] == want_desc
        assert build.tool_names == _CODE_TOOL_NAMES and "delete" not in build.tool_names
        skills_route = cap["backend"].routes["/skills/"]
        assert isinstance(skills_route, ReadOnlyFilesystemBackend) and os.path.realpath(
            str(skills_route.cwd)
        ) == os.path.realpath(SKILLS_MEMBER_DIR)

    boom_calls = []

    def boom(*args, **kwargs):
        boom_calls.append(1)
        raise AssertionError("不可用时不应调用 CodeAgent 构建函数")

    real_build = code_agent.build_member_code_agent_runnable
    code_agent.build_member_code_agent_runnable = boom
    try:
        real_spec, real_version = importlib.util.find_spec, importlib.metadata.version
        variants = (
            ("MODAL_DISABLED=true", dict(MODAL_DISABLED=True), None, None),
            ("令牌缺失", dict(MODAL_TOKENS_PRESENT=False), None, None),
            ("modal 没装", {}, lambda name, *a, **k: None if name == "modal" else real_spec(name, *a, **k), None),
            ("modal 版本过低", {}, None, lambda name: "1.5.0" if name == "modal" else real_version(name)),
        )
        for label, cfg, spec_patch, version_patch in variants:
            with _code_enabled():
                for k, v in cfg.items():
                    setattr(config, k, v)
                if spec_patch:
                    importlib.util.find_spec = spec_patch
                if version_patch:
                    importlib.metadata.version = version_patch
                assert modal_sandbox.member_code_status()[0] is False, label
                _agent, experts, cap, build = _build_member_capturing_plain()
                assert experts == tuple(MEMBER_ORDER) and build is None, (label, experts)
                assert cap["system_prompt"] is CLOUD_MAIN_AGENT_PROMPT and all(
                    "runnable" not in s for s in cap["subagents"]
                ), label
        assert boom_calls == []
    finally:
        code_agent.build_member_code_agent_runnable = real_build


def test_f2_strict_exception_for_vetted_code():
    from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend

    check = orchestrator._assert_member_graph_safe
    sup = [orchestrator.knowledge_tools.get_current_time, *orchestrator.session_tools.TOOLS]

    with _code_enabled(), tempfile.TemporaryDirectory() as other_dir:
        build = code_agent.build_member_code_agent_runnable(
            llm=models.worker_llm, system_prompt=code_agent.MEMBER_PROMPT
        )
        subs = orchestrator._member_subagents(build)
        check(sup, subs, vetted_code=build)
        check(sup, orchestrator._member_subagents(), vetted_code=build)
        try:
            check(sup, subs)
            raise AssertionError("没有 vetted_code 时应拒绝预编译子专家")
        except RuntimeError as e:
            assert "member 图不允许预编译的子专家（无法检查其内部工具）" in str(
                e
            ) or "member 图含有不允许的专家" in str(e)

        other = code_agent.build_member_code_agent_runnable(
            llm=models.worker_llm, system_prompt=code_agent.MEMBER_PROMPT
        )
        routes = dict(build.backend.routes)
        broken = {
            "runnable 身份对不上": (orchestrator._member_subagents(other), build),
            "名字不是 CodeAgent": (
                [*orchestrator._member_subagents(build)[:-1], {**subs[-1], "name": "FileAgent"}],
                build,
            ),
            "多一个预编译子专家": (
                [*subs, {"name": "CodeAgent", "description": "dup", "runnable": build.runnable}],
                build,
            ),
            "tool_names 多出 delete": (subs, dataclasses.replace(build, tool_names=build.tool_names | {"delete"})),
            "tool_names 少一个": (subs, dataclasses.replace(build, tool_names=build.tool_names - {"grep"})),
            "默认后端不是 ModalRoutedSandbox": (
                subs,
                dataclasses.replace(
                    build, backend=CompositeBackend(default=StateBackend(), routes=routes, artifacts_root="/_artifacts")
                ),
            ),
            "路由多出 /workspace/": (
                subs,
                dataclasses.replace(
                    build,
                    backend=CompositeBackend(
                        default=build.backend.default,
                        routes={**routes, "/workspace/": StateBackend()},
                        artifacts_root="/_artifacts",
                    ),
                ),
            ),
            "/skills/ 可写": (
                subs,
                dataclasses.replace(
                    build,
                    backend=CompositeBackend(
                        default=build.backend.default,
                        artifacts_root="/_artifacts",
                        routes={**routes, "/skills/": FilesystemBackend(root_dir=SKILLS_MEMBER_DIR, virtual_mode=True)},
                    ),
                ),
            ),
            "/skills/ 指向其他目录": (
                subs,
                dataclasses.replace(
                    build,
                    backend=CompositeBackend(
                        default=build.backend.default,
                        artifacts_root="/_artifacts",
                        routes={**routes, "/skills/": ReadOnlyFilesystemBackend(root_dir=other_dir, virtual_mode=True)},
                    ),
                ),
            ),
            "/_artifacts/ 不是 state": (
                subs,
                dataclasses.replace(
                    build,
                    backend=CompositeBackend(
                        default=build.backend.default,
                        artifacts_root="/_artifacts",
                        routes={
                            **routes,
                            "/_artifacts/": FilesystemBackend(root_dir=SKILLS_MEMBER_DIR, virtual_mode=True),
                        },
                    ),
                ),
            ),
            "声明式的 CodeAgent": (
                [*subs[:-1], {"name": "CodeAgent", "description": "x", "system_prompt": "x", "tools": []}],
                build,
            ),
        }
        for label, (bad_subs, bad_build) in broken.items():
            _expect_runtime_error(lambda: check(sup, bad_subs, vetted_code=bad_build))
            assert label

        for name in sorted(FORBIDDEN_TOOLS):
            bad = _dummy_tool(name)
            _expect_runtime_error(lambda: check([*sup, bad], subs, vetted_code=build))
            for i in range(len(MEMBER_ORDER)):
                subs_x = orchestrator._member_subagents(build)
                subs_x[i]["tools"] = [*subs_x[i]["tools"], bad]
                _expect_runtime_error(lambda: check(sup, subs_x, vetted_code=build))


def test_k_member_graph_with_scheduler():
    with _scheduler_enabled():
        agent, experts, cap, build = _build_member_capturing()
        assert hasattr(agent, "ainvoke") and build is None and experts == tuple(MEMBER_ORDER)
        assert cap["system_prompt"] is CLOUD_MAIN_AGENT_PROMPT_SCHED
        _assert_sched_prompt(cap["system_prompt"], CLOUD_MAIN_AGENT_PROMPT)
        for word in ("FileAgent", "CodeAgent", "DesktopAgent", "BrowserAgent", "workspace", "宿主机", "Docker", "沙箱"):
            assert word not in cap["system_prompt"]
        assert [t.name for t in cap["tools"]] == _SUPERVISOR_BASE_TOOLS + _SCHEDULE_TOOL_NAMES
        assert [_name(s) for s in cap["subagents"]] == MEMBER_ORDER
        assert all("runnable" not in s for s in cap["subagents"])
        with _code_enabled():
            agent, experts, cap, build = _build_member_capturing()
            assert build is not None and experts == (*MEMBER_ORDER, "CodeAgent")
            want = (
                CLOUD_MAIN_AGENT_PROMPT_CODE_FILES_SCHED
                if config.file_delivery_active()
                else CLOUD_MAIN_AGENT_PROMPT_CODE_SCHED
            )
            base = CLOUD_MAIN_AGENT_PROMPT_CODE_FILES if config.file_delivery_active() else CLOUD_MAIN_AGENT_PROMPT_CODE
            assert cap["system_prompt"] is want
            _assert_sched_prompt(cap["system_prompt"], base)
            for word in _CODE_FORBIDDEN_WORDS:
                assert word not in cap["system_prompt"]
            assert [t.name for t in cap["tools"]] == _SUPERVISOR_BASE_TOOLS + _SCHEDULE_TOOL_NAMES
            assert build.tool_names == _CODE_TOOL_NAMES


def test_k2_scheduler_prompt_constants():
    from app.agents import prompts

    assert prompts.CLOUD_MAIN_AGENT_PROMPT_SCHED == with_scheduler_section(prompts.CLOUD_MAIN_AGENT_PROMPT)
    assert prompts.CLOUD_MAIN_AGENT_PROMPT_CODE_SCHED == with_scheduler_section(prompts.CLOUD_MAIN_AGENT_PROMPT_CODE)
    assert prompts.CLOUD_MAIN_AGENT_PROMPT_CODE_FILES_SCHED == with_scheduler_section(
        prompts.CLOUD_MAIN_AGENT_PROMPT_CODE_FILES
    )
    for word in _SCHED_BANNED_WORDS:
        assert word not in prompts.SCHEDULER_PROMPT_SECTION, word


def test_l_scheduled_graph():
    from langchain.agents.middleware import ToolCallLimitMiddleware

    from app.tools import knowledge_tools, session_tools

    _captured_sched.clear()
    with _scheduler_enabled():
        agent, experts = orchestrator._build_scheduled_agent(MemorySaver())
    assert hasattr(agent, "ainvoke") and experts == tuple(MEMBER_ORDER)
    cap = _captured_sched["scheduled"]
    assert cap["system_prompt"] is CLOUD_SCHEDULED_MAIN_AGENT_PROMPT
    assert [t.name for t in cap["tools"]] == ["get_current_time"]
    assert [_name(s) for s in cap["subagents"]] == MEMBER_ORDER and all("runnable" not in s for s in cap["subagents"])
    for s in cap["subagents"]:
        assert not (
            _tool_names_of(s)
            & (set(_SCHEDULE_TOOL_NAMES) | {"get_session_events", "search_session_history"} | FORBIDDEN_TOOLS)
        )
    mws = cap["middleware"]
    assert len(mws) == 1 and isinstance(mws[0], ToolCallLimitMiddleware)
    assert mws[0].tool_name == "task" and mws[0].run_limit == 6 and mws[0].exit_behavior == "continue"
    skills_route = cap["backend"].routes["/skills/"]
    assert isinstance(skills_route, ReadOnlyFilesystemBackend) and os.path.realpath(
        str(skills_route.cwd)
    ) == os.path.realpath(SKILLS_MEMBER_DIR)

    p = CLOUD_SCHEDULED_MAIN_AGENT_PROMPT
    assert p.startswith("你是一个多智能体系统的主 Agent")
    for word in _SCHED_BANNED_WORDS:
        assert word not in p, word

    check = orchestrator._assert_scheduled_graph_safe
    base_tools, subs = [knowledge_tools.get_current_time], orchestrator._member_subagents()
    check(base_tools, subs)
    for bad_tools in (
        [],
        [*base_tools, *session_tools.TOOLS],
        [*base_tools, *orchestrator.schedule_tools.TOOLS],
        [*base_tools, _dummy_tool("anything")],
        [_dummy_tool("get_current_time_2")],
    ):
        _expect_runtime_error(check, bad_tools, subs)
    _expect_runtime_error(check, base_tools, subs[:2])
    _expect_runtime_error(
        check, base_tools, [*subs, {"name": "BrowserAgent", "description": "x", "system_prompt": "x", "tools": []}]
    )
    _expect_runtime_error(check, base_tools, [subs[1], subs[0], subs[2]])
    _expect_runtime_error(check, base_tools, [*subs, {"name": "CodeAgent", "description": "x", "runnable": object()}])

    assert [f.name for f in dataclasses.fields(orchestrator.MainAgents)] == [
        "owner",
        "member",
        "owner_experts",
        "member_experts",
        "scheduled",
        "scheduled_experts",
    ]
    legacy = orchestrator.MainAgents(1, 2, ("a",), ("b",))
    assert legacy.scheduled is None and legacy.scheduled_experts == ()
    assert _agents.scheduled is None and _agents.scheduled_experts == ()
    with _scheduler_enabled():
        built = asyncio.run(orchestrator.build_main_agents())
    assert built.scheduled is not None and built.scheduled_experts == tuple(MEMBER_ORDER)
    assert built.owner is built.member and built.scheduled is not built.member


SCENARIOS = [
    ("A subagents 顺序", test_a_order),
    ("B 专家规格与工具", test_b_specs),
    ("C HarnessProfile 排除写工具", test_c_harness_profile),
    ("D 主管时间工具与专家预算装配", test_d_time_tool_and_budgets),
    ("E owner 与 member 共用 cloud 主图", test_e_owner_and_member_graphs),
    ("F member 启动期断言", test_f_startup_assertion),
    ("I 启用 CodeAgent 的 cloud 主图", test_i_member_graph_with_code),
    ("F2 预编译子专家的严格例外", test_f2_strict_exception_for_vetted_code),
    ("K 开关打开：cloud 主图（含云端 CodeAgent 变体）", test_k_member_graph_with_scheduler),
    ("K2 *_SCHED 提示词常量", test_k2_scheduler_prompt_constants),
    ("L 无人值守的 scheduled 图", test_l_scheduled_graph),
]


def main():
    _build()
    passed = failed = 0
    for name, fn in SCENARIOS:
        try:
            fn()
            print(f"  [PASS] {name}")
            passed += 1
        except Exception as e:
            print(f"  [FAIL] {name}: {e}")
            failed += 1
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
