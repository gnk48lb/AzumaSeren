"""生产提示词的字节级 sha256 基线（S0-3 删除 desktop/owner 路径之前钉死）。"""

import hashlib

from app import config
from app.agents import prompts
from app.agents.experts import code_agent

# S2-1（契约 v1.9）有意更新以下 7 组主管提示词基线：
# 取消同步子专家与 task，主管直调 9 个信息工具；开头改为“你是用户的个人助理……”；
# 重写【信息完整性】与【工具使用】；其余章节“委派/专家/task”改为“调工具/工具结果”；
# 定时图同步改造；下面 2 组 CodeAgent 自身提示词基线逐字节未动。
_CLOUD_MAIN_SHA256 = "9c84b6464e2203a642c8de2632bc59a4b7dc0e1b42abfd1d9868e2e86777c57f"
_CLOUD_MAIN_SCHED_SHA256 = "fd371993ab0bcecad255350c65e607b76f2c26c4707775a9fd8829b590aa0371"
_CLOUD_SCHEDULED_SHA256 = "c44d873c97672aa65d2a929cf795dc8ee58410b591759592ce6d76330c5da8a0"

_CLOUD_MAIN_CODE_SHA256 = {
    False: "db5520adf345361d19f7d38053ea7bcf424ba59547c2753e6a8c56157358ffe1",
    True: "14bb03e0ede8d0093c834c6435ab772b8f8e912adbb8c6e038aa907db5898f55",
}
_CLOUD_MAIN_CODE_SCHED_SHA256 = {
    False: "154a5ab1f60c1ca83434514c2504f0f4f564bfa1ecee247c6304612d877e1294",
    True: "7c3889da98d7dc1976dd90a76b62c1f1ee985f16563eff3192ade4d34c793092",
}
_CLOUD_MAIN_CODE_FILES_SHA256 = {
    False: "92fcce781bd9a2a90fb3c7ffc5da2424f167031547f144de09b1dca061f69f4c",
    True: "ef9ead1b984db4494fb60889b23442fbe461274e44218c96369e98392028ae93",
}
_CLOUD_MAIN_CODE_FILES_SCHED_SHA256 = {
    False: "7cca4302ba319beb8feb1d24bff204a7a2a72a4c7a28a0c05d31b2dfe82ad6b2",
    True: "0f465a96edaa9acf3532c4f4c163ef7f616ca06c14452307cfaa70462fd6bea7",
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
