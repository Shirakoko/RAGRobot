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

    def test_missing_local_directory_does_not_fall_back(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(
            embedder.config, "EMBEDDING_MODEL_PATH", str(Path(folder) / "missing"),
        ), patch.object(embedder, "HuggingFaceEmbeddings") as load:
            with self.assertRaisesRegex(embedder.EmbeddingLoadError, "EMBEDDING_MODEL_PATH.*missing"):
                embedder.get_embeddings()
            load.assert_not_called()

    def test_missing_cache_gives_actionable_error_without_online_retry(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"SENTENCE_TRANSFORMERS_HOME": folder},
        ), patch.multiple(
            embedder.config, EMBEDDING_MODEL=embedder.config.DEFAULT_EMBEDDING_MODEL, EMBEDDING_MODEL_PATH="",
        ), patch.object(embedder, "HuggingFaceEmbeddings") as load:
            with self.assertRaisesRegex(embedder.EmbeddingLoadError, "模型缓存.*EMBEDDING_MODEL_PATH") as caught:
                embedder.get_embeddings()
            self.assertIsInstance(caught.exception.__cause__, FileNotFoundError)
            load.assert_not_called()

    def test_incomplete_bge_directory_does_not_load_as_a_generic_model(self):
        with tempfile.TemporaryDirectory() as folder, patch.multiple(
            embedder.config, EMBEDDING_MODEL=embedder.config.DEFAULT_EMBEDDING_MODEL, EMBEDDING_MODEL_PATH=folder,
        ), patch.object(embedder, "HuggingFaceEmbeddings") as load:
            (Path(folder) / "config.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(embedder.EmbeddingLoadError, "包含完整模型"):
                embedder.get_embeddings()
            load.assert_not_called()

    def test_model_load_os_error_preserves_cause(self):
        error = OSError("weights unreadable")
        with tempfile.TemporaryDirectory() as folder, patch.multiple(
            embedder.config, EMBEDDING_MODEL="BAAI/test-model", EMBEDDING_MODEL_PATH=folder,
        ), patch.object(embedder, "HuggingFaceEmbeddings", side_effect=error) as load:
            with self.assertRaisesRegex(embedder.EmbeddingLoadError, "包含完整模型") as caught:
                embedder.get_embeddings()
            self.assertIs(caught.exception.__cause__, error)
            load.assert_called_once()


if __name__ == "__main__":
    unittest.main()
