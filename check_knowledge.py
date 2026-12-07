"""Check whether the published Feishu index matches the current configuration."""

import sys

import config
from rag.feishu import load_sources, sources_digest
from rag.store import SnapshotStore


def main() -> int:
    try:
        links = load_sources(config.FEISHU_SOURCES_FILE)
        snapshot, _ = SnapshotStore(config.FEISHU_INDEX_DIR).open_active(sources_digest(links), config.EMBEDDING_MODEL)
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"[检查失败] {detail}", file=sys.stderr)
        return 1
    print(f"飞书知识库：{len(links)} 个链接，{len(snapshot.sources)} 个已索引来源，{snapshot.count} 个分块。")
    if not config.ALLOWED_CHAT_IDS:
        print("[提示] 尚未配置 ALLOWED_CHAT_IDS，机器人不会启动。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
