"""
飞书机器人主入口：WebSocket 长连接，无需公网 IP。
使用 lark-oapi Python SDK。
"""
import asyncio
import concurrent.futures
import json
import re
import sys
import threading
import time
from collections import OrderedDict

import lark_oapi as lark
from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody, GetMessageRequest

import config
from document_actions import check_whitelist
from rag.diagnostic_index import DEFAULT_PATH as DIAGNOSTIC_INDEX_PATH
from rag.diagnostics import Diagnostics
from rag.dialogue import TextReply, reply_to_text
from rag.embedder import EmbeddingLoadError
from rag.feishu import load_sources, sources_digest
from rag.retriever import build_retriever
from rag.store import SnapshotStore
from rag.vision import answer_images
from utils.feishu_images import ImageInputError, download_images, image_message
from utils.markdown_to_lark import markdown_to_lark


# ── 全局状态 ────────────────────────────────────────────────

_processed_ids: set[str] = set()
_sent_messages: OrderedDict[tuple[str, str], str] = OrderedDict()
_sent_lock = threading.Lock()
_recent_turns: dict[tuple[str, str, str, str], float] = {}
_image_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="vision")
_image_slots = threading.BoundedSemaphore(4)
_SENT_LIMIT = 500
_QUOTE_LIMIT = 1500
_TURN_DEDUPE_SECONDS = 15
_BOT_START_TIME = int(time.time())
_MENTION_PLACEHOLDER = re.compile(r"@_user_\d+\s*")


# ── 飞书客户端（用于发送消息） ──────────────────────────────────

_client = lark.Client.builder() \
    .app_id(config.APP_ID) \
    .app_secret(config.APP_SECRET) \
    .build()


def _remember_sent(chat_id: str, message_id: str | None, text: str) -> None:
    if not message_id or not text.strip():
        return
    key = (chat_id, message_id)
    with _sent_lock:
        _sent_messages[key] = text
        _sent_messages.move_to_end(key)
        while len(_sent_messages) > _SENT_LIMIT:
            _sent_messages.popitem(last=False)


def _trim_quote(text: str) -> str:
    text = text.strip()
    if len(text) <= _QUOTE_LIMIT:
        return text
    return text[:_QUOTE_LIMIT].rstrip() + "…"


