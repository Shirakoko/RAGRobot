"""
检查知识库状态。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import config
from rag.store import collection_count, get_all_sources, get_vectorstore


def main() -> None:
    print("=" * 50)
    print("飞书 RAG 机器人 · 知识库状态")
    print("=" * 50)

    chroma_exists = config.CHROMA_DIR.exists()
    print(f"\nChroma 目录: {config.CHROMA_DIR}")
    print(f"  存在: {'是' if chroma_exists else '否（尚未构建）'}")

    if not chroma_exists:
        print("\n请先运行: python build_knowledge.py")
        return

    try:
        count = collection_count()
        sources = get_all_sources()
    except Exception as e:
        print(f"\n[错误] 无法读取向量库: {e}")
        return

    print(f"  向量记录数: {count}")
    print(f"  来源文件数: {len(sources)}")

    if sources:
        print("\n已索引文件：")
        for src in sorted(sources):
            print(f"  · {src}")

    # 检查 knowledge/ 目录
    if config.KNOWLEDGE_DIR.exists():
        md_files = list(config.KNOWLEDGE_DIR.rglob("*.md"))
        txt_files = list(config.KNOWLEDGE_DIR.rglob("*.txt"))
        csv_files = list(config.KNOWLEDGE_DIR.rglob("*.csv"))
        total = len(md_files) + len(txt_files) + len(csv_files)
        print(f"\nknowledge/ 目录：{total} 个文件（{len(md_files)} md, {len(txt_files)} txt, {len(csv_files)} csv）")
    else:
        print(f"\n[警告] knowledge/ 目录不存在: {config.KNOWLEDGE_DIR}")


if __name__ == "__main__":
    main()
