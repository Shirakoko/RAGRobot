import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rag import embedder


class EmbedderTests(unittest.TestCase):
    def setUp(self):
        embedder.get_embeddings.cache_clear()
        self.addCleanup(embedder.get_embeddings.cache_clear)

    def test_default_loads_from_cache_only_and_reuses_instance(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"SENTENCE_TRANSFORMERS_HOME": folder},
        ), patch.multiple(
            embedder.config, EMBEDDING_MODEL=embedder.config.DEFAULT_EMBEDDING_MODEL, EMBEDDING_DEVICE="cpu",
            EMBEDDING_MODEL_PATH="",
        ), patch.object(embedder, "HuggingFaceEmbeddings") as load:
            cache = Path(folder) / "models--BAAI--bge-large-zh-v1.5"
            revision = "a" * 40
            snapshot = cache / "snapshots" / revision
            snapshot.mkdir(parents=True)
            (snapshot / "modules.json").write_text("[]", encoding="utf-8")
            (cache / "refs").mkdir()
            (cache / "refs" / "main").write_text(revision, encoding="utf-8")

            self.assertIs(embedder.get_embeddings(), load.return_value)
            self.assertIs(embedder.get_embeddings(), load.return_value)
            load.assert_called_once_with(
                model_name=str(snapshot.resolve()),
                model_kwargs={"device": "cpu", "local_files_only": True},
                encode_kwargs={"normalize_embeddings": True},
            )

    def test_local_directory_overrides_source_without_changing_index_model_id(self):
        with tempfile.TemporaryDirectory() as folder, patch.multiple(
            embedder.config, EMBEDDING_MODEL="BAAI/test-model", EMBEDDING_MODEL_PATH=folder,
        ), patch.object(embedder, "HuggingFaceEmbeddings") as load:
            embedder.get_embeddings()
            self.assertEqual(load.call_args.kwargs["model_name"], str(Path(folder).resolve()))
            self.assertTrue(load.call_args.kwargs["model_kwargs"]["local_files_only"])
            self.assertEqual(embedder.config.EMBEDDING_MODEL, "BAAI/test-model")

    def test_unavailable_local_model_fails_without_online_fallback(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"SENTENCE_TRANSFORMERS_HOME": folder},
        ):
            directory = Path(folder) / "incomplete"
            directory.mkdir()
            (directory / "config.json").write_text("{}", encoding="utf-8")
            for scenario, path, explanation in (
                ("missing cache", "", "模型缓存.*EMBEDDING_MODEL_PATH"),
                ("missing directory", str(Path(folder) / "missing"), "EMBEDDING_MODEL_PATH.*missing"),
                ("incomplete directory", str(directory), "包含完整模型"),
            ):
                with self.subTest(scenario=scenario), patch.multiple(
                    embedder.config, EMBEDDING_MODEL=embedder.config.DEFAULT_EMBEDDING_MODEL,
                    EMBEDDING_MODEL_PATH=path,
                ), patch.object(embedder, "HuggingFaceEmbeddings") as load:
                    with self.assertRaisesRegex(embedder.EmbeddingLoadError, explanation) as caught:
                        embedder.get_embeddings()
                    if not path:
                        self.assertIsInstance(caught.exception.__cause__, FileNotFoundError)
                    load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
