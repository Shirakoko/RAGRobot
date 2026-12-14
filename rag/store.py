"""Local Feishu-only Chroma snapshots; publish by atomically replacing the pointer."""

import hashlib
import json
import os
import re
import shutil
import tempfile
import warnings
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

import chromadb
from langchain_core.documents import Document

from rag.doc_images import IMAGE_KIND, CachedImage, DocxDocument
from rag.image_assets import IMAGE_ASSET, ImageAssets
from rag.rows import SheetDocument, row_documents
from rag.splitter import split_document

COLLECTION = re.compile(r"knowledge_feishu_[a-f0-9]{32}")
IMAGE_SUFFIX = ".images"
BATCH_SIZE = 128


@dataclass(frozen=True)
class SourceState:
    digest: str
    url: str
    chunks: int


@dataclass(frozen=True)
class Snapshot:
    collection: str
    sources_digest: str
    embedding_model: str
    sources: dict[str, SourceState]

    @property
    def count(self) -> int:
        return sum(source.chunks for source in self.sources.values())


class SnapshotStore:
    def __init__(self, directory: Path):
        self.directory = directory
        self.pointer = directory / "active.json"
        self._client = None

    @property
    def client(self):
        if self._client is None:
            self._client = chromadb.PersistentClient(path=str(self.directory))
        return self._client

    def active(self) -> Snapshot | None:
        try:
            raw = json.loads(self.pointer.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        try:
            raw.pop("version", None)
            raw["sources"] = {key: SourceState(**value) for key, value in raw["sources"].items()}
            snapshot = Snapshot(**raw)
            if not COLLECTION.fullmatch(snapshot.collection) or any(
                type(state.chunks) is not int or state.chunks <= 0 for state in snapshot.sources.values()
            ):
                raise ValueError
        except (TypeError, AttributeError, KeyError, ValueError) as exc:
            raise ValueError("本地飞书索引状态无效，请检查 active.json。") from exc
        return snapshot

    def open_active(self, sources_digest: str, embedding_model: str) -> tuple[Snapshot, Any]:
        snapshot = self.active()
        if snapshot is None:
            raise ValueError("没有已发布的知识库，请先运行构建知识库脚本。")
        if snapshot.sources_digest != sources_digest or snapshot.embedding_model != embedding_model:
            raise ValueError("没有与当前飞书链接清单和模型匹配的索引，请先运行构建知识库脚本。")
        collection = self.open(snapshot)
        if collection.count() != snapshot.count:
            raise ValueError("已发布的飞书索引记录数与清单不匹配，请重新构建。")
        return snapshot, collection

    def open(self, snapshot: Snapshot):
        return self.client.get_collection(snapshot.collection, embedding_function=None)

    def images(self, snapshot: Snapshot) -> ImageAssets:
        return self._images(snapshot.collection)

    def _images(self, collection: str) -> ImageAssets:
        if not COLLECTION.fullmatch(collection):
            raise ValueError("无效的知识库快照名称")
        return ImageAssets(self.directory / f"{collection}{IMAGE_SUFFIX}")

    @contextmanager
    def stage_images(self) -> Iterator[ImageAssets]:
        self.directory.mkdir(parents=True, exist_ok=True)
        # Keep in-progress originals outside the index directory packaged for deployment.
        with tempfile.TemporaryDirectory(dir=self.directory.parent, prefix=f".{self.directory.name}-images-",
                                         ignore_cleanup_errors=True) as directory:
            yield ImageAssets(Path(directory))

    def publish(self, snapshot: Snapshot) -> None:
        fd, name = tempfile.mkstemp(dir=self.directory, suffix=".tmp", prefix="active-")
        temp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(asdict(snapshot), out, ensure_ascii=False, indent=2)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, self.pointer)
        finally:
            temp.unlink(missing_ok=True)

    def drop(self, collection: str) -> None:
        try:
            self.client.delete_collection(collection)
        except Exception as exc:
            warnings.warn(f"无法清理未使用的索引 {collection} ({type(exc).__name__})", stacklevel=2)

    def _drop_images(self, collection: str) -> None:
        path = self._images(collection).directory
        try:
            if path.is_dir() and not path.is_symlink() and path.resolve() == self.directory.resolve() / path.name:
                shutil.rmtree(path)
        except OSError as exc:
            warnings.warn(f"无法清理未使用的原图 {collection} ({type(exc).__name__})", stacklevel=2)

    def prune(self, active: str) -> None:
        try:
            for item in self.client.list_collections():
                name = item if isinstance(item, str) else item.name
                if name != active and COLLECTION.fullmatch(name):
                    self.drop(name)
        except Exception as exc:
            warnings.warn(f"无法列出待清理的索引 ({type(exc).__name__})", stacklevel=2)
        try:
            for path in self.directory.iterdir():
                if path.name.endswith(IMAGE_SUFFIX):
                    name = path.name.removesuffix(IMAGE_SUFFIX)
                    if name != active and COLLECTION.fullmatch(name):
                        self._drop_images(name)
        except OSError as exc:
            warnings.warn(f"无法列出待清理的原图 ({type(exc).__name__})", stacklevel=2)


