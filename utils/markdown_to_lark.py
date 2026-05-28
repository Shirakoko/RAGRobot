"""
Markdown → 飞书富文本（post 消息格式）。
移植自原 markdown-to-lark.js，使用飞书原生 md tag，不做手动解析。
"""
import re


def _optimize_markdown(text: str) -> str:
    """
    调整标题层级、压缩空行，使飞书渲染更美观。
    对应原 optimizeMarkdownStyle()。
    """
    # 保护代码块，避免被后续规则破坏
    MARK = "___CB_"
    code_blocks: list[str] = []

    def _protect(m: re.Match) -> str:
        code_blocks.append(m.group(0))
        return f"{MARK}{len(code_blocks) - 1}___"

    result = re.sub(
        r"(^|\n)(`{3,})([^\n]*)\n[\s\S]*?\n\2(?=\n|$)",
        lambda m: m.group(1) + _protect(m),
        text,
    )

    # H1-H3 存在时降级：H1 → H4，H2-H6 → H5
    if re.search(r"^#{1,3} ", result, re.MULTILINE):
        result = re.sub(r"^#{2,6} (.+)$", r"##### \1", result, flags=re.MULTILINE)
        result = re.sub(r"^# (.+)$", r"#### \1", result, flags=re.MULTILINE)

    # 恢复代码块
    for i, block in enumerate(code_blocks):
        result = result.replace(f"{MARK}{i}___", block)

    # 压缩连续空行
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result


def markdown_to_lark(text: str) -> list:
    """
    将 Markdown 字符串转换为飞书 post 消息的 content 列表。
    使用飞书原生 md tag，飞书客户端负责渲染。

    返回格式：[[{"tag": "md", "text": "..."}]]
    """
    optimized = _optimize_markdown(text or "")
    return [[{"tag": "md", "text": optimized}]]
