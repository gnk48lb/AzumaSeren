"""
tests/smoke_skills.py

Skills 离线冒烟测试：验证 skills/*/SKILL.md 规范与 app/agents/skills.py backend 装配。
不依赖外部服务、不需要任何 API Key。
"""

import asyncio
import glob
import hashlib
import os
import re
import sys
from pathlib import Path

import yaml

# 保证标准输出统一 UTF-8
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# 确保项目根目录在 sys.path
_PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 仅导入 app.agents.skills，严禁导入 app.infra.models / app.agents.orchestrator
from app.agents.skills import (
    SKILLS_MEMBER_DIR,
    SKILLS_ROUTE,
    ReadOnlyFilesystemBackend,
    build_member_skills_backend,
)

# member 的技能是给云端沙箱写的：不得出现本机沙箱 / 宿主机 / 其他专家相关的词
_MEMBER_FORBIDDEN_WORDS = ("Docker", "/workspace", "workspace", "宿主机", "FileAgent", "DesktopAgent", "BrowserAgent")


def parse_frontmatter(text: str) -> dict:
    m = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n", text, re.DOTALL)
    if not m:
        raise ValueError("缺少 YAML frontmatter（文件必须以 --- 开头，并以单独一行 --- 结束）")
    data = yaml.safe_load(m.group(1))
    if not isinstance(data, dict):
        raise ValueError("frontmatter 不是 YAML 映射")
    return data


def _tree_hashes(root: str) -> dict:
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(Path(root).rglob("*")) if p.is_file()}


