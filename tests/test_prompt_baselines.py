"""生产提示词的字节级 sha256 基线（S0-3 删除 desktop/owner 路径之前钉死）。"""

import hashlib

from app import config
from app.agents import prompts
from app.agents.experts import code_agent

# 以下基线均在删除 desktop 之前（基线提交 79ef2fa / 57dc162）从未经改动的生产代码算出。
_CLOUD_MAIN_SHA256 = "56c7a56eee24d00f7b016718f039996d78b6167516f687074c0849f99e491dd3"
_CLOUD_MAIN_SCHED_SHA256 = "98e2968677aa6ce03e5883f2d2ae741b1afe57194c4788892731d9e21036fe27"
_CLOUD_SCHEDULED_SHA256 = "4aba4363a8961583922c7dd2bb19139eb37bfc6b5ee8c9619dcd3b25f865d79e"

# 以下 4 组代码分支哈希在 S1-6 有意更新：委派 CodeAgent 段落改为异步派活（契约 §14 + 评审修订 1/2/小改），
# 补上“数据抄进 brief”“工具返回拒绝/失败照实说”，_FILE_DELIVERY_SECTION 改为 brief 与 <job_results> 口径；
# 上面 3 组无代码分支与定时任务基线，以及下面 2 组 CodeAgent 自身提示词基线逐字节未动。
_CLOUD_MAIN_CODE_SHA256 = {
    False: "cd8af5d35a75a0f614d866a2f8b71033f3b26c1eeb79c1417946254215c8c1ec",
    True: "aadc2ebe4fe3485cfcf7170628dde7ae093cc37dd6913853c7dbe9521c8f4ef6",
}
_CLOUD_MAIN_CODE_SCHED_SHA256 = {
    False: "3112505bee7e7a02d963835701971ccb5e0a5af0ad1037b14c4044f3f5d86758",
    True: "94441b7a9e9a65720b5624f1c0e9936d2e9775b6d66a83bacf030f428ab98a78",
}
_CLOUD_MAIN_CODE_FILES_SHA256 = {
    False: "1e4150b4067b7d9b569cd4e0235c35652a3ac789a02f10d9f985798f3777f194",
    True: "a4254914ed5e40ae479f8313aa2af550cfe82e6fbfb73165e53b7e3e9e9f93b8",
}
_CLOUD_MAIN_CODE_FILES_SCHED_SHA256 = {
    False: "10240d2f9f9fbf04253a5256347b89cec6b563318188c4bd30af4c585b250106",
    True: "577b931ca550915f679ecae61251e16bb7f17ea31b383afe344c77ffd3522eee",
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
