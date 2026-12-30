"""生产提示词的字节级 sha256 基线（S0-3 删除 desktop/owner 路径之前钉死）。"""

import hashlib

from app import config
from app.agents import prompts
from app.agents.experts import code_agent

# 以下基线均在删除 desktop 之前（基线提交 79ef2fa / 57dc162）从未经改动的生产代码算出。
_CLOUD_MAIN_SHA256 = "56c7a56eee24d00f7b016718f039996d78b6167516f687074c0849f99e491dd3"
_CLOUD_MAIN_SCHED_SHA256 = "98e2968677aa6ce03e5883f2d2ae741b1afe57194c4788892731d9e21036fe27"
_CLOUD_SCHEDULED_SHA256 = "4aba4363a8961583922c7dd2bb19139eb37bfc6b5ee8c9619dcd3b25f865d79e"

# 以下 4 组代码分支哈希在 S1-6 及 S1-6 对账修复（契约 v1.7）有意更新：
# 第 3 条补“不要自己编任务编号、进度或完成时间，回复里不要提这些工具的名字”，
# 第 4 条改为“只需传编号，用户原话由系统转发；任务要用的新数据……抄进 note，最多 4000 字”；
# 上面 3 组无代码分支与定时任务基线，以及下面 2 组 CodeAgent 自身提示词基线逐字节未动。
_CLOUD_MAIN_CODE_SHA256 = {
    False: "b8825454c01616486aac6eeeeef3d3c72656979879ea16aeaffae42946daf10f",
    True: "e568c8e5ef96e4c3f44707a39594ece2ec933bc60a3fda85724c45091316ec69",
}
_CLOUD_MAIN_CODE_SCHED_SHA256 = {
    False: "706182533a627d351ae30510a4c045ccc13311ce6f74d33321e5655aba128e48",
    True: "5450fca181f66294951ab780247a7b220b39899d5a4f4bb4a933d231c4ecc066",
}
_CLOUD_MAIN_CODE_FILES_SHA256 = {
    False: "fee707baafdb1e28ef1c07b074b69281d7390b818ade11830e837845851334f1",
    True: "7a4b6fb2de5f98b524303bfa89a6559b709c0e19d5738e2b9be961a818428e9f",
}
_CLOUD_MAIN_CODE_FILES_SCHED_SHA256 = {
    False: "613ffb7348ad61166e53348dc789c881dca898291ac13249a0137993fd743ac3",
    True: "cf9c179c26437ab1d25b221a8eb7b18a48da7d926d2a56596ae0b33444042eb0",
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
