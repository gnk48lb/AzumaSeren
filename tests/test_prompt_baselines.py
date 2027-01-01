"""生产提示词的字节级 sha256 基线（S0-3 删除 desktop/owner 路径之前钉死）。"""

import hashlib

from app import config
from app.agents import prompts
from app.agents.experts import code_agent

# S2-1（契约 v1.9）有意更新以下 7 组主管提示词基线：
# 取消同步子专家与 task，主管直调 9 个信息工具；开头改为“你是用户的个人助理……”；
# 重写【信息完整性】与【工具使用】；其余章节“委派/专家/task”改为“调工具/工具结果”；
# 定时图同步改造；下面 2 组 CodeAgent 自身提示词基线逐字节未动。
# R1（契约 v2.1 §14 第 11 条）有意更新 6 组交互主管提示词基线：
# 在 _MEMBER_PROMPT_TEMPLATE【回复要求】追加“比较两个方案的时间、价钱或距离时，先写出两边的数字，再说哪个更快、更省或更近。”
# 定时提示词（_CLOUD_SCHEDULED_SHA256）与 CodeAgent 自身提示词逐字节未动。
_CLOUD_MAIN_SHA256 = "2730789b392c3e3012ac9e3c1971ed0f6640e453b4cc0805ac47f338911176ba"
_CLOUD_MAIN_SCHED_SHA256 = "179f080d039645226e69f8423326cd7ac8d801300638107af2fbf817e956ca82"
_CLOUD_SCHEDULED_SHA256 = "c44d873c97672aa65d2a929cf795dc8ee58410b591759592ce6d76330c5da8a0"

_CLOUD_MAIN_CODE_SHA256 = {
    False: "d4927192fbc423e95aa9ecd112d5977a94d054cd540904a6822f2c3cc2a192bf",
    True: "a6a73c01939cffae175b7b054fb6f4003a68bc735b407782dfda9a4c6f92f0d0",
}
_CLOUD_MAIN_CODE_SCHED_SHA256 = {
    False: "2e8187cbb84018e8a8a35f99685e5cd61c41ec0395001d8f0c6508fed3a80c91",
    True: "8fc94cea028daaced37403c46b97fa2dfaebd6e8480772847b7a4336fa3d385e",
}
_CLOUD_MAIN_CODE_FILES_SHA256 = {
    False: "fc9b02d7513494593e864cfd599f310370c140d1cf96c81edfe770ba916df595",
    True: "4799bb3cdab943b04b8ac3b5c832f0ade568e3e806de74d1f32aac85f5bdd297",
}
_CLOUD_MAIN_CODE_FILES_SCHED_SHA256 = {
    False: "00aecff7e87d1f1676672ad99a4733fcd240b23d1d0a6d86e7815ce7879b18c1",
    True: "14281817e99c5da91a5c5cc5c8ac13169030caf22815884962178f24a1299cd5",
}
_CODE_MEMBER_PROMPT_SHA256 = {
    False: "186c22ed8e7d0df36550b6558f23ce70eeb3b69ed1c95f66f0f9d49661ef59b2",
    True: "1cc38a768e643ecf8b83f621e037e98db1d3655fa1d3c4d3069b598f2cdb1f1f",
}
_CODE_CLOUD_PROMPT_SHA256 = {
    False: "558de0636d47e5aa8948882e8b38e12e2457166b5c980e7f58e303577b6c7413",
    True: "da8be86f2ce0efa2f6d7fb538237f27308329fb46486c84c0fb9a165aaf9741f",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_cloud_main_prompt_constants():
    blocked = bool(config.MODAL_BLOCK_NETWORK)
    assert _sha(prompts.CLOUD_MAIN_AGENT_PROMPT) == _CLOUD_MAIN_SHA256
    assert _sha(prompts.CLOUD_MAIN_AGENT_PROMPT_SCHED) == _CLOUD_MAIN_SCHED_SHA256
    assert _sha(prompts.CLOUD_SCHEDULED_MAIN_AGENT_PROMPT) == _CLOUD_SCHEDULED_SHA256
    assert _sha(prompts.CLOUD_MAIN_AGENT_PROMPT_CODE) == _CLOUD_MAIN_CODE_SHA256[blocked]
    assert _sha(prompts.CLOUD_MAIN_AGENT_PROMPT_CODE_SCHED) == _CLOUD_MAIN_CODE_SCHED_SHA256[blocked]
    assert _sha(prompts.CLOUD_MAIN_AGENT_PROMPT_CODE_FILES) == _CLOUD_MAIN_CODE_FILES_SHA256[blocked]
    assert _sha(prompts.CLOUD_MAIN_AGENT_PROMPT_CODE_FILES_SCHED) == _CLOUD_MAIN_CODE_FILES_SCHED_SHA256[blocked]


def test_cloud_main_prompt_builders_both_network_modes(monkeypatch):
    for blocked in (False, True):
        monkeypatch.setattr(config, "MODAL_BLOCK_NETWORK", blocked)
        p_code = prompts.build_member_main_prompt(True, web_read=True)
        p_code_files = prompts.build_member_main_prompt(True, web_read=True, file_delivery=True)
        assert _sha(p_code) == _CLOUD_MAIN_CODE_SHA256[blocked]
        assert _sha(prompts.with_scheduler_section(p_code)) == _CLOUD_MAIN_CODE_SCHED_SHA256[blocked]
        assert _sha(p_code_files) == _CLOUD_MAIN_CODE_FILES_SHA256[blocked]
        assert _sha(prompts.with_scheduler_section(p_code_files)) == _CLOUD_MAIN_CODE_FILES_SCHED_SHA256[blocked]


def test_code_agent_prompt_constants_and_builders(monkeypatch):
    blocked = bool(config.MODAL_BLOCK_NETWORK)
    assert _sha(code_agent.MEMBER_PROMPT) == _CODE_MEMBER_PROMPT_SHA256[blocked]
    assert _sha(code_agent.CLOUD_CODE_PROMPT) == _CODE_CLOUD_PROMPT_SHA256[blocked]
    for mode in (False, True):
        monkeypatch.setattr(config, "MODAL_BLOCK_NETWORK", mode)
        assert _sha(code_agent.build_member_prompt(False)) == _CODE_MEMBER_PROMPT_SHA256[mode]
        assert _sha(code_agent.build_member_prompt(True)) == _CODE_CLOUD_PROMPT_SHA256[mode]
