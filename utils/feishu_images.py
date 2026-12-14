"""Recognize and download only images attached to specific Feishu messages."""

from dataclasses import dataclass

import lark_oapi as lark
from lark_oapi.api.im.v1 import GetMessageResourceRequest


MAX_IMAGES = 4
MAX_IMAGE_BYTES = 8 * 1024 * 1024


class ImageInputError(ValueError):
    """A short, safe correction to show to the user."""


@dataclass(frozen=True)
class ImageMessage:
    text: str = ""
    keys: tuple[str, ...] = ()
    mentions: tuple[str, ...] = ()


def image_message(kind: str, payload: dict) -> ImageMessage:
    if kind == "image":
        key = payload.get("image_key")
        return ImageMessage(keys=(key if isinstance(key, str) else "",))
    if kind != "post":
        return ImageMessage()

    # Feishu can deliver the post body directly or under a locale key.
    if not isinstance(payload.get("content"), list):
        variants = [payload.get("zh_cn"), payload.get("en_us"), *payload.values()]
        payload = next((value for value in variants
                        if isinstance(value, dict) and isinstance(value.get("content"), list)), {})

    title = payload.get("title")
    lines = [title.strip()] if isinstance(title, str) and title.strip() else []
    keys: list[str] = []
    mentions: list[str] = []
    for row in payload.get("content", []):
        if not isinstance(row, list):
            continue
        parts = []
        for node in row:
            if not isinstance(node, dict):
                continue
            tag = node.get("tag")
            if tag == "img":
                key = node.get("image_key")
                keys.append(key if isinstance(key, str) else "")
            elif tag == "at":
                user_id = node.get("user_id")
                mentions.append(user_id if isinstance(user_id, str) else "")
            elif tag in ("text", "a", "code_block", "md") and isinstance(node.get("text"), str):
                parts.append(node["text"])
        if line := "".join(parts).strip():
            lines.append(line)
    return ImageMessage("\n".join(lines), tuple(keys), tuple(mentions))


def mentions_bot(message, rich_mentions: tuple[str, ...], app_id: str, bot_open_id: str | None) -> bool:
    trusted = {value for value in (app_id, bot_open_id) if value}
    if trusted.intersection(rich_mentions):
        return True
    for mention in getattr(message, "mentions", None) or []:
        identity = getattr(mention, "id", None)
        if trusted.intersection((getattr(identity, "open_id", None), getattr(identity, "user_id", None))):
            return True
    return False


def _mime_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def download_images(client, refs: tuple[tuple[str, str], ...]) -> list[tuple[str, bytes]]:
    if len(refs) > MAX_IMAGES:
        raise ImageInputError(f"一次最多处理 {MAX_IMAGES} 张图片，请分开发送。")
    unavailable = "读不到图片，请把原图重新发给我，或补充文字说明。"
    if any(not key.strip() for _, key in refs):
        raise ImageInputError(unavailable)

    images = []
    for message_id, key in refs:
        request = (GetMessageResourceRequest.builder()
                   .message_id(message_id).file_key(key).type("image").build())
        try:
            response = client.im.v1.message_resource.get(request)
            if not response.success() or response.file is None:
                lark.logger.warning(f"读取消息图片失败 code={response.code}")
                raise ImageInputError(unavailable)
            with response.file as stream:
                data = stream.read(MAX_IMAGE_BYTES + 1)
        except ImageInputError:
            raise
        except Exception as exc:
            lark.logger.warning(f"读取消息图片失败: {type(exc).__name__}")
            raise ImageInputError(unavailable) from None
        if not data:
            raise ImageInputError(unavailable)
        if len(data) > MAX_IMAGE_BYTES:
            raise ImageInputError("单张图片不能超过 8 MiB，请缩小后重发。")
        if not (mime := _mime_type(data)):
            raise ImageInputError("请发送 JPEG、PNG 或 WebP 格式的图片。")
        images.append((mime, data))
    return images
