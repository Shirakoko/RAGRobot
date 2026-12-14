import asyncio
import base64
import io
import json
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from langchain_core.documents import Document
from lark_oapi.api.docx.v1 import Block

import build_knowledge
import config
from rag.doc_images import IMAGE_KIND, ImageIndexer, answer_from_images
from rag.feishu import FeishuDocs, load_sources, sources_digest
from rag.grounded import Answer
from rag.image_assets import IMAGE_ASSET
from rag.intent import KnowledgeIntent
from rag.pipeline import rag_answer
from rag.retriever import build_retriever
from rag.store import SnapshotStore, check_images, read_chunks

URL = "https://example.feishu.cn/docx/Guide"
PNG = b"\x89PNG\r\n\x1a\nimage-one"
REPLACEMENT = b"\x89PNG\r\n\x1a\nimage-two"


def response(*, code=0, **fields):
    return NS(code=code, raw=NS(status_code=403 if code else 200), success=lambda: code == 0,
              get_log_id=lambda: None, **fields)


class OriginalImageSnapshotTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = SnapshotStore(path / "index")
        self.addCleanup(lambda: self.store._client and self.store._client._system.stop())
        self.sources = path / "sources.json"
        self.sources.write_text(json.dumps({"urls": [URL]}), encoding="utf-8")
        self.digest = sources_digest(load_sources(self.sources))
        self.bytes = PNG
        self.include_image = True
        self.download = Mock(side_effect=lambda _: response(file=io.BytesIO(self.bytes)))
        self.extract = Mock(return_value=NS(content=json.dumps({
            "status": "usable", "visible_text": "只导出选中任务", "description": "导出面板",
        })))
        self.embed = Mock(side_effect=lambda texts: [[1.0, 0.0] for _ in texts])
        client = NS(
            docx=NS(v1=NS(
                document=NS(get=Mock(return_value=response(data=NS(document=NS(title="操作手册", revision_id=7))))),
                document_block=NS(list=Mock(side_effect=self._list_blocks)),
            )),
            drive=NS(v1=NS(media=NS(download=self.download))),
        )
        self.connect = self.enterContext(patch.object(FeishuDocs, "connect", return_value=FeishuDocs(client)))
        self.enterContext(patch.multiple(config, FEISHU_SOURCES_FILE=self.sources,
                                         EMBEDDING_MODEL="test-model", USE_HYBRID=False))
        self.enterContext(patch("build_knowledge.SnapshotStore", return_value=self.store))
        self.enterContext(patch("build_knowledge.get_embeddings", return_value=NS(embed_documents=self.embed)))
        self.enterContext(patch("build_knowledge.ImageIndexer", side_effect=partial(
            ImageIndexer, get_llm=lambda: NS(invoke=self.extract),
        )))

    def _list_blocks(self, _):
        blocks = [Block({"block_id": "section", "block_type": 3, "heading1": {
            "elements": [{"text_run": {"content": "导出步骤"}}],
        }}), Block({"block_id": "body", "block_type": 2, "text": {
            "elements": [{"text_run": {"content": "可导出任务配置。"}}],
        }})]
        if self.include_image:
            blocks.append(Block({"block_id": "screenshot", "block_type": 27, "image": {"token": "material"}}))
        children = [block.block_id for block in blocks]
        return response(data=NS(items=[Block({"block_id": "root", "block_type": 1, "children": children}), *blocks],
                                has_more=False))

    def current(self):
        return self.store.open_active(self.digest, "test-model")

    def image_key(self, collection):
        image, = read_chunks(collection, where={"kind": IMAGE_KIND})
        self.assertIn("只导出选中任务", image.page_content)
        return image.metadata[IMAGE_ASSET]

    def ask(self, snapshot, collection):
        retriever = build_retriever(collection, snapshot.count, embed_query=lambda _: [1.0, 0.0],
                                    image_assets=self.store.images(snapshot))
        visual = AsyncMock(return_value=NS(content=json.dumps({"claims": [
            {"evidence_id": 1, "text": "按钮在右上角。", "quote": "右上角显示导出按钮"},
        ]})))
        local_path = partial(answer_from_images, get_vision_llm=lambda: NS(ainvoke=visual))
        with patch("rag.pipeline.answer_from_images", side_effect=local_path), \
                patch("rag.pipeline.answer_grounded", new_callable=AsyncMock,
                      return_value=Answer("暂无可引用资料。", "document")):
            reply = asyncio.run(rag_answer("界面上导出按钮在哪？", [], retriever, document_images=True,
                                           intent=KnowledgeIntent()))
        return reply, visual

    def test_build_persists_original_and_answer_never_connects_to_feishu(self):
        self.assertEqual(build_knowledge.run(force=False), 0)
        self.download.assert_called_once()
        snapshot, collection = self.current()
        assets = self.store.images(snapshot)
        self.assertEqual(check_images(collection, assets), 1)
        self.assertEqual(assets.read(self.image_key(collection)), ("image/png", PNG))

        self.connect.reset_mock(side_effect=True)
        self.connect.side_effect = AssertionError("Answering must not connect to Feishu")
        self.download.reset_mock()
        reply, visual = self.ask(snapshot, collection)
        self.connect.assert_not_called()
        self.download.assert_not_called()
        self.assertIn("据原图：\n按钮在右上角。", reply)
        self.assertIn(f"[操作手册 · 《导出步骤》]({URL})", reply)
        self.assertEqual(visual.await_args.args[0][-1].content[1]["image_url"]["url"],
                         "data:image/png;base64," + base64.b64encode(PNG).decode())

    def test_unchanged_build_reuses_recognition_and_vector_but_refreshes_access(self):
        self.assertEqual(build_knowledge.run(force=False), 0)
        old, collection = self.current()
        original = self.store.images(old).path(self.image_key(collection))
        self.download.reset_mock()
        self.extract.reset_mock()
        self.embed.reset_mock()
        self.assertEqual(build_knowledge.run(force=False), 0)
        self.assertEqual(self.store.active(), old)
        self.download.assert_called_once()
        self.extract.assert_not_called()
        self.embed.assert_not_called()

        self.download.side_effect = None
        self.download.return_value = response(code=177003)
        self.assertEqual(build_knowledge.run(force=False), 2)
        new, collection = self.current()
        self.assertNotEqual(new, old)
        self.assertFalse(original.exists())
        self.assertEqual(check_images(collection, self.store.images(new)), 0)
        self.assertIn("可导出任务配置", read_chunks(collection)[0].page_content)

    def test_replacing_image_publishes_both_and_removing_omits_it(self):
        self.assertEqual(build_knowledge.run(force=False), 0)
        old, collection = self.current()
        old_assets = self.store.images(old)
        key = self.image_key(collection)
        self.bytes = REPLACEMENT  # Detect changed bytes even with the same revision and token.
        with patch.object(self.store, "publish", side_effect=OSError("pointer unavailable")):
            self.assertEqual(build_knowledge.run(force=False), 1)
        self.assertEqual(self.store.active(), old)
        self.assertEqual(old_assets.read(key)[1], PNG)
        self.assertEqual(list(self.store.directory.glob("knowledge_feishu_*.images")), [old_assets.directory])

        self.assertEqual(build_knowledge.run(force=False), 0)
        new, collection = self.current()
        new_assets = self.store.images(new)
        self.assertEqual(new_assets.read(self.image_key(collection))[1], REPLACEMENT)
        self.assertFalse(old_assets.directory.exists())
        self.include_image = False
        self.assertEqual(build_knowledge.run(force=False), 0)
        removed, collection = self.current()
        self.assertEqual(check_images(collection, self.store.images(removed)), 0)
        self.assertFalse(new_assets.directory.exists())

    def test_corrupt_original_falls_back_and_rebuild_repairs(self):
        self.assertEqual(build_knowledge.run(force=False), 0)
        old, collection = self.current()
        assets = self.store.images(old)
        assets.path(self.image_key(collection)).write_bytes(REPLACEMENT)
        with self.assertRaisesRegex(ValueError, "缺失或损坏"):
            check_images(collection, assets)
        reply, visual = self.ask(old, collection)
        self.assertEqual(reply, "暂无可引用资料。")
        visual.assert_not_called()
        self.extract.reset_mock()
        self.embed.reset_mock()

        self.assertEqual(build_knowledge.run(force=False), 0)
        self.extract.assert_not_called()
        self.embed.assert_not_called()
        new, collection = self.current()
        self.assertNotEqual(new, old)
        self.assertEqual(check_images(collection, self.store.images(new)), 1)

    def test_legacy_index_without_originals_requires_rebuild(self):
        self.assertEqual(build_knowledge.run(force=False), 0)
        old, collection = self.current()
        assets = self.store.images(old)
        image, = read_chunks(collection, where={"kind": IMAGE_KIND})
        assets.path(image.metadata[IMAGE_ASSET]).unlink()
        collection.update(ids=[image.id], metadatas=[{IMAGE_ASSET: None}])
        with self.assertRaisesRegex(ValueError, "重新构建"):
            check_images(collection, assets)
        self.download.reset_mock()
        reply, visual = self.ask(old, collection)
        self.assertEqual(reply, "暂无可引用资料。")
        self.download.assert_not_called()
        visual.assert_not_called()
        self.extract.reset_mock()
        self.assertEqual(build_knowledge.run(force=False), 0)
        self.extract.assert_called_once()
        new, collection = self.current()
        self.assertEqual(check_images(collection, self.store.images(new)), 1)


