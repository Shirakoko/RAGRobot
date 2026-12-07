"""Build vector and optional BM25 retrievers from one published snapshot."""

from collections import defaultdict
from typing import Any, Callable

import config
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

from rag.embedder import get_embeddings
from rag.store import read_chunks


class _VectorRetriever(BaseRetriever):
    collection: Any
    count: int
    embed_query: Callable[[str], list[float]]

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        if not self.count:
            return []
        hits = self.collection.query(
            query_embeddings=[self.embed_query(query)], n_results=min(config.RAG_TOP_K, self.count),
            include=["documents", "metadatas"],
        )
        return [Document(id=chunk_id, page_content=text, metadata=meta)
                for chunk_id, text, meta in zip(hits["ids"][0], hits["documents"][0], hits["metadatas"][0])]


class _KeywordRetriever(BaseRetriever):
    index: Any
    documents: list[Document]
    tokenize: Callable[[str], list[str]]

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        scores = self.index.get_scores(self.tokenize(query))
        matches = (index for index, score in enumerate(scores) if score > 0)
        ranked = sorted(matches, key=lambda index: (-scores[index], index))
        return [self.documents[index] for index in ranked[:config.RAG_TOP_K]]


class _SimpleEnsembleRetriever(BaseRetriever):
    retrievers: list[BaseRetriever]
    weights: list[float]

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        scores: dict[str, float] = defaultdict(float)
        documents: dict[str, Document] = {}
        for retriever, weight in zip(self.retrievers, self.weights):
            if not weight:
                continue
            for rank, doc in enumerate(retriever.invoke(query), 1):
                key = doc.id or f"{doc.metadata['source']}\n{doc.page_content}"
                scores[key] += weight / (60 + rank)
                documents[key] = doc
        return [documents[key] for key in sorted(scores, key=scores.get, reverse=True)[:config.RAG_TOP_K]]


def build_retriever(collection, count: int, *, embed_query=None) -> BaseRetriever:
    vector = _VectorRetriever(
        collection=collection, count=count,
        embed_query=embed_query or (lambda query: get_embeddings().embed_query(query)),
    )
    if not config.USE_HYBRID or not count:
        return vector

    import jieba
    from rank_bm25 import BM25L

    def tokenize(text: str) -> list[str]:
        return [token for token in jieba.lcut(text.lower()) if token.strip()]

    documents = read_chunks(collection)
    # BM25L keeps positive scores for exact hits even with very small corpora.
    bm25 = _KeywordRetriever(index=BM25L([tokenize(doc.page_content) for doc in documents]),
                             documents=documents, tokenize=tokenize)
    weight = config.HYBRID_VECTOR_WEIGHT
    return _SimpleEnsembleRetriever(retrievers=[vector, bm25], weights=[weight, 1 - weight])
