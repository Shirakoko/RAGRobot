"""Read explicitly listed Feishu Docx documents through the app's tenant token."""

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import lark_oapi as lark
from langchain_core.documents import Document
from lark_oapi.api.docx.v1 import GetDocumentRequest, ListDocumentBlockRequest
from lark_oapi.api.wiki.v2 import GetNodeSpaceRequest
from lark_oapi.core.exception import ObtainAccessTokenException
from requests import RequestException


@dataclass(frozen=True)
class SourceLink:
    url: str
    kind: str
    token: str


class FeishuError(RuntimeError):
    def __init__(self, message: str, *, fatal: bool = False, transient: bool = False):
        super().__init__(message)
        self.fatal = fatal
        self.transient = transient


def load_sources(path: Path) -> list[SourceLink]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取 {path.name}；请从 feishu_sources.example.json 创建清单并检查 JSON 格式。") from exc
    if not isinstance(payload, dict) or set(payload) != {"urls"} or not isinstance(payload["urls"], list):
        raise ValueError(f'{path.name} 的格式必须是 {{"urls": [...]}}。')

    sources: dict[str, SourceLink] = {}
    for index, value in enumerate(payload["urls"], 1):
        try:
            if not isinstance(value, str):
                raise ValueError
            parts = urlsplit(value.strip())
            host = parts.netloc.lower()
            if parts.scheme != "https" or not re.fullmatch(r"(?:[a-z0-9-]+\.)*feishu\.cn", host):
                raise ValueError
            match = re.fullmatch(r"/(docx|wiki)/([A-Za-z0-9_-]+)/?", parts.path)
            if not match:
                raise ValueError
        except ValueError:
            raise ValueError(f"{path.name} 第 {index} 项不是有效的飞书 /docx/ 或 /wiki/ HTTPS 链接。") from None
        kind, token = match.groups()
        url = f"https://{host}/{kind}/{token}"
        sources.setdefault(url, SourceLink(url, kind, token))
    return list(sources.values())


