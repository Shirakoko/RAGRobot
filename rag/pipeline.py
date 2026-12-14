"""Answer from the published snapshot and cite the sources actually used."""

import asyncio
import contextlib
import re
from urllib.parse import urlsplit

from langchain_openai import ChatOpenAI

import config
from rag.doc_images import IMAGE_KIND, answer_from_images
from rag.feishu import image_source_link
from rag.grounded import answer_grounded
from rag.intent import KnowledgeIntent
from rag.retriever import GroundedRetriever


def get_llm() -> ChatOpenAI:
    # DeepSeek V4 can spend the entire completion budget on internal reasoning
    # before writing the small JSON response. This path selects and checks evidence.
    extra = ({"extra_body": {"thinking": {"type": "disabled"}}}
             if urlsplit(config.DEEPSEEK_BASE_URL).hostname == "api.deepseek.com"
             and config.DEEPSEEK_MODEL.startswith("deepseek-v4") else {})
    return ChatOpenAI(
        model=config.DEEPSEEK_MODEL, api_key=config.DEEPSEEK_API_KEY, base_url=config.DEEPSEEK_BASE_URL,
        temperature=0, max_tokens=2400, max_retries=0, timeout=100, **extra,
    )


def _source_links(sources: dict[str, str]) -> str:
    def label(title: str) -> str:
        return re.sub(r"([\\\[\]`*_<>])", r"\\\1", title)

    return "、".join(f"[{label(title)}]({url})" for url, title in sources.items())


def with_sources(reply: str, sources: dict[str, str]) -> str:
    return f"{reply}\n\n来源：{_source_links(sources)}" if sources else reply


def _prefer_label(current: str, label: str) -> str:
    if not current or label.startswith(current):
        return label
    if current.startswith(label) or label in current:
        return current
    return f"{current}、{label}"


def _combine(result, image: tuple[str, dict[str, str]] | None) -> str:
    """Cite text and originals from the same question. Neither modality waits for the other to miss."""
    if not image:
        return with_sources(result.body, result.sources)
    image_body, image_sources = image
    if not result.used:
        return with_sources(image_body, image_sources)
    detail = image_body.split("\n", 1)[1] if image_body.startswith("据原图：\n") else image_body
    fresh = [line for line in detail.split("\n") if line and line not in result.body]
    if not fresh:
        return with_sources(result.body, result.sources)
    sources = dict(result.sources)
    for url, label in image_sources.items():
        sources[url] = _prefer_label(sources.get(url, ""), label)
    return with_sources(f"{result.body}\n据原图：\n" + "\n".join(fresh), sources)


async def _image_claims(question: str, query: str, retriever: GroundedRetriever):
    def source(doc):
        if doc.metadata.get("kind") == IMAGE_KIND and isinstance(url := doc.metadata.get("url"), str):
            return image_source_link(config.FEISHU_SOURCES_FILE, url)
        return None

    return await answer_from_images(question, query, retriever.images, listed=source,
                                    assets=retriever.image_assets)


async def rag_answer(user_message: str, history: list[dict], retriever: GroundedRetriever, *, intent: KnowledgeIntent,
                     quoted: str = "",
                     document_images: bool = False, search_query: str = "") -> str:
    images_enabled = document_images and retriever.images is not None and retriever.image_assets is not None
    image_task = None

    def start_image_search(query: str) -> None:
        nonlocal image_task
        if image_task is None and query.strip():
            image_task = asyncio.create_task(_image_claims(user_message, query, retriever))

    try:
        result = await answer_grounded(
            user_message, history, retriever, quoted=quoted, get_llm=get_llm, intent=intent,
            search_query=search_query,
            start_image_search=start_image_search if images_enabled and intent.action is None else None,
        )
    except BaseException:
        if image_task:
            image_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await image_task
        raise
    if image_task is None and images_enabled and intent.action is None and result.route == "document":
        query = result.query or search_query or user_message
        if query.strip():
            image_task = asyncio.create_task(_image_claims(user_message, query, retriever))
    if image_task and result.route != "document":
        image_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await image_task
        image_task = None
    return _combine(result, await image_task if image_task else None)