def run_member_checks() -> bool:
    """member 的技能：skills_member/ 的规范、只读后端、路径穿越。skills/（owner 用）一个字都不动。"""
    print("\n[member 技能 skills_member/ 与只读后端]:")
    ok = True

    def check(condition: bool, label: str, detail: str = "") -> None:
        nonlocal ok
        if condition:
            print(f"  ✅ {label}")
        else:
            ok = False
            print(f"  ❌ {label}" + (f": {detail}" if detail else ""))

    name_regex = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
    files = sorted(glob.glob(os.path.join(SKILLS_MEMBER_DIR, "*", "SKILL.md")))
    check(
        {os.path.basename(os.path.dirname(f)) for f in files}
        == {"matplotlib-chart", "data-analysis", "file-delivery", "pdf-toolbox"},
        "skills_member/ 恰好有 matplotlib-chart、data-analysis、file-delivery 与 pdf-toolbox",
        str(files),
    )
    for sf in files:
        skill = os.path.basename(os.path.dirname(sf))
        raw = open(sf, "rb").read()
        text = raw.decode("utf-8")
        check(not raw.startswith(b"\xef\xbb\xbf"), f"{skill}: 无 UTF-8 BOM")
        check(len(text.splitlines()) <= 100, f"{skill}: 行数 ≤ 100", str(len(text.splitlines())))
        try:
            fm = parse_frontmatter(text)
        except Exception as e:
            check(False, f"{skill}: frontmatter 解析", str(e))
            continue
        check(
            fm.get("name") == skill and bool(name_regex.match(str(fm.get("name")))),
            f"{skill}: name 与目录名一致且格式正确",
        )
        desc = fm.get("description")
        check(isinstance(desc, str) and 0 < len(desc.strip()) <= 1024, f"{skill}: description 非空且 ≤ 1024")
        bad = [w for w in _MEMBER_FORBIDDEN_WORDS if w in text]
        check(not bad, f"{skill}: 不含 Docker / workspace / 宿主机 / 其他专家名", str(bad))
        if skill == "matplotlib-chart":
            check("/work/outputs/" in text and "plt.show" in text, f"{skill}: 含 /work/outputs/ 与 plt.show 禁令")
        elif skill == "data-analysis":
            check(
                "/work" in text and "仅当 CodeAgent 的运行环境说明写明沙箱可以联网" in text,
                f"{skill}: 围绕 /work，且联网相关句子是有条件的",
            )
        elif skill == "file-delivery":
            # 文件成果交付（PR 3）：规格 6.4 要求覆盖的要点，逐条核对一个特征短语；脚本参数是否与实际一致由 smoke_delivery_tools 的 H1 核对
            needles = {
                "何时出文件 / 不出": ("## 1. 何时出文件", "日常问答"),
                "不支持清单与话术": ("该需求不在支持范围", "OCR", "旧版 doc / ppt"),
                "路径约定": ("/work/tmp/", "/work/outputs/", "顶层"),
                "命名规则": ("≤ 40 字", "泛名"),
                "文档配图存 /work/tmp 并覆盖绘图技能的保存路径": (
                    'savefig("/work/tmp/xxx.png"',
                    "matplotlib-chart",
                    "以本条为准",
                ),
                "mdconv 调用": ("/opt/delivery/mdconv.py", "--to docx --to pdf", "--landscape", "images_missing"),
                "写 Markdown 的规则": ("列表和表格前必须留空行", "emoji"),
                "回读校验与版式只能做结构校验": ("python-docx", "inline_shapes", "无法渲染 docx"),
                "格式转换": ("office2md.py", "退出码 2"),
                "表格编码与公式缓存值": ("utf-8-sig", "gbk", "xlsxwriter", "write_formula", "缓存值", "openpyxl"),
                "表格操作": ("drop_duplicates", "pivot_table", "insert_image"),
                "批处理": ("safe_unzip.py", "zip -j"),
                "长代码与 write_file 的覆盖行为": ("整体覆盖", "edit_file"),
                "体积防线与重发": ("touch", "[系统提示]"),
                "汇报模板": ("交付文件：名称（格式，大小）", "未交付"),
            }
            for label, words in needles.items():
                missing = [w for w in words if w not in text]
                check(not missing, f"{skill}: 覆盖“{label}”", str(missing))
        elif skill == "pdf-toolbox":
            needles = {
                "子命令速查与页范围语法": (
                    "/opt/delivery/pdftool.py",
                    "1-3,5,8-",
                    "merge",
                    "split",
                    "extract",
                    "delete",
                    "rotate",
                    "to-md",
                ),
                "水印参数": ("--text", "--opacity", "--angle", "--size", "--tile"),
                "压缩尽力而为并如实报告": ("尽力而为", "before", "after", "smaller"),
                "转图规则": ("不超过 4 页", "超过 4 页", "zip -j", "原始分辨率"),
                "加密与扫描件": ("退出码 3", "退出码 4", "不做 OCR", "scanned_like"),
            }
            for label, words in needles.items():
                missing = [w for w in words if w not in text]
                check(not missing, f"{skill}: 覆盖“{label}”", str(missing))

    # 后端装配：/skills/ 是只读后端、根目录是 skills_member/
    member_backend = build_member_skills_backend()
    route = member_backend.routes[SKILLS_ROUTE]
    check(
        isinstance(route, ReadOnlyFilesystemBackend)
        and os.path.realpath(str(route.cwd)) == os.path.realpath(SKILLS_MEMBER_DIR),
        "build_member_skills_backend: /skills/ 是只读后端且指向 skills_member/",
    )

    # ReadOnlyFilesystemBackend：全部写类方法都返回带 error 的结果，磁盘上没有任何变化
    snap_member = _tree_hashes(SKILLS_MEMBER_DIR)
    ro = ReadOnlyFilesystemBackend(root_dir=SKILLS_MEMBER_DIR, virtual_mode=True)
    target = "/matplotlib-chart/SKILL.md"
    results = {
        "write": ro.write(target, "pwned"),
        "awrite": asyncio.run(ro.awrite(target, "pwned")),
        "edit": ro.edit(target, "matplotlib", "pwned"),
        "aedit": asyncio.run(ro.aedit(target, "matplotlib", "pwned")),
        "delete": ro.delete(target),
        "adelete": asyncio.run(ro.adelete(target)),
    }
    for name, res in results.items():
        check(bool(res.error) and "只读" in res.error, f"ReadOnly.{name} 返回只读错误", repr(res))
    for name, res in (
        ("upload_files", ro.upload_files([(target, b"pwned"), ("/new.md", b"x")])),
        ("aupload_files", asyncio.run(ro.aupload_files([(target, b"pwned")]))),
    ):
        check(
            res and all(r.error and "只读" in r.error for r in res), f"ReadOnly.{name} 每一项都返回只读错误", repr(res)
        )
    check(_tree_hashes(SKILLS_MEMBER_DIR) == snap_member, "写类方法之后磁盘上没有任何变化")
    check(not (Path(SKILLS_MEMBER_DIR) / "new.md").exists(), "没有新建文件")

    # 读类方法仍可用
    listing = ro.ls("/")
    entries = listing.entries if hasattr(listing, "entries") else listing
    check(any("matplotlib-chart" in str(e) for e in (entries or [])), "ReadOnly.ls 仍可用", repr(listing))
    read = ro.read(target)
    content = (
        getattr(getattr(read, "file_data", None), "get", lambda *_: "")("content", "")
        if isinstance(getattr(read, "file_data", None), dict)
        else str(read)
    )
    check("/work/outputs/" in content, "ReadOnly.read 仍可用", repr(read)[:120])
    check(
        ro.grep("plt.show", "/") is not None and ro.glob("*/SKILL.md", "/") is not None, "ReadOnly.grep / glob 仍可用"
    )
    dl = ro.download_files([target])
    check(dl and dl[0].content and b"/work/outputs/" in dl[0].content, "ReadOnly.download_files 仍可用")

    # 经 CompositeBackend 做路径穿越：读 / 写 / 列目录都拿不到 skills_member/ 之外的东西
    marker_root = Path(SKILLS_MEMBER_DIR).parent
    before_root = sorted(p.name for p in marker_root.iterdir())

    def attempt(fn):
        """返回 (结果文本, 是否被拦截)：路径穿越要么抛 ValueError（Path traversal not allowed），要么返回带 error 的结果。"""
        try:
            res = fn()
        except ValueError as e:
            return f"ValueError: {e}", True
        return repr(res), bool(getattr(res, "error", None))

    for path in ("/skills/../.env", "/skills/a/../../README.md", "/skills/~", "/skills/../pyproject.toml"):
        shown, blocked = attempt(lambda: member_backend.read(path))
        leaked = [w for w in ("MODAL_TOKEN", "API_KEY", "[project]", "MYSQL_PASSWORD") if w in shown]
        check(not leaked, f"读 {path} 拿不到 skills_member/ 之外的内容", shown[:120])
        shown, blocked = attempt(lambda: member_backend.write(path, "pwned"))
        check(blocked, f"写 {path} 被拒绝", shown[:120])
    shown, _ = attempt(lambda: member_backend.ls("/skills/.."))
    check(
        not any(w in shown for w in ("pyproject.toml", "main.py", ".env", "README.md")),
        "列 /skills/.. 看不到项目根目录",
        shown[:160],
    )
    check(sorted(p.name for p in marker_root.iterdir()) == before_root, "穿越尝试没有在项目根目录里留下任何文件")
    check(_tree_hashes(SKILLS_MEMBER_DIR) == snap_member, "穿越尝试之后 skills_member/ 没变")
    return ok


def run_checks() -> bool:
    print("=" * 60)
    print("开始运行 Skills 离线冒烟测试...")
    print("=" * 60)
    all_passed = run_member_checks()
    print("\n" + "=" * 60)
    if all_passed:
        print("测试结果: 全部通过 (PASS)")
        print("=" * 60)
        return True
    else:
        print("测试结果: 存在失败项 (FAIL)")
        print("=" * 60)
        return False


def test_skills():
    assert run_checks()


if __name__ == "__main__":
    success = run_checks()
    if not success:
        sys.exit(1)
