"""Synchronize the Feishu link allowlist into a local Chroma snapshot."""

import argparse
import sys

import config
from rag.embedder import get_embeddings
from rag.feishu import FeishuDocs, FeishuError, load_sources, sources_digest
from rag.store import SnapshotStore, build_snapshot


def sync_documents(links, api):
    documents = {}
    seen = set()
    issues: list[tuple[int, FeishuError]] = []
    readable = 0
    for index, link in enumerate(links, 1):
        try:
            resource = api.resolve(link)
            if resource in seen:
                continue
            fetched = api.fetch(resource, link)
            seen.add(resource)
            readable += 1
            if not fetched:
                issues.append((index, FeishuError("来源没有可索引的内容，已跳过。")))
            for document in fetched:
                documents.setdefault(document.metadata["source"], document)
        except FeishuError as exc:
            if exc.fatal:
                raise FeishuError(f"清单第 {index} 项：{exc}", fatal=True) from None
            issues.append((index, exc))
    for index, issue in issues:
        print(f"[跳过] 清单第 {index} 项：{issue}", file=sys.stderr)
    if not readable and any(issue.transient for _, issue in issues):
        raise FeishuError("有临时读取失败，且没有成功读取任何文档；请重试。", fatal=True)
    return list(documents.values()), len(issues)


def run(force: bool) -> int:
    try:
        links = load_sources(config.FEISHU_SOURCES_FILE)
        print(f"飞书知识库同步：{len(links)} 个不同链接。", flush=True)
        api = FeishuDocs.connect(config.APP_ID, config.APP_SECRET) if links else None
        documents, failed = sync_documents(links, api)
        digest = sources_digest(links)
        if sources_digest(load_sources(config.FEISHU_SOURCES_FILE)) != digest:
            raise ValueError("同步期间链接清单发生变化，请重新运行构建脚本。")
        snapshot, stats = build_snapshot(
            SnapshotStore(config.FEISHU_INDEX_DIR), documents, digest, config.EMBEDDING_MODEL,
            lambda texts: get_embeddings().embed_documents(texts), force=force,
        )
    except (FeishuError, ValueError, OSError) as exc:
        print(f"[构建失败] 未发布新索引。{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[构建失败] 未发布新索引。请检查本地向量库与模型 ({type(exc).__name__})。", file=sys.stderr)
        return 1
    counts = "，".join(f"{name} {count}" for name, count in stats.items())
    print(f"{counts}，跳过 {failed}；已发布 {len(snapshot.sources)} 个来源（文档或工作表）、{snapshot.count} 个分块。")
    print("请重启机器人使本次同步生效。")
    return 2 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="将飞书链接清单同步到本地向量索引")
    parser.add_argument("--force", action="store_true", help="不复用已有向量，强制重新计算")
    parser.add_argument("--raw-only", action="store_true", help=argparse.SUPPRESS)  # Legacy no-op.
    return run(parser.parse_args().force)


if __name__ == "__main__":
    sys.exit(main())