def sources_digest(sources: list[SourceLink]) -> str:
    data = json.dumps([item.url for item in sources], separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


class FeishuDocs:
    def __init__(self, client: Any):
        self.client = client

    @classmethod
    def connect(cls, app_id: str, app_secret: str) -> "FeishuDocs":
        if not app_id or not app_secret:
            raise FeishuError("请在 .env 中配置 APP_ID 和 APP_SECRET。", fatal=True)
        return cls(lark.Client.builder().domain(lark.FEISHU_DOMAIN).app_id(app_id)
                   .app_secret(app_secret).timeout(15).log_level(lark.LogLevel.WARNING).build())

    @staticmethod
    def _request(operation: str, call: Callable, request: Any) -> Any:
        for attempt in range(3):
            try:
                response = call(request)
                if response.success() and response.data is not None:
                    return response.data
                code = response.code
                status = getattr(response.raw, "status_code", None)
                message = f"{operation}失败 (HTTP {status or '未知'}, Feishu {code})"
                log_id = response.get_log_id()
                if log_id:
                    message += f"，请求 ID: {log_id}"
                if status == 401 or code in {99991661, 99991663, 99991664, 99991665, 99991668, 99991672}:
                    raise FeishuError(message + "；检查飞书应用鉴权与 API 权限。", fatal=True)
                transient = status in {408, 429} or (status is not None and status >= 500) or code == 99991400
                error = FeishuError(message, transient=transient)
            except ObtainAccessTokenException:
                raise FeishuError("无法获取飞书应用访问令牌，请检查应用凭证及发布状态。", fatal=True) from None
            except (RequestException, ValueError) as exc:
                # JSON decoding also fails for non-JSON gateway responses.
                error = FeishuError(f"{operation}请求失败 ({type(exc).__name__})", transient=True)
            if not error.transient or attempt == 2:
                raise error
            time.sleep(2 ** attempt)

    def resolve(self, link: SourceLink) -> str:
        if link.kind == "docx":
            return link.token
        request = GetNodeSpaceRequest.builder().token(link.token).build()
        data = self._request("解析 Wiki 节点", self.client.wiki.v2.space.get_node, request)
        node = data.node
        if node is None or node.obj_type != "docx" or not node.obj_token:
            raise FeishuError("该 Wiki 节点不是受支持的普通 Docx 文档。")
        return node.obj_token

    def fetch(self, document_id: str, link: SourceLink) -> Document:
        request = GetDocumentRequest.builder().document_id(document_id).build()
        document = self._request("读取文档信息", self.client.docx.v1.document.get, request).document
        if document is None:
            raise FeishuError("飞书未返回文档信息。", transient=True)
        title = " ".join((document.title or "飞书文档").split()) or "飞书文档"
        blocks = []
        seen = set()
        page_token = None
        while True:
            builder = ListDocumentBlockRequest.builder().document_id(document_id).page_size(200)
            if document.revision_id is not None:
                builder.document_revision_id(document.revision_id)
            if page_token:
                builder.page_token(page_token)
            data = self._request("读取文档正文", self.client.docx.v1.document_block.list, builder.build())
            blocks.extend(data.items or [])
            if not data.has_more:
                break
            page_token = data.page_token
            if not page_token or page_token in seen:
                raise FeishuError("飞书返回了无效的正文分页游标。", transient=True)
            seen.add(page_token)
        content = blocks_to_markdown(blocks)
        return Document(
            page_content=f"# {title}\n\n{content}" if content else "",
            metadata={"source": f"feishu/docx/{document_id}.md", "url": link.url, "title": title},
        )


def _text(field: Any) -> str:
    return "".join(
        (element.text_run.content or "")
        for element in (getattr(field, "elements", None) or [])
        if element.text_run is not None
    ).strip()


def blocks_to_markdown(blocks: list) -> str:
    by_id = {block.block_id: block for block in blocks if block.block_id}
    root = next((block for block in by_id.values() if block.block_type == 1), None)
    if root is None:
        raise FeishuError("飞书正文缺少根块。", transient=True)
    visited = set()

    def render(block_id: str) -> str:
        if block_id in visited:
            return ""
        block = by_id.get(block_id)
        if block is None:
            raise FeishuError("飞书正文缺少子块，可能未完整读取。", transient=True)
        visited.add(block_id)
        children = block.children or []
        kind = block.block_type or 0
        if kind in {18, 22, 23, 25, 26, 33, 37, 49, 50} or any(
            getattr(block, field, None) is not None
            for field in ("source_synced", "reference_synced", "reference_base", "sheet", "bitable", "file", "image", "wiki_catalog", "sub_page_list")
        ):
            return ""  # External/synced content is not part of the allowlist.
        if kind == 31 and block.table is not None:
            table = block.table
            cells = table.cells or children
            width = getattr(table.property, "column_size", None) or 1
            values = [" / ".join(render(cell).splitlines()).strip(" / ").replace("|", r"\|") for cell in cells]
            if not any(values):
                return ""
            values.extend([""] * (-len(values) % width))
            rows = ["| " + " | ".join(values[i:i + width]) + " |" for i in range(0, len(values), width)]
            rows.insert(1, "| " + " | ".join(["---"] * width) + " |")
            return "\n".join(rows)

        line = ""
        if 3 <= kind <= 11:
            value = _text(getattr(block, f"heading{kind - 2}"))
            line = f"{'#' * min(kind - 1, 6)} {value}" if value else ""
        else:
            field_prefix = {2: ("text", ""), 12: ("bullet", "- "), 13: ("ordered", "1. "),
                            14: ("code", ""), 15: ("quote", "> "), 17: ("todo", "- ")}.get(kind)
            if field_prefix:
                field, prefix = field_prefix
                value = _text(getattr(block, field))
                line = prefix + value if value else ""
        return "\n\n".join(filter(None, [line, *(render(child) for child in children)]))

    return render(root.block_id)
