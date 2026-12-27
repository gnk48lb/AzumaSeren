"""主管智能体构建与多专家编排 (所在层: L4)

只保留 cloud 形态的主图与定时任务图（共用同一个 checkpointer）：
- 专家是 KnowledgeAgent（knowledge_agent.CLOUD_SPEC，含 read_webpage_content）/ MediaAgent / MapAgent，
  Modal 令牌齐全时再加云端 CodeAgent（owner 与 member 共用一张图，MainAgents.owner is MainAgents.member）；
- 提示词用 prompts.CLOUD_MAIN_AGENT_PROMPT*（定时任务图用 CLOUD_SCHEDULED_MAIN_AGENT_PROMPT）；
- 启动期安全断言 _assert_member_graph_safe / _assert_scheduled_graph_safe / _assert_cloud_graph_safe 全部保留。
"""

import logging
import os
from dataclasses import dataclass
from typing import Any

from deepagents import (
    CompiledSubAgent,
    FilesystemPermission,
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from deepagents.backends import CompositeBackend, StateBackend
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver

from app import config
from app.agents.experts import (
    code_agent,
    knowledge_agent,
    map_agent,
    media_agent,
)
from app.agents.prompts import (
    CLOUD_MAIN_AGENT_PROMPT,
    CLOUD_MAIN_AGENT_PROMPT_CODE,
    CLOUD_MAIN_AGENT_PROMPT_CODE_FILES,
    CLOUD_MAIN_AGENT_PROMPT_CODE_FILES_SCHED,
    CLOUD_MAIN_AGENT_PROMPT_CODE_SCHED,
    CLOUD_MAIN_AGENT_PROMPT_SCHED,
    CLOUD_SCHEDULED_MAIN_AGENT_PROMPT,
    with_progress_section,
)
from app.agents.skills import (
    SKILLS_MEMBER_DIR,
    ReadOnlyFilesystemBackend,
    build_member_skills_backend,
)
from app.infra import modal_sandbox, models
from app.runtime import image_stash, progress, steering
from app.tools import (
    amap,
    knowledge_tools,
    schedule_tools,
    session_tools,
)

logger = logging.getLogger(__name__)

# 与 provider 无关的第二道保险:主管永远不写文件。
# HarnessProfile.excluded_tools 按 provider 名字注册(google_genai/openai/anthropic),
# 换成没注册的 provider 时写工具会静默回来;permissions 是工具层的硬拒绝,与 provider 无关。
# 语义差异:excluded_tools 让工具"不可见",permissions 让工具"可见但调用报错"——两者并存。
_SUPERVISOR_PERMISSIONS = [
    FilesystemPermission(operations=["write"], paths=["/**"], mode="deny"),
]


def _register_harness_profiles():
    for _provider in ("google_genai", "openai", "anthropic"):
        try:
            register_harness_profile(
                _provider,
                HarnessProfile(
                    # 禁用框架内置 general-purpose（它会继承主管的全部工具）；本项目不再提供兜底子专家。
                    general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
                    excluded_tools=frozenset({"write_file", "edit_file", "delete", "execute", "ls", "glob", "grep"}),
                ),
            )
        except Exception as e:
            logger.warning(f"[-] Warning: Failed to register harness profile for {_provider}: {e}", exc_info=True)


_register_harness_profiles()

from langchain.agents.middleware import ToolCallLimitMiddleware

_DECLARATIVE_SPECS = [
    knowledge_agent.CLOUD_SPEC,
    media_agent.SPEC,
    map_agent.SPEC,
]


# member 图允许的专家：按名字从 _DECLARATIVE_SPECS 里挑（_DECLARATIVE_SPECS 本身保持不变）
_MEMBER_EXPERT_NAMES = ("KnowledgeAgent", "MediaAgent", "MapAgent")

# member 图里显式传入的工具（主管 tools 与各声明式子专家 tools）不得出现的宿主机相关工具名：启动期断言
_MEMBER_FORBIDDEN_TOOL_NAMES = frozenset(
    {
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
)


@dataclass(frozen=True)
class MainAgents:
    """两张编译好的主图，以及各自挂了哪些专家（启动时打印用）。"""

    owner: Any
    member: Any
    owner_experts: tuple
    member_experts: tuple
    # 无人值守的定时任务专用图（只有 SCHEDULER_ENABLED 打开时才编译）；新字段只能加在末尾并带默认值
    scheduled: Any = None
    scheduled_experts: tuple = ()


def _tool_names(tools) -> set:
    return {getattr(t, "name", str(t)) for t in (tools or [])}


# 经过验证的 member CodeAgent 的工具集合：恰为这 8 个，不含 delete
_MEMBER_CODE_TOOL_NAMES = frozenset(
    {
        "execute_python_code",
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "grep",
        "execute",
    }
)


def _member_subagents(code=None, *, files: bool = False) -> list:
    """云端主图的子专家：KnowledgeAgent（CLOUD_SPEC） / MediaAgent / MapAgent，
    code 是通过构建的 MemberCodeAgentBuild 时再追加云端 CodeAgent（顺序：Knowledge、Media、Map、Code）。
    files=True（文件交付开启）时 CodeAgent 的描述用 CLOUD_CODE_DESCRIPTION（多一段“能交付文件”）。"""
    by_name = {spec.name: spec for spec in _DECLARATIVE_SPECS}
    subagents = [by_name[name].to_subagent(models) for name in _MEMBER_EXPERT_NAMES]
    if code is not None:
        subagents.append(
            CompiledSubAgent(
                name=code_agent.NAME,
                description=code_agent.CLOUD_CODE_DESCRIPTION if files else code_agent.MEMBER_DESCRIPTION,
                runnable=code.runnable,
            )
        )
    return subagents


def _assert_vetted_code_build(vetted_code) -> None:
    """member 的云端 CodeAgent 构建物断言（失败即关闭）：工具集恰为 8 个、后端默认是 ModalRoutedSandbox（不是本机 Docker）、
    路由恰为 /skills/（只读、指向 skills_member/）与 /_artifacts/（内存 state）。"""
    if vetted_code.tool_names != _MEMBER_CODE_TOOL_NAMES:
        raise RuntimeError(f"member 的 CodeAgent 工具集不对: {sorted(vetted_code.tool_names)}")
    backend = vetted_code.backend
    if not isinstance(backend, CompositeBackend):
        raise RuntimeError("member 的 CodeAgent 后端必须是 CompositeBackend")
    if not isinstance(backend.default, modal_sandbox.ModalRoutedSandbox):
        raise RuntimeError(f"member 的 CodeAgent 默认后端必须是云端路由沙箱，实际是 {type(backend.default).__name__}")
    if set(backend.routes) != {"/skills/", "/_artifacts/"}:
        raise RuntimeError(f"member 的 CodeAgent 路由不对: {sorted(backend.routes)}")
    skills = backend.routes["/skills/"]
    if not isinstance(skills, ReadOnlyFilesystemBackend):
        raise RuntimeError("member 的 CodeAgent 的 /skills/ 必须是只读后端")
    if os.path.realpath(str(skills.cwd)) != os.path.realpath(SKILLS_MEMBER_DIR):
        raise RuntimeError("member 的 CodeAgent 的 /skills/ 必须指向 skills_member/")
    if not isinstance(backend.routes["/_artifacts/"], StateBackend):
        raise RuntimeError("member 的 CodeAgent 的 /_artifacts/ 必须是内存 state 后端")


def _assert_member_graph_safe(supervisor_tools: list, subagents: list, vetted_code=None) -> None:
    """启动期断言（失败即关闭，违反直接阻止启动）：
    - member 图的专家名必须是 {KnowledgeAgent, MediaAgent, MapAgent} 的子集（带 vetted_code 时再额外允许 CodeAgent）；
    - 预编译的子专家（CompiledSubAgent，如 FileAgent / DesktopAgent）一律不允许：它们内部的工具查不到。
      唯一的严格例外：vetted_code 通过构建物断言，且名字是 CodeAgent、runnable 就是它的 runnable（身份比较）、整张图里只有这一个预编译专家；
    - 主管 tools 与各声明式子专家 tools 不得包含宿主机相关的工具名（即使带着 vetted_code 也照样检查）。
    """
    names = [sa["name"] for sa in subagents]
    allowed = set(_MEMBER_EXPERT_NAMES) | ({code_agent.NAME} if vetted_code is not None else set())
    extra = sorted(set(names) - allowed)
    if extra:
        raise RuntimeError(f"member 图含有不允许的专家: {extra}")
    bad = sorted(_tool_names(supervisor_tools) & _MEMBER_FORBIDDEN_TOOL_NAMES)
    if bad:
        raise RuntimeError(f"member 图的主管持有宿主机相关工具: {bad}")
    precompiled = [sa for sa in subagents if "runnable" in sa]
    for sa in subagents:
        if "runnable" in sa:
            if (
                vetted_code is None
                or sa["name"] != code_agent.NAME
                or sa["runnable"] is not vetted_code.runnable
                or len(precompiled) != 1
            ):
                raise RuntimeError(f"member 图不允许预编译的子专家（无法检查其内部工具）: {sa['name']}")
            _assert_vetted_code_build(vetted_code)
            continue
        if sa["name"] == code_agent.NAME:
            raise RuntimeError(f"member 图里叫 {code_agent.NAME} 的子专家必须是经过验证的预编译 CodeAgent")
        bad = sorted(_tool_names(sa.get("tools")) & _MEMBER_FORBIDDEN_TOOL_NAMES)
        if bad:
            raise RuntimeError(f"member 图的子专家 '{sa['name']}' 持有宿主机相关工具: {bad}")


def _assert_scheduled_graph_safe(supervisor_tools: list, subagents: list) -> None:
    """scheduled 图的启动期断言（失败即关闭）：监督者工具名恰为 {get_current_time}（没有任何 schedule / 会话回溯工具，
    无人值守的任务既不能再创建任务，也不能读会话记录）；专家名恰为 Knowledge / Media / Map，没有任何预编译专家
    （CodeAgent 等会带来 HITL 中断与云端费用）。"""
    names = _tool_names(supervisor_tools)
    if names != {"get_current_time"}:
        raise RuntimeError(f"scheduled 图的主管工具必须恰为 get_current_time，实际是 {sorted(names)}")
    expert_names = [sa["name"] for sa in subagents]
    if expert_names != list(_MEMBER_EXPERT_NAMES):
        raise RuntimeError(f"scheduled 图的专家必须恰为 {list(_MEMBER_EXPERT_NAMES)}，实际是 {expert_names}")
    precompiled = [sa["name"] for sa in subagents if "runnable" in sa]
    if precompiled:
        raise RuntimeError(f"scheduled 图不允许预编译的子专家: {precompiled}")


# cloud 图里读网页的工具：只有 KnowledgeAgent 能拿着它（它不是宿主机相关工具，不在上面的黑名单里，别加进去）
_CLOUD_WEB_TOOL_NAME = "read_webpage_content"
_CLOUD_KNOWLEDGE_TOOL_NAMES = ["rag", "web_search", _CLOUD_WEB_TOOL_NAME]


def _assert_cloud_graph_safe(supervisor_tools: list, subagents: list, vetted_code=None) -> None:
    """cloud 图的启动期断言（失败即关闭，叠加在 _assert_member_graph_safe 之上，不替代它）：
    KnowledgeAgent 的工具名恰为 [rag, web_search, read_webpage_content]；主管与其余专家（含带 vetted_code 的 CodeAgent）
    都不得持有 read_webpage_content。"""
    if _CLOUD_WEB_TOOL_NAME in _tool_names(supervisor_tools):
        raise RuntimeError(f"cloud 图的主管不得持有 {_CLOUD_WEB_TOOL_NAME}")
    knowledge = [sa for sa in subagents if sa["name"] == knowledge_agent.CLOUD_SPEC.name]
    if len(knowledge) != 1:
        raise RuntimeError(f"cloud 图里必须恰有一个 {knowledge_agent.CLOUD_SPEC.name}，实际 {len(knowledge)} 个")
    got = [getattr(t, "name", str(t)) for t in (knowledge[0].get("tools") or [])]
    if got != _CLOUD_KNOWLEDGE_TOOL_NAMES:
        raise RuntimeError(f"cloud 图的 KnowledgeAgent 工具必须恰为 {_CLOUD_KNOWLEDGE_TOOL_NAMES}，实际是 {got}")
    for sa in subagents:
        if sa is not knowledge[0] and _CLOUD_WEB_TOOL_NAME in _tool_names(sa.get("tools")):
            raise RuntimeError(f"cloud 图的子专家 '{sa['name']}' 不得持有 {_CLOUD_WEB_TOOL_NAME}")
    if vetted_code is not None and _CLOUD_WEB_TOOL_NAME in vetted_code.tool_names:
        raise RuntimeError(f"cloud 图的 CodeAgent 不得持有 {_CLOUD_WEB_TOOL_NAME}")


def _build_scheduled_agent(checkpointer: BaseCheckpointSaver):
    """无人值守的定时任务图：Knowledge（CLOUD_SPEC） / Media / Map 三个声明式专家，监督者工具只有 get_current_time。
    图里不挂任何会产生 HITL 中断的工具，也没有会话回溯 / schedule 工具。只在 config.SCHEDULER_ENABLED 为真时构建。"""
    subagents = _member_subagents(None)
    supervisor_tools = [knowledge_tools.get_current_time]
    _assert_member_graph_safe(supervisor_tools, subagents)
    _assert_scheduled_graph_safe(supervisor_tools, subagents)
    _assert_cloud_graph_safe(supervisor_tools, subagents)
    agent = create_deep_agent(
        model=models.orchestrator_llm,
        tools=supervisor_tools,
        system_prompt=CLOUD_SCHEDULED_MAIN_AGENT_PROMPT,
        subagents=subagents,
        middleware=[ToolCallLimitMiddleware(tool_name="task", run_limit=6, exit_behavior="continue")],
        backend=build_member_skills_backend(),
        permissions=_SUPERVISOR_PERMISSIONS,
        checkpointer=checkpointer,
    )
    return agent, tuple(sa["name"] for sa in subagents)


def _build_member_agent(checkpointer: BaseCheckpointSaver):
    """cloud 主图（owner 与 member 共用）：Knowledge（CLOUD_SPEC） / Media / Map 三个声明式专家 + 时间与会话回溯工具；
    Modal 可用（member_code_status 为真）时再多一个云端 CodeAgent。
    提示词按“有无 CodeAgent、文件交付开关、SCHEDULER_ENABLED 是否打开”在 CLOUD_MAIN_AGENT_PROMPT* 里选一个。"""
    files = config.file_delivery_active()
    ok, _reason = modal_sandbox.member_code_status()
    code = None
    if ok:
        code = code_agent.build_member_code_agent_runnable(
            llm=models.worker_llm,
            system_prompt=code_agent.CLOUD_CODE_PROMPT if files else code_agent.MEMBER_PROMPT,
        )
    if files and code is not None:
        subagents = _member_subagents(code, files=True)
    else:
        subagents = _member_subagents(code)
    supervisor_tools = [knowledge_tools.get_current_time, *session_tools.TOOLS]
    code_prompt = CLOUD_MAIN_AGENT_PROMPT_CODE_FILES if files else CLOUD_MAIN_AGENT_PROMPT_CODE
    system_prompt = code_prompt if code is not None else CLOUD_MAIN_AGENT_PROMPT
    if config.SCHEDULER_ENABLED:
        supervisor_tools = [*supervisor_tools, *schedule_tools.TOOLS]
        code_sched = CLOUD_MAIN_AGENT_PROMPT_CODE_FILES_SCHED if files else CLOUD_MAIN_AGENT_PROMPT_CODE_SCHED
        system_prompt = code_sched if code is not None else CLOUD_MAIN_AGENT_PROMPT_SCHED
    if config.PROGRESS_ENABLED:
        system_prompt = with_progress_section(system_prompt)
    _assert_member_graph_safe(supervisor_tools, subagents, vetted_code=code)
    _assert_cloud_graph_safe(supervisor_tools, subagents, vetted_code=code)

    middleware = [
        ToolCallLimitMiddleware(tool_name="task", run_limit=12, exit_behavior="continue"),
        image_stash.build_vision_hydration_middleware(),  # 用户图片只在发给主管模型的瞬间还原；scheduled 图没有用户图片，不挂
    ]
    if config.STEERING_ENABLED:
        middleware.append(steering.build_steering_middleware())
    if config.PROGRESS_ENABLED:
        middleware.append(progress.build_progress_middleware())

    agent = create_deep_agent(
        model=models.orchestrator_llm,
        tools=supervisor_tools,
        system_prompt=system_prompt,
        subagents=subagents,
        middleware=middleware,
        backend=build_member_skills_backend(),
        permissions=_SUPERVISOR_PERMISSIONS,
        checkpointer=checkpointer,
    )
    return agent, tuple(sa["name"] for sa in subagents)


async def build_main_agents(
    checkpointer: BaseCheckpointSaver | None = None,
) -> MainAgents:
    """编译 cloud 主图（owner 与 member 共用同一个对象）；scheduled 图照旧由 SCHEDULER_ENABLED 决定。"""
    amap.validate_config()
    amap_tools = amap.get_tools()
    if not amap_tools:
        logger.warning("⚠️ 警告：MapAgent 没有任何高德工具，地图/天气查询将不可用！")

    if checkpointer is None:
        checkpointer = MemorySaver()

    member, member_experts = _build_member_agent(checkpointer)
    owner, owner_experts = member, member_experts
    scheduled, scheduled_experts = None, ()
    if config.SCHEDULER_ENABLED:
        scheduled, scheduled_experts = _build_scheduled_agent(checkpointer)
    return MainAgents(
        owner=owner,
        member=member,
        owner_experts=owner_experts,
        member_experts=member_experts,
        scheduled=scheduled,
        scheduled_experts=scheduled_experts,
    )