def _records(collection, *, include: list[str], where: dict | None = None) -> Iterator[dict]:
    offset = 0
    while True:
        result = collection.get(include=include, where=where, limit=BATCH_SIZE, offset=offset)
        if not result["ids"]:
            return
        yield result
        offset += len(result["ids"])


def read_chunks(collection, *, where: dict | None = None) -> list[Document]:
    return [
        Document(id=chunk_id, page_content=text, metadata=meta)
        for result in _records(collection, include=["documents", "metadatas"], where=where)
        for chunk_id, text, meta in zip(result["ids"], result["documents"], result["metadatas"])
    ]


def read_image_cache(store: SnapshotStore, snapshot: Snapshot) -> dict[str, CachedImage]:
    return {chunk.metadata["image_cache_key"]: CachedImage(chunk.page_content, chunk.metadata[IMAGE_ASSET])
            for chunk in read_chunks(store.open(snapshot), where={"kind": IMAGE_KIND})
            if chunk.metadata.get("image_cache_key") and chunk.metadata.get(IMAGE_ASSET) and chunk.page_content}


def check_images(collection, assets: ImageAssets) -> int:
    count = 0
    checked = set()
    try:
        for result in _records(collection, include=["metadatas"], where={"kind": IMAGE_KIND}):
            for meta in result["metadatas"]:
                key = meta.get(IMAGE_ASSET)
                if key not in checked:
                    assets.read(key)
                    checked.add(key)
                count += 1
    except (OSError, ValueError) as exc:
        raise ValueError("已发布的文档原图缺失或损坏，请重新构建知识库。") from exc
    return count


def _copy_source(target, original, source: str, url: str, expected: int) -> None:
    count = 0
    for result in _records(original, include=["documents", "metadatas", "embeddings"], where={"source": source}):
        target.upsert(
            ids=result["ids"], documents=result["documents"], embeddings=result["embeddings"],
            metadatas=[{**meta, "url": url} for meta in result["metadatas"]],
        )
        count += len(result["ids"])
    if count != expected:
        raise ValueError("已有索引的文档记录不完整；请用 --force 重建。")


def _fresh_chunks(doc: Document) -> list[Document]:
    if isinstance(doc, SheetDocument):
        return row_documents(doc)
    chunks = split_document(doc) if doc.page_content.strip() else []
    return chunks + doc.image_chunks if isinstance(doc, DocxDocument) else chunks


def _digest(doc: Document) -> str:
    if isinstance(doc, SheetDocument):
        data = json.dumps([doc.metadata["title"], doc.grid], sort_keys=True, ensure_ascii=False)
    elif isinstance(doc, DocxDocument) and doc.image_chunks:
        images = [[item.metadata["image_cache_key"], item.metadata[IMAGE_ASSET], item.page_content]
                  for item in doc.image_chunks]
        data = json.dumps([doc.page_content, images], ensure_ascii=False)
    else:
        data = doc.page_content
    return hashlib.sha256(data.encode()).hexdigest()


