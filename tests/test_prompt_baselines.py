"""生产提示词的字节级 sha256 基线（S0-3 删除 desktop/owner 路径之前钉死）。"""

import hashlib

from app import config
from app.agents import prompts
from app.agents.experts import code_agent

# 以下基线均在删除 desktop 之前（基线提交 79ef2fa / 57dc162）从未经改动的生产代码算出。
_CLOUD_MAIN_SHA256 = "56c7a56eee24d00f7b016718f039996d78b6167516f687074c0849f99e491dd3"
_CLOUD_MAIN_SCHED_SHA256 = "98e2968677aa6ce03e5883f2d2ae741b1afe57194c4788892731d9e21036fe27"
_CLOUD_SCHEDULED_SHA256 = "4aba4363a8961583922c7dd2bb19139eb37bfc6b5ee8c9619dcd3b25f865d79e"

_CLOUD_MAIN_CODE_SHA256 = {
    False: "35964be535b0e1afef761902a328d5ae5a5cbd540e1a4df5e5342236b941fcd7",
    True: "bc57fa4c0cd59dc3b96144b281f36e45f7197ccd44ddfa41d931c789158872e8",
}
_CLOUD_MAIN_CODE_SCHED_SHA256 = {
    False: "ddcf6f1b981e732792c9367f7000ae141c41308a3cdf3ddb9b536e6bf38c27cd",
    True: "47c7252a6ffa0de71ff4338ba6a5326b057e2750823dc9b98a68e6b75f1fbac3",
}
_CLOUD_MAIN_CODE_FILES_SHA256 = {
    False: "907705a34f4c9c86b30f715d29bc6b35cdd32c85f71db07dc69ed6e35bc05e2d",
    True: "393bb201a2d15183cd999ae2a5d310352dab84fcd13710ec7d5f836ec4296d7a",
}
_CLOUD_MAIN_CODE_FILES_SCHED_SHA256 = {
    False: "eb7961a9d8b9e772d242c3d4bcbc4b28d0de3645215267a40dd7389bf6947bb4",
    True: "04cfc8d73ff1714e2412ef7b879de16dd9d389da863d303bb5df6e3af9cd1527",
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
