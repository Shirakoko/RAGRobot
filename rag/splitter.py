"""
文本分块：先按 Markdown 标题分段，再用 RecursiveCharacterTextSplitter 切块。
"""
from langchain_core.documents import Document
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)

# 优先在中文标点、段落边界处切分，对应原 findSplitPos 的优先级顺序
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
    length_function=len,
)


def split_documents(docs: list[Document]) -> list[Document]:
    """先按标题分段保护表格，再切成 ≤600 字符的 chunk。"""
    chunks: list[Document] = []
    for doc in docs:
        source = doc.metadata.get("source", "")
        # Markdown 文件先按标题切，非 md 直接字符分块
        if source.endswith(".md") or source.endswith(".txt"):
            try:
                header_chunks = _header_splitter.split_text(doc.page_content)
                # header_splitter 返回的是 Document，继承父文档的 source
                for hc in header_chunks:
                    hc.metadata["source"] = source
                sub = _char_splitter.split_documents(header_chunks)
            except Exception:
                sub = _char_splitter.split_documents([doc])
        else:
            sub = _char_splitter.split_documents([doc])

        for c in sub:
            c.metadata["source"] = source
        chunks.extend(sub)

    return chunks
