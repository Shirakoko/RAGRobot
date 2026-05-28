"""
文档加载：扫描 knowledge/ 目录，加载 .md / .txt / .csv 文件。
"""
import csv
import io
import os
from pathlib import Path

from langchain_core.documents import Document


def _csv_to_text(raw: str) -> str:
    """把 CSV 转成"列名: 值；列名: 值"格式的自然语言，对应原 csvToText()。"""
    reader = csv.reader(io.StringIO(raw.replace("\r\n", "\n").replace("\r", "\n")))
    rows = list(reader)
    if not rows:
        return ""
    headers = [h.strip() for h in rows[0]]
    lines = []
    for row in rows[1:]:
        parts = [
            f"{headers[j] if j < len(headers) else j}: {cell.strip()}"
            for j, cell in enumerate(row)
            if cell.strip()
        ]
        if parts:
            lines.append("；".join(parts))
    return "\n".join(lines)


def load_documents(knowledge_dir: Path) -> list[Document]:
    """
    递归扫描 knowledge_dir，返回 Document 列表。
    每个 Document.metadata["source"] 是相对于 knowledge_dir 的路径（正斜杠）。
    """
    docs: list[Document] = []
    knowledge_dir = Path(knowledge_dir)

    for abs_path in sorted(knowledge_dir.rglob("*")):
        if not abs_path.is_file():
            continue
        rel = abs_path.relative_to(knowledge_dir).as_posix()
        if rel == "README.md":
            continue
        ext = abs_path.suffix.lower()
        if ext not in (".md", ".txt", ".csv"):
            continue

        raw = abs_path.read_text(encoding="utf-8", errors="replace")
        content = _csv_to_text(raw) if ext == ".csv" else raw

        if content.strip():
            docs.append(Document(page_content=content, metadata={"source": rel}))

    return docs
