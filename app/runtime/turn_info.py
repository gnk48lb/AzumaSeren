"""主管回合信息：当前回合的用户原话、回执与已转发下标 (所在层: L1，只用标准库)

契约见 docs/phoenix-contract.md §5。
chat_service / chat_round 在主管回合里建立 TurnInfo；插话并入（runtime/steering.py）时追加原话到 inputs；
回复收尾（含超时与失败回复）把 receipts 逐行追加到回复末尾，正文为空但有回执时回复只含回执。
"""

import contextvars
from collections.abc import Sequence
from dataclasses import dataclass, field


@dataclass
class TurnInfo:
    """单个主管回合的可变信息槽（按 ContextVar 隔离）。"""

    turn_id: str
    channel: str  # "chat" | "web"
    inputs: list[str] = field(default_factory=list)
    receipts: list[str] = field(default_factory=list)
    forwarded: dict[str, int] = field(default_factory=dict)
    last_user_seq: int = 0
    warned_upload_paths: set[str] = field(default_factory=set)


_current: contextvars.ContextVar[TurnInfo | None] = contextvars.ContextVar("turn_info", default=None)


def begin(
    turn_id: str,
    channel: str,
    inputs: Sequence[str] = (),
    *,
    last_user_seq: int = 0,
) -> tuple[TurnInfo, contextvars.Token[TurnInfo | None]]:
    """建立当前主管回合的 TurnInfo；返回的 token 必须与 end() 配对调用。"""
    info = TurnInfo(turn_id=turn_id, channel=channel, inputs=list(inputs), last_user_seq=last_user_seq)
    return info, _current.set(info)


def end(token: contextvars.Token[TurnInfo | None]) -> None:
    try:
        _current.reset(token)
    except (ValueError, RuntimeError):
        _current.set(None)


def current() -> TurnInfo | None:
    return _current.get()


def add_input(text: str) -> None:
    """若当前有主管回合且文本非空白，则追加到 inputs。"""
    info = _current.get()
    if info is None:
        return
    clean = text.strip()
    if clean:
        info.inputs.append(clean)


def add_receipt(text: str) -> None:
    """若当前有主管回合且回执非空白，则追加到 receipts。"""
    info = _current.get()
    if info is None:
        return
    clean = text.strip()
    if clean:
        info.receipts.append(clean)


def append_receipts(text: str, receipts: Sequence[str]) -> str:
    """把回执逐行追加到回复正文末尾；正文为空但有回执时只返回回执。"""
    lines = [clean for r in receipts if (clean := str(r).strip())]
    if not lines:
        return text
    block = "\n".join(lines)
    body = text.strip() if text else ""
    return f"{body}\n{block}" if body else block
