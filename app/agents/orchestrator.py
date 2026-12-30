"""主管智能体构建与多专家编排 (所在层: L4)

只保留 cloud 形态的主图与定时任务图（共用同一个 checkpointer）：
- 同步子专家固定为 KnowledgeAgent（knowledge_agent.CLOUD_SPEC，含 read_webpage_content）/ MediaAgent / MapAgent；
- Modal 令牌齐全时先装配后台异步 job agent（job_agent.build_job_agent_runnable），再给主管挂载 spawn_job / send_to_job / stop_job / list_jobs；
  job agent 装配失败即按无代码能力处理（不挂派活工具、用无代码提示词）；
- 提示词用 prompts.CLOUD_MAIN_AGENT_PROMPT*（定时任务图用 CLOUD_SCHEDULED_MAIN_AGENT_PROMPT）；
- 启动期安全断言 _assert_member_graph_safe / _assert_scheduled_graph_safe / _assert_cloud_graph_safe 全部保留。
"""

import logging
from dataclasses import dataclass
from typing import Any

from deepagents import (
    FilesystemPermission,
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver

from app import config
from app.agents import job_agent, running_jobs
from app.agents.experts import (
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
from app.agents.skills import build_member_skills_backend
from app.infra import modal_sandbox, models
from app.runtime import image_stash, progress, steering
from app.tools import (
    amap,
    job_tools,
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
    """两张编译好的主图、各自挂了哪些同步专家，以及后台 job agent 构建物（若有）。"""

    owner: Any
    member: Any
    owner_experts: tuple
    member_experts: tuple
    # 无人值守的定时任务专用图（只有 SCHEDULER_ENABLED 打开时才编译）；新字段只能加在末尾并带默认值
    scheduled: Any = None
    scheduled_experts: tuple = ()
    job_build: Any = None


def _tool_names(tools) -> set:
    return {getattr(t, "name", str(t)) for t in (tools or [])}


_JOB_TOOL_NAMES = frozenset(_tool_names(job_tools.TOOLS))


def _member_subagents() -> list:
    """云端主图的同步子专家：固定为 KnowledgeAgent（CLOUD_SPEC） / MediaAgent / MapAgent。"""
    by_name = {spec.name: spec for spec in _DECLARATIVE_SPECS}
    return [by_name[name].to_subagent(models) for name in _MEMBER_EXPERT_NAMES]


def _assert_vetted_code_build(vetted_code) -> None:
    """后台 job 的 CodeAgent 构建物断言（委托 job_agent._assert_job_code_build）。"""
    job_agent._assert_job_code_build(vetted_code)


def _assert_member_graph_safe(supervisor_tools: list, subagents: list, *, job_build: Any = None) -> None:
    """启动期断言（失败即关闭，违反直接阻止启动）：
    - member 图的同步专家名必须是 {KnowledgeAgent, MediaAgent, MapAgent} 的子集；
    - 严禁任何预编译子专家（CompiledSubAgent，含 CodeAgent / FileAgent / DesktopAgent）；
    - 主管 tools 与各声明式子专家 tools 不得包含任何宿主机/沙箱执行工具名；
    - 仅当 job_build 不为 None 时才允许主管持有派活工具，且 job_build 必须通过工作台断言。
    """
    names = [sa["name"] for sa in subagents]
    allowed = set(_MEMBER_EXPERT_NAMES)
    extra = sorted(set(names) - allowed)
    if extra:
        raise RuntimeError(f"member 图含有不允许的专家: {extra}")
    sup_names = _tool_names(supervisor_tools)
    bad = sorted(sup_names & _MEMBER_FORBIDDEN_TOOL_NAMES)
    if bad:
        raise RuntimeError(f"member 图的主管持有宿主机或沙箱执行工具: {bad}")
    for sa in subagents:
        if "runnable" in sa:
            raise RuntimeError(f"member 图不允许预编译的子专家（无法检查其内部工具）: {sa['name']}")
        bad = sorted(_tool_names(sa.get("tools")) & _MEMBER_FORBIDDEN_TOOL_NAMES)
        if bad:
            raise RuntimeError(f"member 图的子专家 '{sa['name']}' 持有宿主机相关工具: {bad}")
    if job_build is None:
        leaked = sorted(sup_names & _JOB_TOOL_NAMES)
        if leaked:
            raise RuntimeError(f"无代码能力时主管不得持有派活工具: {leaked}")
    else:
        job_agent._assert_job_code_build(job_build)


def _assert_scheduled_graph_safe(supervisor_tools: list, subagents: list) -> None:
    """scheduled 图的启动期断言（失败即关闭）：监督者工具名恰为 {get_current_time}（没有任何 schedule / 会话回溯 / 派活工具）；
    专家名恰为 Knowledge / Media / Map，没有任何预编译专家。"""
    names = _tool_names(supervisor_tools)
    if names != {"get_current_time"}:
        raise RuntimeError(f"scheduled 图的主管工具必须恰为 get_current_time，实际是 {sorted(names)}")
    if names & _JOB_TOOL_NAMES:
        raise RuntimeError(f"scheduled 图不得持有派活工具: {sorted(names & _JOB_TOOL_NAMES)}")
    expert_names = [sa["name"] for sa in subagents]
    if expert_names != list(_MEMBER_EXPERT_NAMES):
        raise RuntimeError(f"scheduled 图的专家必须恰为 {list(_MEMBER_EXPERT_NAMES)}，实际是 {expert_names}")
    precompiled = [sa["name"] for sa in subagents if "runnable" in sa]
    if precompiled:
        raise RuntimeError(f"scheduled 图不允许预编译的子专家: {precompiled}")


# cloud 图里读网页的工具：只有 KnowledgeAgent 能拿着它（它不是宿主机相关工具，不在上面的黑名单里，别加进去）
_CLOUD_WEB_TOOL_NAME = "read_webpage_content"
_CLOUD_KNOWLEDGE_TOOL_NAMES = ["rag", "web_search", _CLOUD_WEB_TOOL_NAME]


def _assert_cloud_graph_safe(supervisor_tools: list, subagents: list, *, job_build: Any = None) -> None:
    """cloud 图的启动期断言（失败即关闭，叠加在 _assert_member_graph_safe 之上，不替代它）：
    KnowledgeAgent 的工具名恰为 [rag, web_search, read_webpage_content]；主管、其余专家与 job agent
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
    if job_build is not None and _CLOUD_WEB_TOOL_NAME in job_build.tool_names:
        raise RuntimeError(f"cloud 图的 job agent 不得持有 {_CLOUD_WEB_TOOL_NAME}")


def _build_scheduled_agent(checkpointer: BaseCheckpointSaver):
    """无人值守的定时任务图：Knowledge（CLOUD_SPEC） / Media / Map 三个声明式专家，监督者工具只有 get_current_time。
    图里不挂任何会产生 HITL 中断的工具，也没有会话回溯 / schedule / 派活工具。只在 config.SCHEDULER_ENABLED 为真时构建。"""
    subagents = _member_subagents()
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


def _build_member_agent(checkpointer: BaseCheckpointSaver, *, job_build: Any = None):
    """cloud 主图（owner 与 member 共用）：Knowledge（CLOUD_SPEC） / Media / Map 三个同步专家 + 时间与会话回溯工具；
    job_build 不为 None 时再给主管挂后台派活工具并切到派活版提示词。
    提示词按“有无代码能力、文件交付开关、SCHEDULER_ENABLED 是否打开”在 CLOUD_MAIN_AGENT_PROMPT* 里选一个。"""
    files = config.file_delivery_active()
    code_enabled = job_build is not None
    subagents = _member_subagents()
    supervisor_tools = [knowledge_tools.get_current_time, *session_tools.TOOLS]
    if code_enabled:
        supervisor_tools = [*supervisor_tools, *job_tools.TOOLS]
    code_prompt = CLOUD_MAIN_AGENT_PROMPT_CODE_FILES if files else CLOUD_MAIN_AGENT_PROMPT_CODE
    system_prompt = code_prompt if code_enabled else CLOUD_MAIN_AGENT_PROMPT
    if config.SCHEDULER_ENABLED:
        supervisor_tools = [*supervisor_tools, *schedule_tools.TOOLS]
        code_sched = CLOUD_MAIN_AGENT_PROMPT_CODE_FILES_SCHED if files else CLOUD_MAIN_AGENT_PROMPT_CODE_SCHED
        system_prompt = code_sched if code_enabled else CLOUD_MAIN_AGENT_PROMPT_SCHED
    if config.PROGRESS_ENABLED:
        system_prompt = with_progress_section(system_prompt)
    _assert_member_graph_safe(supervisor_tools, subagents, job_build=job_build)
    _assert_cloud_graph_safe(supervisor_tools, subagents, job_build=job_build)

    middleware = [
        ToolCallLimitMiddleware(tool_name="task", run_limit=12, exit_behavior="continue"),
        image_stash.build_vision_hydration_middleware(),  # 用户图片只在发给主管模型的瞬间还原；scheduled 图没有用户图片，不挂
        running_jobs.build_running_jobs_middleware(),  # 仅异步 wrap_model_call，不写 state；scheduled 图不挂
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
    """编译 cloud 主图（owner 与 member 共用同一个对象）；先装配后台 job agent，失败即按无代码能力处理。"""
    amap.validate_config()
    amap_tools = amap.get_tools()
    if not amap_tools:
        logger.warning("⚠️ 警告：MapAgent 没有任何高德工具，地图/天气查询将不可用！")

    if checkpointer is None:
        checkpointer = MemorySaver()

    ok, _reason = modal_sandbox.member_code_status()
    job_build = None
    if ok:
        try:
            job_build = job_agent.build_job_agent_runnable(llm=models.worker_llm, checkpointer=checkpointer)
        except Exception as e:
            logger.exception(f"[ERROR] 后台 job agent 装配失败，按无代码能力处理: {e}")
            job_build = None

    member, member_experts = _build_member_agent(checkpointer, job_build=job_build)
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
        job_build=job_build,
    )
