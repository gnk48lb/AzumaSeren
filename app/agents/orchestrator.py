"""主管智能体构建与工具直调装配 (所在层: L4)

只保留 cloud 形态的主图与定时任务图（共用同一个 checkpointer），不再装配任何同步子专家或 task 工具：
- 9 个只读信息工具（契约 §21）：rag / web_search / read_webpage_content / av_graph_rag / execute_sql /
  search_places / plan_route / weather / place_detail；
- 定时图恰为这 9 个 + get_current_time（10 个工具）；
- 主图另加会话回溯、派活（仅 job_build 可用时）、定时工具（仅 SCHEDULER_ENABLED 打开时）；
- 两张图都挂单节点 DirectToolLimitMiddleware（单工具软上限与 9 个合计 12）与 OldToolResultTruncationMiddleware；
- 编译后断言两张图里均不存在 task 工具；保留宿主机工具黑名单与 job 构建物断言。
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
from app.agents import budget, job_agent, running_jobs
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
    media_tools,
    schedule_tools,
    session_tools,
    sql_tools,
)

logger = logging.getLogger(__name__)

# 与 provider 无关的第二道保险:主管永远不写文件。
_SUPERVISOR_PERMISSIONS = [
    FilesystemPermission(operations=["write"], paths=["/**"], mode="deny"),
]


def _register_harness_profiles():
    for _provider in ("google_genai", "openai", "anthropic"):
        try:
            register_harness_profile(
                _provider,
                HarnessProfile(
                    general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
                    excluded_tools=frozenset({"write_file", "edit_file", "delete", "execute", "ls", "glob", "grep"}),
                ),
            )
        except Exception as e:
            logger.warning(f"[-] Warning: Failed to register harness profile for {_provider}: {e}", exc_info=True)


_register_harness_profiles()

# 主管 tools 不得出现的宿主机相关工具名：启动期断言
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

_CLOUD_WEB_TOOL_NAME = "read_webpage_content"


@dataclass(frozen=True)
class MainAgents:
    """编译好的主图、定时任务图（若有）与后台 job agent 构建物（若有）。"""

    owner: Any
    member: Any
    owner_experts: tuple
    member_experts: tuple
    scheduled: Any = None
    scheduled_experts: tuple = ()
    job_build: Any = None


def _tool_names(tools) -> set[str]:
    return {getattr(t, "name", str(t)) for t in (tools or [])}


_JOB_TOOL_NAMES = frozenset(_tool_names(job_tools.TOOLS))
_SESSION_TOOL_NAMES = frozenset(_tool_names(session_tools.TOOLS))
_SCHEDULE_TOOL_NAMES = frozenset(_tool_names(schedule_tools.TOOLS))
INFO_TOOL_NAMES = budget.INFO_TOOL_NAMES
SCHEDULED_TOOL_NAMES = INFO_TOOL_NAMES | frozenset({"get_current_time"})


def _info_tools() -> list[Any]:
    return [
        knowledge_tools.rag,
        knowledge_tools.web_search,
        knowledge_tools.read_webpage_content,
        media_tools.av_graph_rag,
        sql_tools.execute_sql,
        *amap.get_tools(),
    ]


def _expected_member_tool_names(*, code_enabled: bool, scheduler_enabled: bool) -> frozenset[str]:
    expected = set(SCHEDULED_TOOL_NAMES) | set(_SESSION_TOOL_NAMES)
    if code_enabled:
        expected |= set(_JOB_TOOL_NAMES)
    if scheduler_enabled:
        expected |= set(_SCHEDULE_TOOL_NAMES)
    return frozenset(expected)


def _assert_vetted_code_build(vetted_code) -> None:
    """后台 job 的 CodeAgent 构建物断言（委托 job_agent._assert_job_code_build）。"""
    job_agent._assert_job_code_build(vetted_code)


def _assert_member_graph_safe(
    supervisor_tools: list,
    *,
    job_build: Any = None,
    scheduler_enabled: bool | None = None,
) -> None:
    """启动期断言（失败即关闭，违反直接阻止启动）：
    - 主管工具集合必须恰等于契约 §21 按开关组合的清单（含 read_webpage_content，不含 task）；
    - 不得包含任何宿主机/沙箱执行工具名；
    - 仅当 job_build 不为 None 时才允许主管持有派活工具，且 job_build 必须通过工作台断言且不含 read_webpage_content。
    """
    sup_names = _tool_names(supervisor_tools)
    bad = sorted(sup_names & _MEMBER_FORBIDDEN_TOOL_NAMES)
    if bad:
        raise RuntimeError(f"member 图的主管持有宿主机或沙箱执行工具: {bad}")
    if "task" in sup_names:
        raise RuntimeError("member 图的主管不得持有 task 工具")
    sched_on = config.SCHEDULER_ENABLED if scheduler_enabled is None else bool(scheduler_enabled)
    code_on = job_build is not None
    expected = _expected_member_tool_names(code_enabled=code_on, scheduler_enabled=sched_on)
    if sup_names != expected:
        raise RuntimeError(f"member 图的主管工具集合与契约 §21 不符：期望 {sorted(expected)}，实际 {sorted(sup_names)}")
    if job_build is None:
        leaked = sorted(sup_names & _JOB_TOOL_NAMES)
        if leaked:
            raise RuntimeError(f"无代码能力时主管不得持有派活工具: {leaked}")
    else:
        job_agent._assert_job_code_build(job_build)
        if _CLOUD_WEB_TOOL_NAME in job_build.tool_names:
            raise RuntimeError(f"cloud 图的 job agent 不得持有 {_CLOUD_WEB_TOOL_NAME}")


def _assert_scheduled_graph_safe(supervisor_tools: list) -> None:
    """scheduled 图的启动期断言（失败即关闭）：工具名恰为 9 个信息工具 + get_current_time（无 task / 派活 / 会话回溯 / schedule）。"""
    names = _tool_names(supervisor_tools)
    bad = sorted(names & _MEMBER_FORBIDDEN_TOOL_NAMES)
    if bad:
        raise RuntimeError(f"scheduled 图持有宿主机或沙箱执行工具: {bad}")
    if "task" in names:
        raise RuntimeError("scheduled 图不得持有 task 工具")
    if names & _JOB_TOOL_NAMES:
        raise RuntimeError(f"scheduled 图不得持有派活工具: {sorted(names & _JOB_TOOL_NAMES)}")
    if names != SCHEDULED_TOOL_NAMES:
        raise RuntimeError(
            f"scheduled 图的工具集合与契约 §21 不符：期望 {sorted(SCHEDULED_TOOL_NAMES)}，实际 {sorted(names)}"
        )


def _assert_no_task_tool(agent: Any, label: str) -> None:
    """断言编译后的图里没有 task 工具。"""
    nodes = getattr(agent, "nodes", None)
    if not isinstance(nodes, dict) or "tools" not in nodes:
        return
    bound = getattr(nodes["tools"], "bound", None)
    tools_by_name = getattr(bound, "tools_by_name", None)
    if isinstance(tools_by_name, dict) and "task" in tools_by_name:
        raise RuntimeError(f"{label} 编译后的图里不得存在 task 工具")


def _build_scheduled_agent(checkpointer: BaseCheckpointSaver):
    """无人值守的定时任务图：直调 9 个信息工具 + get_current_time，无 subagents、无 HITL、无派活 / 回溯 / schedule。"""
    supervisor_tools = [*_info_tools(), knowledge_tools.get_current_time]
    _assert_scheduled_graph_safe(supervisor_tools)
    agent = create_deep_agent(
        model=models.orchestrator_llm,
        tools=supervisor_tools,
        system_prompt=CLOUD_SCHEDULED_MAIN_AGENT_PROMPT,
        subagents=[],
        middleware=[
            budget.build_direct_tool_limits(),
            budget.build_old_tool_result_truncation_middleware(),
        ],
        backend=build_member_skills_backend(),
        permissions=_SUPERVISOR_PERMISSIONS,
        checkpointer=checkpointer,
    )
    _assert_no_task_tool(agent, "scheduled 图")
    return agent, ()


def _build_member_agent(checkpointer: BaseCheckpointSaver, *, job_build: Any = None):
    """cloud 主图（owner 与 member 共用）：直调 9 个信息工具 + 时间与会话回溯工具；按开关加派活与定时工具，无 subagents。"""
    files = config.file_delivery_active()
    code_enabled = job_build is not None
    supervisor_tools = [*_info_tools(), knowledge_tools.get_current_time, *session_tools.TOOLS]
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
    _assert_member_graph_safe(supervisor_tools, job_build=job_build, scheduler_enabled=config.SCHEDULER_ENABLED)

    middleware = [
        budget.build_direct_tool_limits(),
        budget.build_old_tool_result_truncation_middleware(),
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
        subagents=[],
        middleware=middleware,
        backend=build_member_skills_backend(),
        permissions=_SUPERVISOR_PERMISSIONS,
        checkpointer=checkpointer,
    )
    _assert_no_task_tool(agent, "member 图")
    return agent, ()


async def build_main_agents(
    checkpointer: BaseCheckpointSaver | None = None,
) -> MainAgents:
    """编译 cloud 主图（owner 与 member 共用同一个对象）；先装配后台 job agent，失败即按无代码能力处理。"""
    amap.validate_config()
    amap_tools = amap.get_tools()
    if len(amap_tools) != 4:
        logger.warning(f"⚠️ 警告：高德复合工具数量异常，预期 4 个，实际 {len(amap_tools)} 个！")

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
