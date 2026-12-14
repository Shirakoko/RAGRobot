"""Shared transport for group-message and knowledge-base image analysis."""

import base64
import json
from urllib.parse import urlsplit

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

import config

VISION_MODEL = "deepseek-flash"
JSON_RESPONSE = {"response_format": {"type": "json_object"}}


def vision_llm(client=ChatOpenAI):
    extra = ({"extra_body": {"thinking": {"type": "disabled"}}}
             if urlsplit(config.DEEPSEEK_BASE_URL).hostname == "api.deepseek.com" else {})
    return client(
        model=VISION_MODEL, api_key=config.DEEPSEEK_API_KEY, base_url=config.DEEPSEEK_BASE_URL,
        temperature=0, max_tokens=2400, max_retries=0, timeout=45, **extra,
    )


def image_messages(system: str, payload: dict, images: list[tuple[str, bytes]]) -> list:
    parts = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
    for mime, data in images:
        encoded = base64.b64encode(data).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
    return [SystemMessage(content=system), HumanMessage(content=parts)]