TEXT = "可导出任务配置，按钮在工具栏。"


class _Docs:
    rules: dict = {}
    images = object()
    image_assets = object()

    async def ainvoke(self, query):
        return [Document(id="doc-1", page_content=TEXT, metadata={"title": "手册", "url": URL})]


class SamePriorityImageTests(unittest.TestCase):
    def ask(self, retriever, intent=KnowledgeIntent(), **kwargs):
        return asyncio.run(rag_answer("界面按钮在哪", [], retriever, document_images=True, intent=intent, **kwargs))

    def test_text_claims_do_not_skip_originals(self):
        order = []

        async def model(messages, **kwargs):
            order.append("model-start")
            await asyncio.sleep(0)
            order.append("model-end")
            return NS(content=json.dumps({"claims": [
                {"text": "可以导出任务配置。", "evidence_id": 1, "quote": TEXT},
            ]}))

        async def images(question, query, retriever, **kwargs):
            order.append(query)
            return ("据原图：\n按钮在工具栏右侧。", {URL: "手册 · 《导出》"})

        with patch("rag.pipeline.get_llm", return_value=NS(ainvoke=model)), \
                patch("rag.pipeline.answer_from_images", side_effect=images):
            reply = self.ask(_Docs(), search_query="导出面板")
        self.assertEqual(order, ["model-start", "界面按钮在哪 导出面板", "model-end"])
        self.assertIn("可以导出任务配置。\n据原图：\n按钮在工具栏右侧。", reply)
        self.assertEqual(reply.count(URL), 1)
        self.assertIn("[手册 · 《导出》]", reply)
        self.assertNotIn("暂无可引用资料", reply)
