"""Read explicitly listed Feishu Docs and Sheets with an app tenant token."""

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

import lark_oapi as lark
from langchain_core.documents import Document
from lark_oapi.api.docx.v1 import GetDocumentBlockRequest, GetDocumentRequest, ListDocumentBlockRequest
from lark_oapi.api.drive.v1 import DownloadMediaRequest
from lark_oapi.api.sheets.v3 import GetSpreadsheetRequest, QuerySpreadsheetSheetRequest
from lark_oapi.api.wiki.v2 import GetNodeSpaceRequest
from lark_oapi.core.enum import AccessTokenType, HttpMethod
from lark_oapi.core.exception import ObtainAccessTokenException
from lark_oapi.core.model import BaseRequest
from requests import RequestException

from rag.doc_images import DocxDocument, ImageRef, SkipDocumentGif
from rag.rows import SheetDocument
from utils.feishu_images import MAX_IMAGE_BYTES, image_mime_type


@dataclass(frozen=True)
class SourceLink:
    url: str
    kind: str
    token: str
    sheet_id: str | None = None

    @property
    def can_have_images(self) -> bool:
        return self.kind in {"docx", "wiki"} and self.sheet_id is None


@dataclass(frozen=True)
class ResourceRef:
    kind: str
    token: str
    sheet_id: str | None = None


class FeishuError(RuntimeError):
    def __init__(self, message: str, *, fatal: bool = False, transient: bool = False):
        super().__init__(message)
        self.fatal = fatal
        self.transient = transient


def _source_link(value) -> SourceLink:
    if not isinstance(value, str):
        raise ValueError
    parts = urlsplit(value.strip())
    host = parts.netloc.lower()
    if parts.scheme != "https" or not re.fullmatch(r"(?:[a-z0-9-]+\.)*feishu\.cn", host):
        raise ValueError
    match = re.fullmatch(r"/(docx|wiki|sheets)/([A-Za-z0-9_-]+)/?", parts.path)
    if not match:
        raise ValueError
    kind, token = match.groups()
    selections = parse_qs(parts.query, keep_blank_values=True).get("sheet", []) if kind != "docx" else []
    if selections and (len(selections) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]+", selections[0])):
        raise ValueError
    sheet_id = selections[0] if selections else None
    url = f"https://{host}/{kind}/{token}"
    if sheet_id:
        url += f"?sheet={sheet_id}"
    return SourceLink(url, kind, token, sheet_id)


def load_sources(path: Path) -> list[SourceLink]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取 {path.name}；请从 feishu_sources.example.json 创建清单并检查 JSON 格式。") from exc
    # Accept the old image opt-in field so existing local manifests need no manual migration.
    if (not isinstance(payload, dict) or set(payload) - {"urls", "image_urls"}
            or not isinstance(payload.get("urls"), list)):
        raise ValueError(f'{path.name} 需要 "urls" 数组。')

    sources: dict[str, SourceLink] = {}
    for index, value in enumerate(payload["urls"], 1):
        try:
            link = _source_link(value)
        except ValueError:
            raise ValueError(f"{path.name} 第 {index} 项不是有效的飞书 /docx/、/wiki/ 或 /sheets/ HTTPS 链接。") from None
        sources.setdefault(link.url, link)
    return list(sources.values())


