"""网页产物落盘与 SSE 广播辅助模块 (所在层: L5)

从 app/services/web_chat.py 抽出，供 web_chat 与 job_delivery 共用，行为保持一致。
"""

import base64
import binascii
import logging
import re
from collections.abc import Sequence
from typing import Any, Literal

from app.infra import web_store
from app.services import web_hub
from app.utils.files import sanitize_filename
from app.utils.images import sniff_safe_image_mime

logger = logging.getLogger(__name__)

_DATA_URI_RE = re.compile(r"^data:image/[A-Za-z0-9.+-]+;base64,(.*)$", re.DOTALL | re.IGNORECASE)
_IMAGE_EXT_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_MAX_OUTBOX_IMAGE_BYTES = 20 * 1024 * 1024


def decode_image_data_uri(url: str) -> tuple[bytes, str] | None:
    m = _DATA_URI_RE.match(url.strip())
    if m is None:
        return None
    payload = m.group(1)
    if len(payload) > _MAX_OUTBOX_IMAGE_BYTES // 3 * 4 + 8:
        return None
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not data or len(data) > _MAX_OUTBOX_IMAGE_BYTES:
        return None
    sniffed = sniff_safe_image_mime(data)
    return data, (sniffed if sniffed is not None else "application/octet-stream")


def decode_outbox_image(item: Any) -> tuple[bytes, str] | None:
    if not isinstance(item, dict):
        return None
    image_obj = item.get("image_url")
    url = image_obj.get("url") if isinstance(image_obj, dict) else None
    if not isinstance(url, str):
        return None
    return decode_image_data_uri(url)


def cleanup_artifacts_if_needed(wstore: web_store.WebStore) -> None:
    try:
        expired_cnt, total_bytes = wstore.artifact_quota_state()
        if expired_cnt > 0 or total_bytes > web_store.ARTIFACT_MAX_TOTAL_BYTES:
            wstore.cleanup_artifacts()
    except Exception as exc:
        logger.warning(f"⚠️ [web_artifacts] 清理过期/超配额产物失败（非致命）: {type(exc).__name__}")


def artifact_descriptor(art: web_store.WebArtifact) -> dict[str, Any]:
    return {
        "artifact_id": art.artifact_id,
        "kind": art.kind,
        "name": art.name,
        "mime": art.mime,
        "size": art.size,
    }


def persist_output_items(
    session_id: str,
    user_id: str,
    round_images: Sequence[Any],
    round_files: Sequence[dict[str, Any]],
    *,
    event_seq: int | None = None,
) -> list[web_store.WebArtifact]:
    """把图片/文件产物写入 web_store，返回保存成功的 WebArtifact 列表（单条失败只记日志）。"""
    wstore = web_store.get_web_store()
    saved: list[web_store.WebArtifact] = []
    for idx, item in enumerate(round_images, start=1):
        decoded = decode_outbox_image(item)
        if decoded is None:
            continue
        raw, mime = decoded
        ext = _IMAGE_EXT_BY_MIME.get(mime)
        kind: Literal["image", "file"] = "image" if ext is not None else "file"
        name = f"image_{idx}{ext}" if ext is not None else f"image_{idx}.bin"
        try:
            saved.append(
                wstore.save_artifact(
                    user_id=user_id,
                    session_id=session_id,
                    event_seq=event_seq,
                    kind=kind,
                    name=name,
                    mime=mime,
                    data=raw,
                )
            )
        except Exception as exc:
            logger.warning(f"⚠️ [web_artifacts] 保存助手图片失败（非致命）: {type(exc).__name__}")
    for file_item in round_files:
        if not isinstance(file_item, dict):
            continue
        raw_data = file_item.get("data")
        if not isinstance(raw_data, (bytes, bytearray)) or not raw_data:
            continue
        data = bytes(raw_data)
        clean_name = sanitize_filename(file_item.get("name"))
        sniffed = sniff_safe_image_mime(data)
        stored_mime = sniffed if sniffed is not None else "application/octet-stream"
        try:
            saved.append(
                wstore.save_artifact(
                    user_id=user_id,
                    session_id=session_id,
                    event_seq=event_seq,
                    kind="file",
                    name=clean_name,
                    mime=stored_mime,
                    data=data,
                )
            )
        except Exception as exc:
            logger.warning(f"⚠️ [web_artifacts] 保存助手文件失败（非致命）: {type(exc).__name__}")
    if saved:
        cleanup_artifacts_if_needed(wstore)
    return saved


def emit_and_describe_artifacts(
    user_id: str,
    session_id: str,
    saved_items: Sequence[web_store.WebArtifact],
) -> list[dict[str, Any]]:
    """向会话 SSE 订阅广播 artifact 事件，并返回脱敏描述符列表。"""
    hub = web_hub.get_hub()
    descriptors: list[dict[str, Any]] = []
    for art in saved_items:
        hub.emit_artifact(
            user_id,
            session_id,
            artifact_id=art.artifact_id,
            kind=art.kind,
            name=art.name,
            mime=art.mime,
            size=art.size,
        )
        descriptors.append(artifact_descriptor(art))
    return descriptors


def bind_artifact_event_seq(artifact_ids: Sequence[str], event_seq: int) -> None:
    """将已落盘的产物记录回填关联的事件序号 event_seq。"""
    ids = [aid for aid in artifact_ids if aid]
    if not ids:
        return
    web_store.get_web_store().bind_artifact_event_seq(ids, event_seq)
