"""
Chroma 向量库读写。
"""
from functools import lru_cache
from pathlib import Path

from langchain_chroma import Chroma
from langchain_core.documents import Document

import config
from rag.embedder import get_embeddings

COLLECTION_NAME = "knowledge_raw"


@lru_cache(maxsize=1)
def get_vectorstore() -> Chroma:
    """返回持久化的 Chroma 实例（懒加载，进程内单例）。"""
    config.CHROMA_DIR.mkdir(parents=True, exist_ok=True)
    return Chroma(
        collection_name=COLLECTION_NAME,
        embedding_function=get_embeddings(),
        persist_directory=str(config.CHROMA_DIR),
    )


def upsert_documents(chunks: list[Document]) -> None:
    """向 Chroma 中增量写入 chunks（按 source+内容 hash 做 id 去重）。"""
    import hashlib

    vs = get_vectorstore()
    ids = [
        hashlib.md5(
            f"{c.metadata.get('source','')}::{c.page_content}".encode()
        ).hexdigest()
        for c in chunks
    ]
    vs.add_documents(chunks, ids=ids)


def delete_by_source(source: str) -> None:
    """删除指定 source 的所有 chunk（用于文件更新前清理旧数据）。"""
    vs = get_vectorstore()
    vs.delete(where={"source": source})


def get_all_sources() -> set[str]:
    """返回向量库中所有已有的 source 集合。"""
    vs = get_vectorstore()
    col = vs._collection
    result = col.get(include=["metadatas"])
    return {m.get("source", "") for m in result["metadatas"]}


def collection_count() -> int:
    vs = get_vectorstore()
    return vs._collection.count()
