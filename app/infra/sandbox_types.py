"""沙箱纯数据类与流式有界缓冲 (所在层: L1)

供 Modal 云端沙箱与 L3 code_tools 共享，不包含任何 Docker 或平台实现依赖。
"""

from dataclasses import dataclass, field


class SandboxUnavailable(RuntimeError):
    """沙箱不可用异常（沙箱未配置、不可达或拒绝访问）。"""

    pass


@dataclass
class SandboxImage:
    """沙箱执行产生的图片产物。"""

    name: str
    data: bytes


@dataclass
class SandboxFile:
    """沙箱里准备交付给用户的文件（cloud 文件交付）：name 是 /work/outputs/ 顶层的文件名。"""

    name: str
    data: bytes
    size: int


@dataclass
class OutputsResult:
    """沙箱产物扫描与提取结果。"""

    images: list[SandboxImage] = field(default_factory=list)
    other_files: list[tuple[str, int]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    files: list[SandboxFile] = field(default_factory=list)  # 末尾追加：现有的构造点不受影响


@dataclass
class RunResult:
    """Python 代码执行结果。"""

    stdout: str
    stderr: str
    exit_code: int | None
    timed_out: bool
    duration: float
    images: list[SandboxImage] = field(default_factory=list)
    other_files: list[tuple[str, int]] = field(default_factory=list)
    work_listing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    files: list[SandboxFile] = field(default_factory=list)  # 末尾追加：同上


class StreamingBuffer:
    """有界流式字符缓冲，边读边做头尾截断，严格保证宿主内存 O(1) 有界。"""

    def __init__(self, max_chars: int):
        self.max_chars = max_chars
        self.head_max = int(max_chars * 0.6)
        self.tail_max = max_chars - self.head_max
        self.head = ""
        self.tail_chunks: list[str] = []
        self.tail_chars = 0
        self.total_chars = 0

    def feed(self, text: str) -> None:
        if not text:
            return
        self.total_chars += len(text)
        if len(self.head) < self.head_max:
            needed = self.head_max - len(self.head)
            self.head += text[:needed]
            remaining = text[needed:]
        else:
            remaining = text

        if remaining:
            self.tail_chunks.append(remaining)
            self.tail_chars += len(remaining)
            # 当尾部缓冲累积超过 2 倍 tail_max 时做一次紧缩截断，避免高频切片与 O(N) 逐字操作
            if self.tail_chars > self.tail_max * 2:
                joined = "".join(self.tail_chunks)
                trimmed = joined[-self.tail_max :]
                self.tail_chunks = [trimmed]
                self.tail_chars = len(trimmed)

    def get_result(self) -> tuple[str, bool]:
        if self.total_chars <= self.max_chars:
            tail_str = "".join(self.tail_chunks)
            return self.head + tail_str, False
        joined = "".join(self.tail_chunks)
        tail_str = joined[-self.tail_max :]
        omitted = self.total_chars - len(self.head) - len(tail_str)
        return (
            f"{self.head}\n\n... [已省略中间 {omitted} 字符] ...\n\n{tail_str}",
            True,
        )
