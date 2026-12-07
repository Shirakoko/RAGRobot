# 知识库索引文档目录（清洗后）

> 历史资料：当前 Bot 只索引飞书文档，已不使用此目录。现行操作见[项目说明](../README.md)。以下为旧流程记录。

此目录存放**经过 Cursor Agent 清洗后的文档**，是 RAG 索引的直接输入源。

> ⚠️ 请勿直接在此目录手动编辑文档。原始文档请在 `knowledge-source/` 中修改，再由 Agent 清洗输出到此处。

## 目录定位

```
knowledge-source/   ← 编辑原始文档（人工维护）
      ↓
  Cursor Agent 清洗（按规范补全结构、消除歧义、统一术语）
      ↓
knowledge/          ← 本目录（Agent 输出，供 RAG 使用）
      ↓
npm run build-knowledge
      ↓
raw-index.json / qa-index.json（BM25 检索索引）
```

## 目录结构

```
knowledge/
  ├── tools/        # 工具链使用教程
  ├── standards/    # 项目规范（ID 段规范等）
  └── workflows/    # 工作流规范
```

## 文档格式要求

清洗后的文档须符合以下结构（详见 `.cursor/rules/knowledge-doc-standard.mdc`）：

1. 文件名语义化，一个文件聚焦一个主题
2. 规范类文档包含：**适用范围 / 规则 / 示例 / 常见错误** 四个板块
3. 无模糊表述，术语统一，步骤用有序列表

## 构建索引

```bash
# 仅原文索引（不消耗 DeepSeek token，用于验证）
npm run build-knowledge:raw

# 增量 Q&A 构建（只处理有变动的文件）
npm run build-knowledge

# 强制全量重建
npm run build-knowledge:force
```

## 检索行为

- 机器人同时检索原文块（BM25）和 Q&A 对，Q&A 优先
- 默认不在回复中输出引用来源文件名
