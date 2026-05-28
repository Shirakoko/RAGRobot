"""
检索器：纯向量检索 或 混合检索（向量 + BM25）。
通过 config.USE_HYBRID 控制。
"""
from __future__ import annotations

from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

import config
from rag.store import get_vectorstore


def _build_vector_retriever() -> BaseRetriever:
    vs = get_vectorstore()
    return vs.as_retriever(
        search_type="similarity",
        search_kwargs={"k": config.RAG_TOP_K},
    )


class _SimpleEnsembleRetriever(BaseRetriever):
    """Minimal RRF ensemble: vector + BM25, no external dependency."""

    retrievers: list
    weights: list[float]

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        from collections import defaultdict

        # collect per-retriever results
        all_results: list[list[Document]] = []
        for r in self.retrievers:
            try:
                docs = r.invoke(query)
            except Exception:
                docs = r.get_relevant_documents(query)
            all_results.append(docs)

        # RRF fusion
        scores: dict[str, float] = defaultdict(float)
        doc_map: dict[str, Document] = {}
        k = 60  # RRF constant
        for retriever_docs, weight in zip(all_results, self.weights):
            for rank, doc in enumerate(retriever_docs):
                key = doc.page_content
                scores[key] += weight * (1.0 / (k + rank + 1))
                doc_map[key] = doc

        ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        return [doc_map[key] for key, _ in ranked[:config.RAG_TOP_K]]


def _build_hybrid_retriever(all_docs: list[Document]) -> BaseRetriever:
    """EnsembleRetriever = 向量检索 + BM25，RRF 融合。"""
    from langchain_community.retrievers import BM25Retriever

    vector_retriever = _build_vector_retriever()
    bm25_retriever = BM25Retriever.from_documents(all_docs, k=config.RAG_TOP_K)

    w = config.HYBRID_VECTOR_WEIGHT
    return _SimpleEnsembleRetriever(
        retrievers=[vector_retriever, bm25_retriever],
        weights=[w, 1.0 - w],
    )


# 模块级缓存：避免每次请求重新构建 BM25 索引
_retriever_cache: BaseRetriever | None = None


def get_retriever(all_docs: list[Document] | None = None) -> BaseRetriever:
    """
    返回配置好的检索器。
    - USE_HYBRID=true 时需要传入 all_docs（BM25 需要全量文档）。
    - 纯向量模式不需要 all_docs。
    """
    global _retriever_cache
    if _retriever_cache is not None:
        return _retriever_cache

    if config.USE_HYBRID and all_docs:
        print("[Retriever] 混合检索模式（向量 + BM25）")
        _retriever_cache = _build_hybrid_retriever(all_docs)
    else:
        print("[Retriever] 纯向量检索模式")
        _retriever_cache = _build_vector_retriever()

    return _retriever_cache


def reset_retriever() -> None:
    """知识库重建后调用，清除缓存。"""
    global _retriever_cache
    _retriever_cache = None
