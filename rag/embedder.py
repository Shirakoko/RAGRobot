"""
Embedding 模型封装：返回单例 HuggingFaceEmbeddings。
"""
import os
from functools import lru_cache
from pathlib import Path

import config
from huggingface_hub import try_to_load_from_cache
from langchain_huggingface import HuggingFaceEmbeddings


class EmbeddingLoadError(RuntimeError):
    """The configured embedding model could not be loaded from disk."""


def _local_model_path() -> Path:
    path = Path(config.EMBEDDING_MODEL_PATH or config.EMBEDDING_MODEL).expanduser()
    if path.is_dir():
        return path.resolve()
    if config.EMBEDDING_MODEL_PATH:
        raise EmbeddingLoadError(f"EMBEDDING_MODEL_PATH 不是可访问的模型目录：{path}。")

    cache_dir = os.getenv("SENTENCE_TRANSFORMERS_HOME") or None
    filenames = ("modules.json",)
    if config.EMBEDDING_MODEL != config.DEFAULT_EMBEDDING_MODEL:
        filenames += ("config.json",)
    for filename in filenames:
        cached_file = try_to_load_from_cache(config.EMBEDDING_MODEL, filename, cache_dir=cache_dir)
        if isinstance(cached_file, str):
            # Cache files may be symlinks to blobs; keep the snapshot directory.
            return Path(cached_file).parent.resolve()
    raise FileNotFoundError(f"No local snapshot for {config.EMBEDDING_MODEL}")


@lru_cache(maxsize=1)
def get_embeddings() -> HuggingFaceEmbeddings:
    """首次使用时离线加载；后续复用同一实例。"""
    try:
        model_path = _local_model_path()
        if config.EMBEDDING_MODEL == config.DEFAULT_EMBEDDING_MODEL and not (model_path / "modules.json").is_file():
            # Without this manifest, SentenceTransformer may silently choose different pooling.
            raise FileNotFoundError("modules.json")
        print(f"[Embedder] 离线加载模型 {config.EMBEDDING_MODEL} (device={config.EMBEDDING_DEVICE})...")
        return HuggingFaceEmbeddings(
            # A Hub ID can trigger background requests in Transformers despite local_files_only.
            model_name=str(model_path),
            model_kwargs={"device": config.EMBEDDING_DEVICE, "local_files_only": True},
            encode_kwargs={"normalize_embeddings": True},
        )
    except OSError as exc:
        location = (
            f"请确认 EMBEDDING_MODEL_PATH 指向的目录 ({config.EMBEDDING_MODEL_PATH}) 包含完整模型且可读。"
            if config.EMBEDDING_MODEL_PATH
            else "请确认运行账号能读取完整的 Hugging Face 模型缓存，或设置 EMBEDDING_MODEL_PATH 指向本地模型目录。"
        )
        raise EmbeddingLoadError(f"无法离线加载向量模型 {config.EMBEDDING_MODEL}。{location}") from exc