def _collect_visible_text(node, out: list[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _collect_visible_text(item, out)
        return
    if not isinstance(node, dict) or node.get("tag") == "at":
        return
    for key in ("title", "text", "content"):
        value = node.get(key)
        if isinstance(value, str):
            line = _MENTION_PLACEHOLDER.sub("", value).strip()
            if line and line not in out:
                out.append(line)
    for value in node.values():
        if isinstance(value, (dict, list)):
            _collect_visible_text(value, out)


def _text_from_content(content: str | None) -> str:
    if not content:
        return ""
    try:
        payload = json.loads(content)
    except (TypeError, json.JSONDecodeError):
        return ""
    if isinstance(payload, str):
        return _MENTION_PLACEHOLDER.sub("", payload).strip()
    lines: list[str] = []
    _collect_visible_text(payload, lines)
    return "\n".join(lines)


def _fetch_message_items(message_id: str) -> list:
    """接收事件不含被回复消息的正文，按 ID 再读一次。"""
    try:
        request = GetMessageRequest.builder().message_id(message_id).build()
        response = _client.im.v1.message.get(request)
    except Exception as exc:
        lark.logger.error(f"读取被回复消息失败: {type(exc).__name__}")
        return []
    if not response.success() or not response.data or not response.data.items:
        code = getattr(response, "code", None)
        hint = ""
        if code in {99991661, 99991663, 99991664, 99991665, 99991668, 99991672, 99991679}:
            hint = "；读取群里被回复的消息需要开通「获取群组中所有消息」(im:message.group_msg)"
        lark.logger.error(f"读不到被回复的消息 {message_id} code={code}{hint}")
        return []
    return response.data.items


def _message_items_text(items: list) -> str:
    parts = []
    for item in items:
        body = item.body.content if item.body else ""
        text = check_whitelist.without_credentials(_text_from_content(body))
        if text and text not in parts:
            parts.append(text)
    return "\n\n".join(parts)


def _same_chat_items(items: list, chat_id: str, message_id: str) -> list:
    return [item for item in items
            if item.message_id == message_id and item.chat_id == chat_id and not item.deleted]


def _duplicate_turn(chat_id: str, sender_id: str, user_text: str, parent_id: str | None) -> bool:
    now = time.time()
    stale = [key for key, seen in _recent_turns.items() if now - seen > _TURN_DEDUPE_SECONDS]
    for key in stale:
        del _recent_turns[key]
    key = (chat_id, sender_id, user_text, parent_id or "")
    if key in _recent_turns:
        return True
    _recent_turns[key] = now
    return False


def _quoted_message(chat_id: str, parent_id: str) -> str:
    key = (chat_id, parent_id)
    with _sent_lock:
        cached = _sent_messages.get(key)
        if cached is not None:
            _sent_messages.move_to_end(key)
    if cached is None:
        cached = _message_items_text(_same_chat_items(_fetch_message_items(parent_id), chat_id, parent_id))
        _remember_sent(chat_id, parent_id, cached)
    return _trim_quote(cached)


def _send_message_sync(chat_id: str, text: str) -> None:
    """同步发送 post 富文本消息（lark-oapi 的 ws 事件回调是同步的）。"""
    body = CreateMessageRequestBody.builder() \
        .receive_id(chat_id) \
        .msg_type("post") \
        .content(json.dumps({"zh_cn": {"title": "", "content": markdown_to_lark(text)}}, ensure_ascii=False)) \
        .build()
    req = CreateMessageRequest.builder() \
        .receive_id_type("chat_id") \
        .request_body(body) \
        .build()
    resp = _client.im.v1.message.create(req)
    if not resp.success():
        lark.logger.error(f"发送消息失败 code={resp.code} msg={resp.msg}")
        return
    message_id = getattr(getattr(resp, "data", None), "message_id", None)
    _remember_sent(chat_id, message_id, text)


def _handle_text_message(chat_id: str, user_text: str, retriever, *, quoted: str = "",
                         diagnostics: Diagnostics | None = None) -> None:
    """在现有同步回调中处理单轮文字问答。"""
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                asyncio.run,
                reply_to_text(user_text, retriever, quoted=quoted, diagnostics=diagnostics),
            )
            reply = future.result()
    except Exception as e:
        detail = str(e) if isinstance(e, EmbeddingLoadError) else type(e).__name__
        lark.logger.error(f"文字问答出错: {detail}")
        reply = TextReply("抱歉，处理您的请求时出现了问题，请稍后再试。", "error")
    lark.logger.info(f"文字问答 | route={reply.route}")
    _send_message_sync(chat_id, reply.body)


def _handle_image_message(chat_id: str, user_text: str, refs: tuple[tuple[str, str], ...],
                          retriever, *, quoted: str, diagnostics: Diagnostics | None = None) -> None:
    if not _image_slots.acquire(blocking=False):
        _send_message_sync(chat_id, "现在有几张图片正在处理中，请稍后再发。")
        return

    def run() -> None:
        try:
            try:
                images = download_images(_client, refs)
                reply = asyncio.run(answer_images(user_text, images, retriever, quoted=quoted, diagnostics=diagnostics))
            except ImageInputError as exc:
                reply = str(exc)
            except Exception as exc:
                lark.logger.warning(f"图片问答失败: {type(exc).__name__}")
                reply = "暂时没能处理图片，请稍后重试，或补充文字说明。"
            _send_message_sync(chat_id, reply)
        except Exception as exc:
            lark.logger.error(f"发送图片问答回复失败: {type(exc).__name__}")
        finally:
            _image_slots.release()

    try:
        _image_pool.submit(run)
    except Exception:
        _image_slots.release()
        raise


def _message_payload(content: str | None) -> dict:
    try:
        payload = json.loads(content or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


# ── 事件处理器 ──────────────────────────────────────────────

def do_p2_im_message_receive_v1(data: lark.im.v1.P2ImMessageReceiveV1, retriever, whitelist=None, bot_open_id=None,
                               *, diagnostics: Diagnostics | None = None) -> None:
    try:
        message = data.event.message
        chat_id = message.chat_id
        msg_id = message.message_id
        sender = data.event.sender
        if not chat_id or not msg_id or getattr(sender, "sender_type", None) != "user":
            return  # Ignore app messages so bots don't reply to each other.

        # 过滤启动前积压消息
        msg_time = int(message.create_time) // 1000
        if msg_time < _BOT_START_TIME:
            lark.logger.info(f"历史积压消息已跳过: {msg_id}")
            return

        kind = message.message_type
        if kind not in {"text", "image", "post"}:
            return

        content = _message_payload(message.content)
        media = image_message(kind, content)
        raw_text = content.get("text", "") if kind == "text" else media.text
        if not isinstance(raw_text, str):
            return
        # Only plain user text can trigger the whitelist workflow.
        if kind == "text" and check_whitelist.route_message(
            message, sender, raw_text, workflow=whitelist, client=_client, app_id=config.APP_ID,
            bot_open_id=bot_open_id,
        ):
            return

        diagnostic_args = {"diagnostics": diagnostics} if diagnostics is not None else {}

        user_text = check_whitelist.without_credentials(_MENTION_PLACEHOLDER.sub("", raw_text)).strip()
        direct_parent = getattr(message, "parent_id", None)
        inspect_parent = bool(direct_parent and (raw_text.strip() or media.keys))
        if kind != "text" and not (media.keys or inspect_parent):
            return
        if kind == "text" and not user_text and not inspect_parent:
            return

        if msg_id in _processed_ids:
            lark.logger.info(f"重复消息已忽略: {msg_id}")
            return
        _processed_ids.add(msg_id)
        if len(_processed_ids) > 2000:
            for oid in list(_processed_ids)[:1000]:
                _processed_ids.discard(oid)

        sender_id = "unknown"
        if sender_identity := getattr(sender, "sender_id", None):
            sender_id = (getattr(sender_identity, "open_id", None)
                         or getattr(sender_identity, "union_id", None) or "unknown")

        refs = [(msg_id, key) for key in media.keys]
        parent_text = None
        if inspect_parent:
            # Do not use root_id or chat history to select or download an image.
            fetched = _fetch_message_items(direct_parent)
            items = _same_chat_items(fetched, chat_id, direct_parent)
            parent_text = _trim_quote(_message_items_text(items))
            if items:
                item = items[0]
                parent_media = image_message(item.msg_type, _message_payload(item.body.content if item.body else None))
                if not parent_media.keys:
                    _remember_sent(chat_id, direct_parent, parent_text)
                refs.extend((direct_parent, key) for key in parent_media.keys)
            elif not refs and (fetched or not user_text):
                _send_message_sync(chat_id, "读不到被回复的消息，请把原图重新发给我，或补充文字说明。")
                return
            elif not fetched:
                with _sent_lock:
                    parent_text = _trim_quote(_sent_messages.get((chat_id, direct_parent), ""))
        if refs:
            # Retain picture order, including repeats, for "first vs. second" questions.
            _handle_image_message(chat_id, user_text, tuple(refs), retriever, quoted=parent_text or "", **diagnostic_args)
            return
        if kind != "text" or not user_text:
            return

        parent_ids = []
        for candidate in (direct_parent, getattr(message, "root_id", None)):
            if candidate and candidate not in parent_ids:
                parent_ids.append(candidate)
        quoted_parts = []
        for parent_id in parent_ids:
            text = (parent_text if parent_id == direct_parent and parent_text is not None
                    else _quoted_message(chat_id, parent_id))
            if text and text not in quoted_parts:
                quoted_parts.append(text)
        quoted = _trim_quote("\n\n".join(quoted_parts))
        if quoted:
            lark.logger.info(f"引用被回复消息 {parent_ids[0]}")
        elif parent_ids:
            lark.logger.info(f"未读到被回复正文 parent={parent_ids}")
        if _duplicate_turn(chat_id, sender_id, user_text, parent_ids[0] if parent_ids else None):
            lark.logger.info(f"短时间重复消息已忽略: {msg_id}")
            return
        _remember_sent(chat_id, msg_id, user_text)
        _handle_text_message(chat_id, user_text, retriever, quoted=quoted, **diagnostic_args)

    except Exception as e:
        lark.logger.error(f"处理消息异常: {type(e).__name__}")


# ── 启动 ─────────────────────────────────────────────────────

def main() -> int:
    if not config.APP_ID or not config.APP_SECRET or not config.DEEPSEEK_API_KEY:
        print("[启动失败] 请检查 .env 中的飞书应用凭证和 DeepSeek API Key。", file=sys.stderr)
        return 1
    try:
        links = load_sources(config.FEISHU_SOURCES_FILE)
        store = SnapshotStore(config.FEISHU_INDEX_DIR)
        snapshot, collection = store.open_active(
            sources_digest(links), config.EMBEDDING_MODEL,
        )
        retriever = build_retriever(collection, snapshot.count, image_assets=store.images(snapshot))
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"[启动失败] 无法读取飞书知识库：{detail}", file=sys.stderr)
        return 1

    print("=" * 50)
    print("飞书 RAG 机器人 · Python + LangChain")
    print("=" * 50)
    print(f"APP_ID   : {config.APP_ID}")
    print(f"LLM      : {config.DEEPSEEK_MODEL}")
    print(f"Embedding: {config.EMBEDDING_MODEL}")
    print(f"混合检索 : {'开启' if config.USE_HYBRID else '关闭'}")
    print("问答     : 飞书投递的群聊和私聊消息")
    print(f"飞书知识库: {len(snapshot.sources)} 个来源，{snapshot.count} 个分块")

    diagnostics = Diagnostics.open(DIAGNOSTIC_INDEX_PATH)
    if diagnostics.index is not None:
        label = "旧提交快照" if diagnostics.index.legacy_revision else "目录快照"
        print(f"任务编辑器诊断: {label} {diagnostics.index.source_id[:12]}")

    whitelist = None
    try:
        settings = check_whitelist.Settings.from_env(config.BASE_DIR)
        if settings is not None:
            whitelist = check_whitelist.Workflow.connect(settings, config.APP_ID, config.APP_SECRET)
    except Exception as exc:
        detail = str(exc) if type(exc) is ValueError and str(exc).startswith(("CHECK_", "TASK_CHECK_", "请配置")) else type(exc).__name__
        lark.logger.error(f"任务检查白名单未启用: {detail}")

    bot_open_id = None
    if whitelist is not None:
        try:
            bot_open_id = whitelist.messages.bot_open_id()
        except Exception as exc:
            lark.logger.warning(f"未能获取机器人身份，白名单指令可不带 @ 使用: {type(exc).__name__}")
        print("任务检查白名单: 已启用（不区分会话或操作者）")
    else:
        print("任务检查白名单: 未启用")

    # 注册事件处理器
    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(
            lambda data: do_p2_im_message_receive_v1(data, retriever, whitelist, bot_open_id, diagnostics=diagnostics)
        )
        .register_p2_card_action_trigger(lambda data: check_whitelist.handle_card_action(data, whitelist))
        .build()
    )

    # 启动 WebSocket 长连接
    print("\n启动 WebSocket 长连接...")
    ws_client = lark.ws.Client(
        config.APP_ID,
        config.APP_SECRET,
        event_handler=event_handler,
        log_level=lark.LogLevel.INFO,
    )
    print("机器人已启动，等待消息...\n")
    if whitelist is not None:
        whitelist.start()
    try:
        ws_client.start()
    finally:
        if whitelist is not None:
            whitelist.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
