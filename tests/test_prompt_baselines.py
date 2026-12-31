"""生产提示词的字节级 sha256 基线（S0-3 删除 desktop/owner 路径之前钉死）。"""

import hashlib

from app import config
from app.agents import prompts
from app.agents.experts import code_agent

# 以下基线均在删除 desktop 之前（基线提交 79ef2fa / 57dc162）从未经改动的生产代码算出。
_CLOUD_MAIN_SHA256 = "56c7a56eee24d00f7b016718f039996d78b6167516f687074c0849f99e491dd3"
_CLOUD_MAIN_SCHED_SHA256 = "98e2968677aa6ce03e5883f2d2ae741b1afe57194c4788892731d9e21036fe27"
_CLOUD_SCHEDULED_SHA256 = "4aba4363a8961583922c7dd2bb19139eb37bfc6b5ee8c9619dcd3b25f865d79e"

# 以下 4 组代码分支哈希在 S1-6、S1-6 对账修复（契约 v1.7）与 S1-8（契约 v1.8）有意更新：
# S1-8 改动：规则 8 改为“它看不到聊天里发的图片和长期记忆”并补充文件方式上传的图片可直接看、勿指定 OCR 工具或安装步骤；
# 规则 9 补充无 <uploaded_files> 清单时问一句勿从历史顶替、沙箱文件需派给任务；
# 上面 3 组无代码分支与定时任务基线，以及下面 2 组 CodeAgent 自身提示词基线逐字节未动。
_CLOUD_MAIN_CODE_SHA256 = {
    False: "d96706b73f3820ab543f4034fecaf796b1aba5d04508756c586f76e071f684b8",
    True: "a017720cea9180cd0658f6d9b223fe723494822f9efbf13cad76d225437f5f6c",
}
_CLOUD_MAIN_CODE_SCHED_SHA256 = {
    False: "f39554895821d4319131979fbfc6aa13cb5ed7c9dd1304c529c46b26fe17d2a2",
    True: "04b6e87f1c13d0058e7e2ca6a4d9ab29237671ff016915f15573586e2e1796c5",
}
_CLOUD_MAIN_CODE_FILES_SHA256 = {
    False: "530391737ada86ec653ca5fe419ce87446c7e0be4fed436a1702eeb38fa69cd0",
    True: "52801392c03ec21ada02bed9c12950c4261a7db2e7a9d314f5973dd8fc54be83",
}
_CLOUD_MAIN_CODE_FILES_SCHED_SHA256 = {
    False: "ce9362e6a4c1e72af6cc37b837b7c534a2e85462e298dc3a7522ec7435561821",
    True: "12fdb102e5b59f4f23d94776acf350921d9d5ae9d26a788e857cfc42339a1717",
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
