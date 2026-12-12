"""Answer from the published snapshot and cite the sources actually used."""

import re
from urllib.parse import urlsplit

from langchain_openai import ChatOpenAI

import config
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


async def rag_answer(user_message: str, history: list[dict], retriever: GroundedRetriever, *, quoted: str = "") -> str:
    result = await answer_grounded(user_message, history, retriever, quoted=quoted, get_llm=get_llm)
    return with_sources(result.body, result.sources)
