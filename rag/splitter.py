"""
文本分块：先按 Markdown 标题分段，再用 RecursiveCharacterTextSplitter 切块。
"""
from langchain_core.documents import Document
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)

# 优先在中文标点、段落边界处切分。
_SEPARATORS = ["。", "；", "，", "\n\n", "\n", ".", " ", ""]

_header_splitter = MarkdownHeaderTextSplitter(
    headers_to_split_on=[
        ("#", "h1"),
        ("##", "h2"),
        ("###", "h3"),
        ("####", "h4"),
    ],
    strip_headers=False,
)

_char_splitter = RecursiveCharacterTextSplitter(
    chunk_size=600,
    chunk_overlap=80,
    separators=_SEPARATORS,
)


def split_document(doc: Document) -> list[Document]:
    """将转成 Markdown 的飞书文档或工作表先按标题分段，再按字符切块。"""
    try:
        sections = _header_splitter.split_text(doc.page_content)
        for section in sections:
            section.metadata = {**section.metadata, **doc.metadata}
        return _char_splitter.split_documents(sections)
    except Exception:
        return _char_splitter.split_documents([doc])
