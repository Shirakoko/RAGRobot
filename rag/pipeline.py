"""Answer from the published snapshot and cite the sources actually used."""

import re
from urllib.parse import urlsplit

from langchain_openai import ChatOpenAI

import config
from rag.doc_images import IMAGE_KIND, answer_from_images, asks_about_image
from rag.feishu import FeishuDocs, image_source_link
from rag.grounded import answer_grounded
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
    api = None

    def source(doc):
        if doc.metadata.get("kind") == IMAGE_KIND and isinstance(url := doc.metadata.get("url"), str):
            return image_source_link(config.FEISHU_SOURCES_FILE, url)
        return None

    async def current(doc):
        nonlocal api
        if not (link := source(doc)):
            return False
        if api is None:
            api = FeishuDocs.connect(config.APP_ID, config.APP_SECRET)
        return await api.image_is_current(link, doc.metadata)

    async def download(doc):
        return await api.download_live_image(doc.metadata["media_token"])

    answer = await answer_from_images(question, query, retriever.images, listed=source, current=current,
                                      download=download, get_llm=get_llm)
    return with_sources(*answer) if answer else None


async def rag_answer(user_message: str, history: list[dict], retriever: GroundedRetriever, *, quoted: str = "",
                     document_images: bool = False, search_query: str = "") -> str:
    images_enabled = document_images and retriever.images is not None
    picture_question = f"{user_message}\n检索主题：{search_query}" if search_query else user_message
    explicit = images_enabled and asks_about_image(picture_question)
    if explicit and (reply := await _image_answer(picture_question, picture_question, retriever)):
        return reply
    result = await answer_grounded(user_message, history, retriever, quoted=quoted, get_llm=get_llm,
                                   search_query=search_query)
    if images_enabled and not explicit and result.route == "document" and not result.used:
        if reply := await _image_answer(picture_question, result.query or user_message, retriever):
            return reply
    return with_sources(result.body, result.sources)
