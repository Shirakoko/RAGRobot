"""
构建/更新向量知识库。
用法：
  python build_knowledge.py           # 增量更新（跳过未修改文件）
  python build_knowledge.py --force   # 强制全量重建
  python build_knowledge.py --raw-only  # 仅建原文索引（无 Q&A 生成，暂未实现 Q&A）
"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

# 确保项目根在 sys.path
sys.path.insert(0, str(Path(__file__).parent))

import config
from rag.embedder import get_embeddings
from rag.loader import load_documents
from rag.retriever import reset_retriever
from rag.splitter import split_documents
from rag.store import (
    collection_count,
    delete_by_source,
    get_all_sources,
    get_vectorstore,
    upsert_documents,
)

CACHE_FILE = config.BASE_DIR / ".build_cache.json"


def load_hash_cache() -> dict[str, str]:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_hash_cache(cache: dict[str, str]) -> None:
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def file_hash(content: str) -> str:
    return hashlib.md5(content.encode("utf-8")).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="构建向量知识库")
    parser.add_argument("--force", action="store_true", help="强制全量重建")
    parser.add_argument("--raw-only", action="store_true", help="仅建原文索引")
    args = parser.parse_args()

    if not config.KNOWLEDGE_DIR.exists():
        print(f"[错误] 知识库目录不存在: {config.KNOWLEDGE_DIR}")
        sys.exit(1)

    print("=" * 50)
    print("飞书 RAG 机器人 · 知识库构建")
    print("=" * 50)

    # 预加载 Embedding 模型
    get_embeddings()

    # 加载全量文档
    print(f"\n[1/4] 扫描 knowledge/ 目录...")
    all_docs = load_documents(config.KNOWLEDGE_DIR)
    print(f"  共发现 {len(all_docs)} 个文件")

    # 计算哈希，判断哪些文件有变化
    hash_cache = {} if args.force else load_hash_cache()
    existing_sources = set() if args.force else get_all_sources()

    changed_docs = []
    new_hash_cache = {}
    for doc in all_docs:
        h = file_hash(doc.page_content)
        new_hash_cache[doc.metadata["source"]] = h
        if args.force or hash_cache.get(doc.metadata["source"]) != h:
            changed_docs.append(doc)

    # 找出已删除的文件，从向量库移除
    current_sources = {d.metadata["source"] for d in all_docs}
    deleted_sources = existing_sources - current_sources
    if deleted_sources:
        print(f"\n[2/4] 移除已删除文件的向量（{len(deleted_sources)} 个）...")
        for src in deleted_sources:
            delete_by_source(src)
            print(f"  - {src}")

    if not changed_docs:
        print("\n所有文件均未修改，知识库已是最新状态。")
        print(f"向量库共 {collection_count()} 条记录。")
        return

    print(f"\n[2/4] 需要更新的文件：{len(changed_docs)} 个")
    for doc in changed_docs:
        print(f"  * {doc.metadata['source']}")

    # 先删除这些文件的旧向量
    if not args.force:
        for doc in changed_docs:
            if doc.metadata["source"] in existing_sources:
                delete_by_source(doc.metadata["source"])

    # 分块
    print(f"\n[3/4] 文本分块...")
    chunks = split_documents(changed_docs)
    print(f"  {len(changed_docs)} 个文件 → {len(chunks)} 个 chunk")

    # 写入向量库
    print(f"\n[4/4] 向量化并写入 Chroma...")
    t0 = time.time()
    upsert_documents(chunks)
    elapsed = time.time() - t0
    print(f"  完成，耗时 {elapsed:.1f}s")

    # 保存哈希缓存
    save_hash_cache(new_hash_cache)
    reset_retriever()

    print(f"\n✓ 知识库构建完成！向量库共 {collection_count()} 条记录。")
    print(f"  Chroma 存储路径: {config.CHROMA_DIR}")


if __name__ == "__main__":
    main()
