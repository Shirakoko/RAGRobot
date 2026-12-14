"""Answer from the published snapshot and cite the sources actually used."""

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


async def _image_answer(question: str, query: str, retriever: GroundedRetriever) -> str | None:
    def source(doc):
        if doc.metadata.get("kind") == IMAGE_KIND and isinstance(url := doc.metadata.get("url"), str):
            return image_source_link(config.FEISHU_SOURCES_FILE, url)
        return None

    answer = await answer_from_images(question, query, retriever.images, listed=source,
                                      assets=retriever.image_assets)
    return with_sources(*answer) if answer else None


async def rag_answer(user_message: str, history: list[dict], retriever: GroundedRetriever, *, intent: KnowledgeIntent,
                     quoted: str = "",
                     document_images: bool = False, search_query: str = "") -> str:
    images_enabled = document_images and retriever.images is not None and retriever.image_assets is not None
    result = await answer_grounded(user_message, history, retriever, quoted=quoted, get_llm=get_llm,
                                   intent=intent, search_query=search_query)
    # prefer_images only marks the question; a cited document answer stays in front of the originals.
    if images_enabled and intent.action is None and result.route == "document" and not result.used:
        query = user_message if intent.prefer_images else (result.query or search_query or user_message)
        if reply := await _image_answer(user_message, query, retriever):
            return reply
    return with_sources(result.body, result.sources)
