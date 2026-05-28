"""
飞书机器人主入口：WebSocket 长连接，无需公网 IP。
使用 lark-oapi Python SDK。
"""
import asyncio
import concurrent.futures
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import lark_oapi as lark
from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

import config
from rag.loader import load_documents
from rag.pipeline import rag_answer
from rag.retriever import get_retriever
from rag.store import collection_count
from utils.conversation import append_history, clear_history, get_history
from utils.markdown_to_lark import markdown_to_lark


# ── 全局状态 ────────────────────────────────────────────────

_processed_ids: set[str] = set()
_BOT_START_TIME = int(time.time())
_all_docs = None


def _get_all_docs():
    global _all_docs
    if _all_docs is None and config.USE_HYBRID:
        _all_docs = load_documents(config.KNOWLEDGE_DIR)
    return _all_docs


# ── 飞书客户端（用于发送消息） ──────────────────────────────────

_client = lark.Client.builder() \
    .app_id(config.APP_ID) \
    .app_secret(config.APP_SECRET) \
    .build()


def _send_message_sync(chat_id: str, lark_content: list) -> None:
    """同步发送 post 富文本消息（lark-oapi 的 ws 事件回调是同步的）。"""
    body = CreateMessageRequestBody.builder() \
        .receive_id(chat_id) \
        .msg_type("post") \
        .content(json.dumps({"zh_cn": {"title": "", "content": lark_content}})) \
        .build()
    req = CreateMessageRequest.builder() \
        .receive_id_type("chat_id") \
        .request_body(body) \
        .build()
    resp = _client.im.v1.message.create(req)
    if not resp.success():
        lark.logger.error(f"发送消息失败 code={resp.code} msg={resp.msg}")


def _handle_text_message(chat_id: str, sender_id: str, user_text: str) -> None:
    """/reset 处理 + RAG 回答（在同步回调中用 asyncio.run 调用异步 RAG）。"""
    if user_text.strip() == "/reset":
        clear_history(chat_id, sender_id)
        _send_message_sync(chat_id, markdown_to_lark("对话历史已清除，重新开始。"))
        return

    history = get_history(chat_id, sender_id)
    lark.logger.info(f"用户: {user_text!r} | 历史轮次: {len(history) // 2}")

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                asyncio.run,
                rag_answer(user_text, history, all_docs=_get_all_docs()),
            )
            reply = future.result()
    except Exception as e:
        lark.logger.error(f"RAG 出错: {e}", exc_info=True)
        reply = "抱歉，处理您的请求时出现了问题，请稍后再试。"
    append_history(chat_id, sender_id, user_text, reply)
    lark.logger.info(f"回复: {reply[:80]}...")
    _send_message_sync(chat_id, markdown_to_lark(reply))


# ── 事件处理器 ──────────────────────────────────────────────

def do_p2_im_message_receive_v1(data: lark.im.v1.P2ImMessageReceiveV1) -> None:
    try:
        message = data.event.message
        msg_id = message.message_id

        # 去重
        if msg_id in _processed_ids:
            lark.logger.info(f"重复消息已忽略: {msg_id}")
            return
        _processed_ids.add(msg_id)
        if len(_processed_ids) > 2000:
            oldest = list(_processed_ids)[:1000]
            for oid in oldest:
                _processed_ids.discard(oid)

        # 过滤启动前积压消息
        msg_time = int(message.create_time) // 1000
        if msg_time < _BOT_START_TIME:
            lark.logger.info(f"历史积压消息已跳过: {msg_id}")
            return

        # 仅处理文本
        if message.message_type != "text":
            lark.logger.info(f"非文本消息已跳过: {message.message_type}")
            return

        # 群聊白名单
        chat_id = message.chat_id
        if config.ALLOWED_CHAT_IDS and chat_id not in config.ALLOWED_CHAT_IDS:
            lark.logger.info(f"chat_id={chat_id} 不在白名单，已忽略")
            return

        # 解析文本，去掉 @机器人 占位符
        content = json.loads(message.content)
        user_text = re.sub(r"@_user_\d+\s*", "", content.get("text", "")).strip()
        if not user_text:
            return

        sender_id = "unknown"
        if data.event.sender and data.event.sender.sender_id:
            sender_id = (
                data.event.sender.sender_id.open_id
                or data.event.sender.sender_id.union_id
                or "unknown"
            )

        lark.logger.info(f"[消息] chat={chat_id} sender={sender_id} text={user_text!r}")
        _handle_text_message(chat_id, sender_id, user_text)

    except Exception as e:
        lark.logger.error(f"处理消息异常: {e}", exc_info=True)


# ── 启动 ─────────────────────────────────────────────────────

def main() -> None:
    print("=" * 50)
    print("飞书 RAG 机器人 · Python + LangChain")
    print("=" * 50)
    print(f"APP_ID   : {config.APP_ID}")
    print(f"LLM      : {config.DEEPSEEK_MODEL}")
    print(f"Embedding: {config.EMBEDDING_MODEL}")
    print(f"混合检索 : {'开启' if config.USE_HYBRID else '关闭'}")
    if config.ALLOWED_CHAT_IDS:
        print(f"白名单   : {len(config.ALLOWED_CHAT_IDS)} 个群")

    try:
        cnt = collection_count()
        status = f"{cnt} 条向量记录" if cnt > 0 else "空（请先运行 build_knowledge.py）"
    except Exception:
        status = "未构建（请先运行 build_knowledge.py）"
    print(f"知识库   : {status}")

    # 预热检索器（加载 bge 模型）
    print("\n预热检索器（首次加载 bge 模型需要几秒）...")
    docs = _get_all_docs()
    get_retriever(docs)

    # 注册事件处理器
    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(do_p2_im_message_receive_v1)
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
    ws_client.start()


if __name__ == "__main__":
    main()
