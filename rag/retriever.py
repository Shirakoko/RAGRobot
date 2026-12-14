"""Build vector and optional BM25 retrievers from one published snapshot."""

from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Any, Callable

import config
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

from rag.doc_images import IMAGE_KIND
from rag.embedder import get_embeddings
from rag.image_assets import ImageAssets
from rag.rows import ActionTable
from rag.store import read_chunks


class _VectorRetriever(BaseRetriever):
    collection: Any
    count: int
    embed_query: Callable[[str], list[float]]
    pool_size: int | None = None
    where: dict | None = None

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        if not self.count:
            return []
        hits = self.collection.query(
            query_embeddings=[self.embed_query(query)], n_results=min(self.pool_size or config.RAG_TOP_K, self.count),
            include=["documents", "metadatas"], **({"where": self.where} if self.where else {}),
        )
        return [Document(id=chunk_id, page_content=text, metadata=meta)
                for chunk_id, text, meta in zip(hits["ids"][0], hits["documents"][0], hits["metadatas"][0])]


class _KeywordRetriever(BaseRetriever):
    index: Any
    documents: list[Document]
    tokenize: Callable[[str], list[str]]
    pool_size: int | None = None

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        scores = self.index.get_scores(self.tokenize(query))
        matches = (index for index, score in enumerate(scores) if score > 0)
        ranked = sorted(matches, key=lambda index: (-scores[index], index))
        return [self.documents[index] for index in ranked[:self.pool_size or config.RAG_TOP_K]]


class _SimpleEnsembleRetriever(BaseRetriever):
    retrievers: list[BaseRetriever]
    limit: int | None = None

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        scores: dict[str, float] = defaultdict(float)
        documents: dict[str, Document] = {}
        for retriever in self.retrievers:
            for rank, doc in enumerate(retriever.invoke(query), 1):
                key = doc.id or f"{doc.metadata['source']}\n{doc.page_content}"
                scores[key] += 0.5 / (60 + rank)
                documents[key] = doc
        return [documents[key] for key in sorted(scores, key=scores.get, reverse=True)[:self.limit or config.RAG_TOP_K]]


_RULE_HEADING = re.compile(r"^(?:\x60)?([A-Z][A-Za-z0-9_]{3,})(?:\x60)?$", re.ASCII)
_INLINE_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.M)


@dataclass
class GroundedRetriever:
    semantic: BaseRetriever
    table: ActionTable
    rules: dict[str, list[Document]]
    images: BaseRetriever | None = None
    image_assets: ImageAssets | None = None

    @classmethod
    def create(cls, semantic: BaseRetriever, documents: list[Document]):
        rules = defaultdict(list)
        documents = [doc for doc in documents if doc.metadata.get("kind") != IMAGE_KIND]
        for doc in documents:
            if doc.metadata.get("kind") == "sheet_row":
                continue
            headings = [doc.metadata.get(f"h{i}", "") for i in (4, 3, 2, 1)]
            nearest = next((h for h in headings if h), "")
            candidates = [h for h in (nearest, *_INLINE_HEADING.findall(doc.page_content)) if h]
            for heading in dict.fromkeys(candidates):
                if match := _RULE_HEADING.fullmatch(heading.strip()):
                    key = match[1].casefold()
                    if doc not in rules[key]:
                        rules[key].append(doc)
        return cls(semantic, ActionTable(documents), dict(rules))

    async def ainvoke(self, query: str) -> list[Document]:
        return await self.semantic.ainvoke(query)


def build_retriever(collection, count: int, *, embed_query=None,
                    image_assets: ImageAssets | None = None) -> GroundedRetriever:
    pool_size = max(1, config.RAG_TOP_K) * 3
    query_embedding = embed_query or (lambda query: get_embeddings().embed_query(query))
    documents = read_chunks(collection) if count else []
    images = [doc for doc in documents if doc.metadata.get("kind") == IMAGE_KIND]
    texts = [doc for doc in documents if doc.metadata.get("kind") != IMAGE_KIND]
    vector = _VectorRetriever(
        collection=collection, count=len(texts), embed_query=query_embedding,
        pool_size=pool_size if config.USE_HYBRID else None, where={"kind": {"$ne": IMAGE_KIND}} if images else None,
    )
    image_vector = (_VectorRetriever(collection=collection, count=len(images), embed_query=query_embedding,
                                     pool_size=8 if config.USE_HYBRID else 4, where={"kind": IMAGE_KIND})
                    if images else None)

    def hybrid(base, rows, pool, limit=None):
        if not config.USE_HYBRID or not rows:
            return base
        import jieba
        from rank_bm25 import BM25L

        def tokenize(text: str) -> list[str]:
            return [token for token in jieba.lcut(text.lower()) if token.strip()]

        # BM25L keeps positive scores for exact hits even with very small corpora.
        bm25 = _KeywordRetriever(index=BM25L([tokenize(doc.page_content) for doc in rows]),
                                 documents=rows, tokenize=tokenize, pool_size=pool)
        return _SimpleEnsembleRetriever(retrievers=[base, bm25], limit=limit)

    retriever = GroundedRetriever.create(hybrid(vector, texts, pool_size), texts)
    retriever.images = hybrid(image_vector, images, 8, 4)
    retriever.image_assets = image_assets
    return retriever
