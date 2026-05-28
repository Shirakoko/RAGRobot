"""
RAG Pipeline：检索 → 格式化上下文 → DeepSeek LLM → 回答。
"""
from __future__ import annotations

import json
from pathlib import Path

from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

import config
from rag.retriever import get_retriever


def _load_doc_link_map() -> dict[str, str]:
    if config.DOC_LINK_MAP_FILE.exists():
        try:
            return json.loads(config.DOC_LINK_MAP_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


_DOC_LINK_MAP: dict[str, str] = _load_doc_link_map()


def _build_doc_links_block() -> str:
    if not _DOC_LINK_MAP:
        return ""
    lines = [
        f"- {Path(f).stem}：{url}" for f, url in _DOC_LINK_MAP.items()
    ]
    return (
        "[可用文档链接]\n"
        "如果回答中提到了以下文档，请直接用 Markdown 超链接格式引用，"
        "例如 [文档名](链接)。不要在回答末尾单独列出参考列表。\n"
        + "\n".join(lines)
    )


def _format_context(docs: list[Document]) -> str:
    """将检索结果格式化为 LLM 可读的上下文块。"""
    parts: list[str] = []
    total = 0
    for doc in docs:
        block = doc.page_content.strip()
        if not block:
            continue
        if total + len(block) > config.RAG_CONTEXT_MAX_CHARS:
            break
        parts.append(block)
        total += len(block)
    return "\n\n---\n".join(parts)


def _build_system_prompt(context: str) -> str:
    persona = config.BOT_PERSONA.strip()
    persona_block = f"[人格设定]\n{persona}\n" if persona else ""
    doc_links = _build_doc_links_block()

    if not context:
        base = "你是一个专业的助手，帮助用户解答问题。请用简洁、清晰的语言回答。"
        return "\n\n".join(filter(None, [persona_block, base, doc_links]))

    return "\n".join(filter(None, [
        persona_block,
        "你是项目专属答疑助手。",
        "请严格基于提供的知识库内容回答，不要编造文档中不存在的事实。",
        "如果知识库信息不足，直接用你自身的知识回答，但要明确指出哪些是知识库内容，哪些是你自身的知识。",
        "回答以结论和可执行步骤为主，但言语风格须贴合人格设定。",
        doc_links,
        "",
        "[以下是相关知识库内容，请基于此回答]",
        context,
    ]))


def get_llm() -> ChatOpenAI:
    return ChatOpenAI(
        model=config.DEEPSEEK_MODEL,
        api_key=config.DEEPSEEK_API_KEY,
        base_url=config.DEEPSEEK_BASE_URL,
        temperature=1.0,
        max_tokens=2000,
    )


async def rag_answer(
    user_message: str,
    history: list[dict],
    all_docs: list[Document] | None = None,
) -> str:
    """
    完整 RAG 流程：检索 → 组装 prompt → LLM。
    history: [{"role": "user"|"assistant", "content": "..."}]
    """
    retriever = get_retriever(all_docs)
    retrieved_docs = await retriever.ainvoke(user_message)
    context = _format_context(retrieved_docs)

    system_prompt = _build_system_prompt(context)
    messages = [SystemMessage(content=system_prompt)]

    for turn in history:
        if turn["role"] == "user":
            messages.append(HumanMessage(content=turn["content"]))
        else:
            messages.append(AIMessage(content=turn["content"]))
    messages.append(HumanMessage(content=user_message))

    llm = get_llm()
    response = await llm.ainvoke(messages)
    usage = response.usage_metadata
    if usage:
        print(
            f"[DeepSeek tokens] "
            f"input={usage.get('input_tokens', '?')}  "
            f"output={usage.get('output_tokens', '?')}  "
            f"total={usage.get('total_tokens', '?')}"
        )
    return response.content
