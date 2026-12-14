"""Check whether the published Feishu index matches the current configuration."""

import sys

import config
from rag.feishu import load_sources, sources_digest
from rag.store import SnapshotStore, check_images


def main() -> int:
    try:
        links = load_sources(config.FEISHU_SOURCES_FILE)
        can_have_images = any(link.can_have_images for link in links)
        store = SnapshotStore(config.FEISHU_INDEX_DIR)
        snapshot, collection = store.open_active(sources_digest(links), config.EMBEDDING_MODEL)
        image_count = check_images(collection, store.images(snapshot))
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"[检查失败] {detail}", file=sys.stderr)
        return 1
    print(f"飞书知识库：{len(links)} 个链接，{len(snapshot.sources)} 个已索引来源，{snapshot.count} 个分块。")
    if can_have_images:
        print(f"文档图片：{image_count} 张已索引，原图校验通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
