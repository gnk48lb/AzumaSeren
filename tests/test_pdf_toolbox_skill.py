"""skills_member/pdf-toolbox/SKILL.md to-md 硬性交付要求测试（原生 pytest，共享道）。"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL_PATH = ROOT / "skills_member" / "pdf-toolbox" / "SKILL.md"


def test_pdf_toolbox_to_md_puts_outputs_requirement_first():
    text = SKILL_PATH.read_text(encoding="utf-8")
    match = re.search(r"## 转 Markdown\s*\n(.*?)(?:\n## |\Z)", text, re.DOTALL)
    assert match is not None, "缺少 ## 转 Markdown 小节"
    section = match.group(1).strip()
    first_line = section.splitlines()[0]

    assert "硬性要求" in first_line
    assert "必须加 `--out-dir /work/outputs`" in first_line
    assert "收不到" in first_line
    assert section.index("--out-dir /work/outputs") < section.index("/work/tmp/<名>.md")
