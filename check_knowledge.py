"""Check whether the published Feishu index matches the current configuration."""

import sys

import config
from rag.doc_images import IMAGE_KIND
from rag.feishu import load_sources, sources_digest
from rag.store import SnapshotStore


def main() -> int:
    try:
        links = load_sources(config.FEISHU_SOURCES_FILE)
        can_have_images = any(link.can_have_images for link in links)
        snapshot, collection = SnapshotStore(config.FEISHU_INDEX_DIR).open_active(sources_digest(links), config.EMBEDDING_MODEL)
        image_count = len(collection.get(where={"kind": IMAGE_KIND}, include=[])["ids"]) if can_have_images else 0
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"[检查失败] {detail}", file=sys.stderr)
        return 1
    print(f"飞书知识库：{len(links)} 个链接，{len(snapshot.sources)} 个已索引来源，{snapshot.count} 个分块。")
    if can_have_images:
        print(f"文档图片：{image_count} 张已索引。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