def _stored_chunks(collection, source: str) -> list[Document]:
    found = []
    for result in _records(collection, include=["documents", "metadatas"], where={"source": source}):
        found.extend(zip(result["ids"], result["documents"], result["metadatas"]))
    found.sort(key=lambda item: int(item[0].rsplit(":", 1)[-1]))
    return [Document(id=chunk_id, page_content=text, metadata=meta) for chunk_id, text, meta in found]


def _same_chunks(stored: list[Document], fresh: list[Document]) -> bool:
    def view(doc: Document):
        return doc.page_content, {key: value for key, value in doc.metadata.items() if key != "url"}

    return list(map(view, stored)) == list(map(view, fresh))


def _insert_source(target, doc: Document, embed_documents) -> int:
    chunks = _fresh_chunks(doc)
    source = doc.metadata["source"]
    for offset in range(0, len(chunks), BATCH_SIZE):
        batch = chunks[offset:offset + BATCH_SIZE]
        texts = [chunk.page_content for chunk in batch]
        target.upsert(
            ids=[f"{source}:{i}" for i in range(offset, offset + len(batch))],
            documents=texts, embeddings=embed_documents(texts),
            metadatas=[chunk.metadata for chunk in batch],
        )
    return len(chunks)


def build_snapshot(
    store: SnapshotStore, documents: list[Document], sources_digest: str, embedding_model: str,
    embed_documents, *, force: bool = False, staged_images: ImageAssets | None = None,
) -> tuple[Snapshot, dict[str, int]]:
    previous = store.active()
    reusable = bool(previous and not force and previous.embedding_model == embedding_model)
    old = previous.sources if previous else {}
    incoming = {doc.metadata["source"]: doc for doc in documents}
    digests = {source: _digest(doc) for source, doc in incoming.items()}
    candidates = {source for source in incoming
                  if reusable and source in old and old[source].digest == digests[source]}
    original = store.open(previous) if candidates else None
    matches = {source for source in candidates
               if _same_chunks(_stored_chunks(original, source), _fresh_chunks(incoming[source]))}
    stats = {
        "新增": len(incoming.keys() - old.keys()),
        "更新": sum(source not in matches or old[source].url != incoming[source].metadata["url"]
                  for source in old.keys() & incoming.keys()),
        "移除": len(old.keys() - incoming.keys()),
        "复用向量": len(matches),
    }

    if previous and reusable and previous.sources_digest == sources_digest and not any(
        stats[key] for key in ("新增", "更新", "移除")
    ) and store.open(previous).count() == previous.count:
        try:
            check_images(store.open(previous), store.images(previous))
        except ValueError:
            pass  # A successful rebuild can repair the sidecar without recomputing vectors.
        else:
            store.prune(previous.collection)
            return previous, stats

    name = f"knowledge_feishu_{uuid4().hex}"
    target = store.client.create_collection(name, embedding_function=None)
    try:
        states: dict[str, SourceState] = {}
        for source, doc in incoming.items():
            url = doc.metadata["url"]
            if source in matches:
                count = old[source].chunks
                _copy_source(target, original, source, url, count)
            else:
                count = _insert_source(target, doc, embed_documents)
            if not count:
                raise ValueError("非空文档未生成任何分块，未发布索引。")
            states[source] = SourceState(digests[source], url, count)
        snapshot = Snapshot(name, sources_digest, embedding_model, states)
        if target.count() != snapshot.count:
            raise ValueError("新索引记录数校验失败，未发布索引。")
        image_keys = {chunk.metadata[IMAGE_ASSET] for doc in incoming.values() if isinstance(doc, DocxDocument)
                      for chunk in doc.image_chunks}
        assets = store.images(snapshot)
        if image_keys:
            if staged_images is None:
                raise ValueError("没有可发布的文档原图。")
            assets.directory.mkdir(mode=0o700)
            for key in image_keys:
                os.replace(staged_images.path(key), assets.path(key))
        check_images(target, assets)
        store.publish(snapshot)
    except Exception:
        store.drop(name)
        store._drop_images(name)
        raise
    store.prune(name)
    return snapshot, stats
