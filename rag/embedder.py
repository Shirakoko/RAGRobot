"""
Embedding 模型封装：返回单例 HuggingFaceEmbeddings。
"""
from functools import lru_cache

from langchain_huggingface import HuggingFaceEmbeddings

import config


@lru_cache(maxsize=1)
def get_embeddings() -> HuggingFaceEmbeddings:
    """首次调用时加载模型（约 1-5 秒），后续复用同一实例。"""
    print(f"[Embedder] 加载模型 {config.EMBEDDING_MODEL} (device={config.EMBEDDING_DEVICE})...")
    return HuggingFaceEmbeddings(
        model_name=config.EMBEDDING_MODEL,
        model_kwargs={"device": config.EMBEDDING_DEVICE},
        encode_kwargs={"normalize_embeddings": True},
    )