def sources_digest(sources: list[SourceLink]) -> str:
    data = json.dumps([item.url for item in sources], separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def image_source_link(path: Path, url: str) -> SourceLink | None:
    try:
        return next((link for link in load_sources(path) if link.can_have_images and link.url == url), None)
    except ValueError:
        return None


class FeishuDocs:
    def __init__(self, client: Any):
        self.client = client
        self.image_indexer = None

    @classmethod
    def connect(cls, app_id: str, app_secret: str) -> "FeishuDocs":
        if not app_id or not app_secret:
            raise FeishuError("请在 .env 中配置 APP_ID 和 APP_SECRET。", fatal=True)
        return cls(lark.Client.builder().domain(lark.FEISHU_DOMAIN).app_id(app_id)
                   .app_secret(app_secret).timeout(15).log_level(lark.LogLevel.WARNING).build())

    @staticmethod
    def _request(operation: str, call: Callable, request: Any, *, decode=None) -> Any:
        for attempt in range(3):
            try:
                response = call(request)
                if response.success():
                    data = decode(response) if decode else response.data
                    if data is not None:
                        return data
                    raise ValueError("响应缺少 data")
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

    def resolve(self, link: SourceLink) -> ResourceRef:
        if link.kind != "wiki":
            return ResourceRef(link.kind, link.token, link.sheet_id)
        request = GetNodeSpaceRequest.builder().token(link.token).build()
        data = self._request("解析 Wiki 节点", self.client.wiki.v2.space.get_node, request)
        node = data.node
        if node is None or node.obj_type not in {"docx", "sheet"} or not node.obj_token:
            raise FeishuError("该 Wiki 节点不是受支持的普通文档或电子表格。")
        if node.obj_type == "docx" and link.sheet_id:
            raise FeishuError("链接指定了工作表，但该 Wiki 节点是普通文档。")
        return ResourceRef("sheets" if node.obj_type == "sheet" else "docx", node.obj_token, link.sheet_id)

    def fetch(self, resource: ResourceRef, link: SourceLink) -> list[Document]:
        if resource.kind == "sheets":
            return self._fetch_spreadsheet(resource, link)
        document = self._fetch_docx(resource.token, link)
        return [document] if document.page_content.strip() or document.image_chunks else []

    def _fetch_docx(self, document_id: str, link: SourceLink) -> DocxDocument:
        request = GetDocumentRequest.builder().document_id(document_id).build()
        document = self._request("读取文档信息", self.client.docx.v1.document.get, request).document
        if document is None:
            raise FeishuError("飞书未返回文档信息。", transient=True)
        title = _one_line(document.title or "") or "飞书文档"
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
        metadata = {"source": f"feishu/docx/{document_id}.md", "url": link.url, "title": title}
        refs = []
        indexer = self.image_indexer
        content = blocks_to_markdown(blocks, refs if indexer is not None else None)
        images = []
        for ref in refs:
            if image := indexer.index(metadata, document_id, document.revision_id, ref, self.download_image):
                images.append(image)
        return DocxDocument(
            page_content=f"# {title}\n\n{content}" if content else "",
            metadata=metadata, image_chunks=images,
        )

    def download_image(self, media_token: str) -> tuple[str, bytes]:
        request = DownloadMediaRequest.builder().file_token(media_token).build()
        return self._request("下载文档图片", self.client.drive.v1.media.download, request, decode=_media_bytes)

    async def download_live_image(self, media_token: str) -> tuple[str, bytes]:
        request = DownloadMediaRequest.builder().file_token(media_token).build()
        response = await self.client.drive.v1.media.adownload(request)
        return _media_bytes(response)

    async def image_is_current(self, link: SourceLink, meta: dict) -> bool:
        if not link.can_have_images or link.url != meta["url"]:
            return False
        document_id = link.token
        if link.kind == "wiki":
            request = GetNodeSpaceRequest.builder().token(link.token).build()
            result = await self.client.wiki.v2.space.aget_node(request)
            node = result.data.node if result.success() and result.data is not None else None
            if node is None or node.obj_type != "docx":
                return False
            document_id = node.obj_token
        if link.kind not in {"docx", "wiki"} or document_id != meta["document_id"]:
            return False
        request = (GetDocumentBlockRequest.builder().document_id(document_id).block_id(meta["block_id"])
                   .document_revision_id(-1).build())
        result = await self.client.docx.v1.document_block.aget(request)
        block = result.data.block if result.success() and result.data is not None else None
        return (block is not None and block.block_id == meta["block_id"] and block.block_type == 27
                and block.image is not None and block.image.token == meta["media_token"])

    def _fetch_spreadsheet(self, resource: ResourceRef, link: SourceLink) -> list[Document]:
        token = resource.token
        sheets_api = self.client.sheets.v3
        info_request = GetSpreadsheetRequest.builder().spreadsheet_token(token).build()
        spreadsheet = self._request("读取电子表格信息", sheets_api.spreadsheet.get, info_request).spreadsheet
        if spreadsheet is None:
            raise FeishuError("飞书未返回电子表格信息。", transient=True)
        title = _one_line(spreadsheet.title or "") or "飞书电子表格"
        tabs_request = QuerySpreadsheetSheetRequest.builder().spreadsheet_token(token).build()
        tabs = self._request("查询电子表格工作表", sheets_api.spreadsheet_sheet.query, tabs_request).sheets
        if tabs is None:
            raise FeishuError("飞书未返回工作表列表。", transient=True)
        if resource.sheet_id:
            tabs = [tab for tab in tabs if tab.sheet_id == resource.sheet_id]
        # Avoid adding hidden tabs or tabs that are not ordinary grids (e.g. embedded views).
        tabs = [tab for tab in tabs if not tab.hidden and tab.resource_type in {None, "sheet"}]
        if resource.sheet_id and not tabs:
            raise FeishuError("链接指定的工作表不存在、已隐藏或不是普通工作表。")

        result = []
        for tab in tabs:
            if not tab.sheet_id or not re.fullmatch(r"[A-Za-z0-9_-]+", tab.sheet_id) or tab.grid_properties is None:
                raise FeishuError("飞书返回的工作表元数据不完整。", transient=True)
            rows, columns = tab.grid_properties.row_count, tab.grid_properties.column_count
            if type(rows) is not int or type(columns) is not int or rows < 0 or columns < 0:
                raise FeishuError("飞书返回了无效的工作表尺寸。", transient=True)
            records = self._read_sheet_rows(token, tab.sheet_id, rows, columns)
            if not records:
                continue
            tab_title = _one_line(tab.title or "") or "工作表"
            label = f"{title} · {tab_title}"
            result.append(SheetDocument(grid=records,
                page_content=f"# {label}\n\n{_render_sheet_rows(records)}",
                metadata={"source": f"feishu/sheets/{token}/{tab.sheet_id}.md", "title": label,
                          "url": f"{link.url.split('?', 1)[0]}?sheet={tab.sheet_id}"},
            ))
        return result

    def _read_sheet_rows(self, token: str, sheet_id: str, rows: int, columns: int) -> dict[int, dict[int, str]]:
        records: dict[int, dict[int, str]] = {}
        for row in range(1, rows + 1, 200):
            row_end = min(row + 199, rows)
            for col in range(1, columns + 1, 50):
                col_end = min(col + 49, columns)
                cell_range = f"{sheet_id}!{_column_name(col)}{row}:{_column_name(col_end)}{row_end}"
                # Sheets v2 values reads are not generated in the Python SDK.
                request = (BaseRequest.builder().http_method(HttpMethod.GET)
                           .uri("/open-apis/sheets/v2/spreadsheets/:spreadsheet_token/values/:range")
                           .token_types({AccessTokenType.TENANT}).paths({"spreadsheet_token": token, "range": cell_range})
                           .queries([("valueRenderOption", "FormattedValue")]).build())
                values = self._request("读取工作表单元格", self.client.request, request, decode=_sheet_values)
                if len(values) > row_end - row + 1 or any(len(line) > col_end - col + 1 for line in values):
                    raise FeishuError("飞书返回的单元格超出请求范围。", transient=True)
                for row_number, line in enumerate(values, row):
                    for column, value in enumerate(line, col):
                        text = _one_line(_cell_text(value))
                        if text:
                            records.setdefault(row_number, {})[column] = text
        return records


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _media_bytes(response) -> tuple[str, bytes]:
    if not response.success() or response.file is None:
        raise FeishuError("飞书未返回图片素材。")
    with response.file as stream:
        data = stream.read(MAX_IMAGE_BYTES + 1)
    if data.startswith((b"GIF87a", b"GIF89a")):
        raise SkipDocumentGif
    if len(data) > MAX_IMAGE_BYTES:
        raise FeishuError("文档图片超过 8 MiB。")
    if mime := image_mime_type(data):
        return mime, data
    raise FeishuError("文档图片不是 JPEG、PNG 或 WebP。")


def _sheet_values(response) -> list:
    body = json.loads(response.raw.content)
    data = body.get("data") if isinstance(body, dict) else None
    value_range = data.get("valueRange") if isinstance(data, dict) else None
    if not isinstance(value_range, dict) or ("values" not in value_range and not value_range.get("range")):
        raise ValueError("响应缺少 valueRange")
    values = value_range.get("values")
    if values is None:
        return []
    if not isinstance(values, list) or not all(isinstance(row, list) for row in values):
        raise ValueError("单元格响应不是二维数组")
    return values


def _column_name(number: int) -> str:
    name = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        name = chr(65 + remainder) + name
    return name


def _cell_text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "".join(_cell_text(part) for part in value)
    if isinstance(value, dict) and value.get("type") in {"text", "url"}:
        text = value.get("text")
        return text if isinstance(text, str) else ""
    return ""


def _render_sheet_rows(records: dict[int, dict[int, str]]) -> str:
    header_number = min(records)
    headers = records[header_number]
    lines = []
    for number, cells in sorted(records.items()):
        fields = []
        for column, text in sorted(cells.items()):
            col_name = _column_name(column)
            if number == header_number or column not in headers:
                label = col_name
            else:
                label = f"{headers[column][:80]}（{col_name}）"
            fields.append(f"{label}：{text}")
        lines.append(f"第 {number} 行：" + "；".join(fields))
    return "\n".join(lines)


def _text(field: Any) -> str:
    return "".join(
        (element.text_run.content or "")
        for element in (getattr(field, "elements", None) or [])
        if element.text_run is not None
    ).strip()


def blocks_to_markdown(blocks: list, images: list[ImageRef] | None = None) -> str:
    by_id = {block.block_id: block for block in blocks if block.block_id}
    root = next((block for block in by_id.values() if block.block_type == 1), None)
    if root is None:
        raise FeishuError("飞书正文缺少根块。", transient=True)
    visited = set()
    headings: dict[int, str] = {}
    nearby = ""

    def render(block_id: str) -> str:
        nonlocal nearby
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
            for field in ("source_synced", "reference_synced", "reference_base", "sheet", "bitable", "file", "wiki_catalog", "sub_page_list")
        ):
            return ""  # External/synced content is not part of the allowlist.
        image = getattr(block, "image", None)
        if kind == 27 or image is not None:
            if images is not None and kind == 27:
                caption = getattr(getattr(image, "caption", None), "content", None) or ""
                images.append(ImageRef(block_id, getattr(image, "token", None) or "",
                                       " / ".join(headings.values())[:250], nearby, _one_line(caption)[:240]))
            return ""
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
            if images is not None and value:
                headings_keys = [level for level in headings if level >= kind]
                for level in headings_keys:
                    del headings[level]
                headings[kind] = _one_line(value)
                nearby = ""
        else:
            field_prefix = {2: ("text", ""), 12: ("bullet", "- "), 13: ("ordered", "1. "),
                            14: ("code", ""), 15: ("quote", "> "), 17: ("todo", "- ")}.get(kind)
            if field_prefix:
                field, prefix = field_prefix
                value = _text(getattr(block, field))
                line = prefix + value if value else ""
                if images is not None and value:
                    nearby = _one_line(value)[:300]
        return "\n\n".join(filter(None, [line, *(render(child) for child in children)]))

    return render(root.block_id)
