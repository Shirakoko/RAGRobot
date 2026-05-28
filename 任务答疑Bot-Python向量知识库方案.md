# 飞书 RAG 机器人 · Python + LangChain 向量知识库改造方案

> 基于现有 Node.js BM25 版本，全面迁移为 Python + LangChain 向量检索架构

---

## 一、背景与动机

### 现有系统（Node.js）的局限

| 问题 | 表现 |
|------|------|
| BM25 是关键词匹配 | 用户说"怎么配置 NPC 走路"，文档写的是"移动路径设置"，完全检索不到 |
| 无语义理解 | 同义词、近义词、口语化问法命中率低 |
| jieba 分词噪声 | 专有名词（Action、TD、合表工具）分词结果不稳定 |
| 索引是 JSON 全量加载 | 知识库增大后内存占用线性增长 |
| Node.js 生态的 LangChain 支持弱 | Python LangChain 才是一等公民，工具链最完整 |

### 改造目标

- **保留**：飞书 WebSocket 长连接、多轮对话、群聊白名单、DeepSeek LLM、Markdown→飞书富文本转换
- **升级**：BM25 → 向量检索（语义相似度）+ 可选混合检索（向量 + BM25）
- **迁移**：Node.js 后端 → Python 后端

---

## 二、技术选型

### 2.1 核心组件

| 组件 | 选型 | 理由 |
|------|------|------|
| 机器人框架 | `lark-oapi`（Python 官方 SDK） | 功能对等于 Node.js 的 `@larksuiteoapi/node-sdk`，支持 WebSocket |
| RAG 框架 | `langchain` + `langchain-community` | 生态最完整，组件可按需替换 |
| Embedding 模型 | `BAAI/bge-large-zh-v1.5`（本地）| 专为中文优化，免费，支持离线，约 1.3GB |
| 向量数据库 | `Chroma`（本地持久化）| 零配置，数据落盘，重启不重算 |
| 文本分块 | `RecursiveCharacterTextSplitter` | LangChain 内置，支持中文标点作为分割点 |
| 混合检索 | `EnsembleRetriever`（BM25 + 向量）| 语义 + 关键词双保险，可选开启 |
| LLM | DeepSeek via OpenAI-compatible API | 延用现有 key，LangChain 原生支持 `ChatOpenAI(base_url=...)` |
| 异步框架 | `asyncio` + `aiohttp` | lark-oapi 支持异步事件处理 |

> **关于 Embedding 的备选方案**：
> - 若不想本地跑模型，可改用 DeepSeek Embedding API 或 OpenAI text-embedding-3-small，仅需修改 `embeddings` 配置项，其余代码不变。

### 2.2 检索策略对比

```
现有方案：
  用户提问 → jieba分词 → BM25评分 → Top-K 原文片段

新方案（向量检索）：
  用户提问 → Embedding向量化 → Chroma余弦相似度搜索 → Top-K 语义匹配片段

增强方案（混合检索，推荐）：
  用户提问 ─┬→ 向量检索 (Top-K)  ─┐
            └→ BM25检索  (Top-K)  ─┴→ RRF融合排序 → 最终Top-K
```

混合检索（Hybrid）是当前 RAG 最佳实践：向量检索捕获语义，BM25 捕获精确术语（如 Action ID、工具名），两者互补。

---

## 三、工程结构

```
robot-py/                       ← 新 Python 项目目录
│
├── bot.py                      ← 飞书机器人入口（WebSocket长连接）
├── config.py                   ← 所有配置读取（.env）
│
├── rag/
│   ├── __init__.py
│   ├── loader.py               ← 文档加载（md/txt/csv → Document）
│   ├── splitter.py             ← 文本分块策略
│   ├── embedder.py             ← Embedding 模型封装
│   ├── store.py                ← Chroma 向量库读写
│   ├── retriever.py            ← 检索逻辑（纯向量 or 混合）
│   └── pipeline.py             ← 组装 RAG Chain（检索→提示词→LLM）
│
├── build_knowledge.py          ← 构建/更新知识库（一次性运行）
├── check_knowledge.py          ← 检查知识库状态（对应原 check-knowledge.js）
│
├── utils/
│   ├── markdown_to_lark.py     ← Markdown → 飞书富文本（移植原 JS 逻辑）
│   └── conversation.py        ← 多轮对话历史管理
│
├── knowledge/                  ← 知识库文档（与原项目保持一致）
├── chroma_db/                  ← Chroma 持久化目录（.gitignore）
│
├── requirements.txt
├── .env.example
└── 构建知识库.bat               ← Windows 快捷脚本
```

---

## 四、各模块详细设计

### 4.1 文档加载（`rag/loader.py`）

复用现有 `knowledge/` 目录结构，支持三种格式：

```python
# 对应原 rag.js 的 scanKnowledgeFiles + loadKnowledgeDocuments
from langchain_community.document_loaders import (
    DirectoryLoader, TextLoader, CSVLoader
)

def load_documents(knowledge_dir: str) -> list[Document]:
    """
    加载 knowledge/ 下所有 .md / .txt / .csv
    每个 Document 的 metadata 包含 source（相对路径），对应原 doc.source
    """
```

关键细节：
- CSV 文件转为自然语言文本（"列名: 值"），对应原 `csvToText()`
- `metadata["source"]` 保留相对路径，方便回答时标注来源

### 4.2 文本分块（`rag/splitter.py`）

```python
from langchain_text_splitters import RecursiveCharacterTextSplitter

# 分割符参考原 findSplitPos 的优先级
SEPARATORS = ["。", "；", "，", "\n\n", "\n", ".", " ", ""]

splitter = RecursiveCharacterTextSplitter(
    chunk_size=600,          # 与原 RAG_CHUNK_SIZE 一致
    chunk_overlap=80,        # 与原 RAG_CHUNK_OVERLAP 一致
    separators=SEPARATORS,
    length_function=len,
)
```

**Markdown 表格保护**：`RecursiveCharacterTextSplitter` 配合 `MarkdownHeaderTextSplitter` 先按标题分段，再 chunk，避免切断表格（对应原 `findTableEnd()` 逻辑）。

### 4.3 Embedding 与向量库（`rag/embedder.py` + `rag/store.py`）

```python
# embedder.py
from langchain_huggingface import HuggingFaceEmbeddings

def get_embeddings():
    return HuggingFaceEmbeddings(
        model_name="BAAI/bge-large-zh-v1.5",
        model_kwargs={"device": "cpu"},   # 有 GPU 改为 "cuda"
        encode_kwargs={"normalize_embeddings": True},
    )

# store.py
from langchain_chroma import Chroma

CHROMA_DIR = "./chroma_db"
COLLECTION_NAME = "knowledge_raw"

def get_vectorstore(embeddings) -> Chroma:
    return Chroma(
        collection_name=COLLECTION_NAME,
        embedding_function=embeddings,
        persist_directory=CHROMA_DIR,
    )
```

Chroma 自动持久化，重启后无需重新 embedding，只有新增/修改文档时才重算。

### 4.4 构建知识库（`build_knowledge.py`）

```
运行流程：
1. 扫描 knowledge/ 目录，获取所有文件的 md5
2. 对比 .build_cache.json（类似原 .qa-hash-cache.json），跳过未修改文件
3. 对有变化的文件：分块 → embedding → upsert 到 Chroma
4. （可选）调用 DeepSeek 为每个文档生成 Q&A 对，存入第二个 Chroma collection
5. 更新 .build_cache.json
```

支持参数：
- `--force`：强制全量重建
- `--raw-only`：只建原文索引，跳过 Q&A 生成
- `--source <file>`：只更新指定文件

### 4.5 检索器（`rag/retriever.py`）

**纯向量检索**（默认）：
```python
retriever = vectorstore.as_retriever(
    search_type="similarity",
    search_kwargs={"k": 5}
)
```

**混合检索**（推荐，通过环境变量开启 `USE_HYBRID=true`）：
```python
from langchain.retrievers import EnsembleRetriever
from langchain_community.retrievers import BM25Retriever

# 向量检索（语义）+ BM25（关键词）融合
retriever = EnsembleRetriever(
    retrievers=[vector_retriever, bm25_retriever],
    weights=[0.6, 0.4],   # 向量权重略高
)
```

**查询扩写**（对应原 `expandQuery`）：
```python
# 用 DeepSeek 生成 2-3 个同义查询，MultiQueryRetriever 自动合并去重
from langchain.retrievers import MultiQueryRetriever

retriever = MultiQueryRetriever.from_llm(
    retriever=base_retriever,
    llm=llm,
)
```

### 4.6 RAG Chain（`rag/pipeline.py`）

```python
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser
from langchain_core.runnables import RunnablePassthrough

# 系统提示词（对应原 buildSystemPrompt）
SYSTEM_PROMPT = """你是项目专属答疑助手。
请严格基于提供的知识库内容回答，不要编造文档中不存在的事实。
如果知识库信息不足，直接用你自身的知识回答，但要明确指出哪些是知识库内容，哪些是你的知识。

[知识库内容]
{context}
"""

rag_chain = (
    {"context": retriever | format_docs, "question": RunnablePassthrough()}
    | prompt
    | llm
    | StrOutputParser()
)
```

多轮对话通过 `RunnableWithMessageHistory` 或手动传入 `conversationHistory` 实现，对应原 `getHistory / appendHistory`。

### 4.7 飞书机器人（`bot.py`）

```python
import lark_oapi as lark
from lark_oapi.api.im.v1 import *

# 对应原 index.js 的核心逻辑，用 Python 重写
# WebSocket 长连接，无需公网 IP
client = lark.Client.builder() \
    .app_id(APP_ID) \
    .app_secret(APP_SECRET) \
    .build()

def do_p2_im_message_receive_v1(data: P2ImMessageReceiveV1) -> None:
    # 解析消息 → 调用 rag_chain.invoke() → 发送回复
    ...

ws_client = lark.ws.Client(
    APP_ID, APP_SECRET,
    event_handler=handler,
    log_level=lark.LogLevel.DEBUG
)
ws_client.start()  # 阻塞运行
```

保留所有现有功能：
- 消息去重（`processedMessageIds`）
- 历史消息过滤（`BOT_START_TIME`）
- `/reset` 清除对话历史
- 群聊白名单（`ALLOWED_CHAT_IDS`）
- @占位符清理

### 4.8 Markdown → 飞书富文本（`utils/markdown_to_lark.py`）

将原 `markdown-to-lark.js` 逐行移植为 Python，接口保持一致：

```python
def markdown_to_lark(text: str) -> list:
    """返回飞书 post 消息的 content 列表"""
    ...
```

---

## 五、配置文件（`.env.example`）

```ini
# 飞书应用凭证
APP_ID=
APP_SECRET=

# DeepSeek LLM（OpenAI 兼容接口）
DEEPSEEK_API_KEY=
DEEPSEEK_MODEL=deepseek-v4-flash
DEEPSEEK_BASE_URL=https://api.deepseek.com

# Embedding 配置
EMBEDDING_MODEL=BAAI/bge-large-zh-v1.5   # 本地模型
# EMBEDDING_MODEL=text-embedding-3-small  # 改用 OpenAI
# OPENAI_API_KEY=                         # 改用 OpenAI Embedding 时需要

# 向量检索
RAG_TOP_K=5
USE_HYBRID=false                          # true 开启混合检索（BM25+向量）
RAG_CONTEXT_MAX_CHARS=6000

# 多轮对话
MAX_HISTORY_TURNS=10
HISTORY_TTL_MINUTES=30

# 群聊白名单（逗号分隔）
# ALLOWED_CHAT_IDS=oc_xxx,oc_yyy

# 机器人人格设定
BOT_PERSONA=

# 飞书消息加密（可选）
ENCRYPT_KEY=
```

---

## 六、依赖清单（`requirements.txt`）

```
# 飞书 SDK
lark-oapi>=1.3.0

# LangChain 核心
langchain>=0.3.0
langchain-core>=0.3.0
langchain-community>=0.3.0
langchain-openai>=0.2.0          # DeepSeek 走 OpenAI 兼容接口
langchain-huggingface>=0.1.0     # 本地 Embedding
langchain-chroma>=0.1.0

# Embedding 与向量库
sentence-transformers>=3.0.0     # 本地运行 bge-large-zh-v1.5
chromadb>=0.5.0

# 混合检索（USE_HYBRID=true 时需要）
rank-bm25>=0.2.2

# 工具库
python-dotenv>=1.0.0
aiohttp>=3.9.0
```

首次运行 `build_knowledge.py` 时会自动下载 `bge-large-zh-v1.5` 模型（约 1.3GB），之后缓存在本地。

---

## 七、迁移步骤

### Phase 1：环境搭建
```batch
cd Desktop
mkdir robot-py
cd robot-py
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### Phase 2：代码迁移
1. 复制 `knowledge/` 目录到新项目
2. 移植 `markdown_to_lark.py`（JS → Python，逻辑对等）
3. 实现 `config.py`（读取 `.env`）
4. 实现 `rag/` 各模块
5. 实现 `bot.py`（飞书 WebSocket）
6. 实现 `build_knowledge.py`

### Phase 3：构建知识库
```batch
# 首次构建（会下载 bge 模型，约 5-10 分钟）
python build_knowledge.py

# 查看状态
python check_knowledge.py
```

### Phase 4：启动机器人
```batch
python bot.py
```

### Phase 5：验证与回归
- 用原有的典型问题测试，对比新旧方案的答案质量
- 重点测试口语化问法（原 BM25 版本薄弱的场景）

---

## 八、与原系统的功能对照

| 功能 | 原 Node.js | 新 Python |
|------|-----------|----------|
| 飞书 WebSocket | `@larksuiteoapi/node-sdk` | `lark-oapi` |
| 检索 | BM25 + jieba | 向量检索（bge） |
| 混合检索 | 无 | EnsembleRetriever（可选） |
| 查询扩写 | `expandQuery`（LLM） | `MultiQueryRetriever` |
| LLM | DeepSeek via openai SDK | `ChatOpenAI(base_url=...)` |
| 知识库构建 | `build-knowledge.js` | `build_knowledge.py` |
| 多轮对话 | 内存 Map | 内存 dict（相同逻辑） |
| 群聊白名单 | ✅ | ✅ |
| /reset 指令 | ✅ | ✅ |
| Markdown→飞书 | `markdown-to-lark.js` | `markdown_to_lark.py` |
| 文档链接引用 | `doc-link-map.json` | `doc_link_map.json` |
| 人格设定 | `BOT_PERSONA` | `BOT_PERSONA` |
| 对话缓存 | `conversation-cache.js` | 可选：同逻辑的 Python 版 |

---

## 九、预期效果与风险

### 效果提升
- **语义检索**：同义词、口语化表达的命中率显著提升
- **中文专业词汇**：bge-large-zh-v1.5 在游戏/技术文档类中文语料上表现好
- **混合检索**：向量 + BM25 的 RRF 融合，兼顾精确匹配和语义理解

### 主要风险与对策

| 风险 | 对策 |
|------|------|
| 首次构建慢（下载模型 + embedding 计算） | 只需一次，后续增量更新极快 |
| bge 模型需要 ~1.5GB RAM | 可改用更小的 bge-small-zh-v1.5（400MB），精度略低 |
| 向量检索对专有 ID（如 ActionID=1234）不如 BM25 精确 | 开启混合检索（`USE_HYBRID=true`）即可解决 |
| lark-oapi Python SDK 行为与 JS 版略有差异 | 参考官方 Python 示例，重点测试 WebSocket 重连逻辑 |

---

## 十、后续可扩展方向（不在本期范围）

- **Reranker**：在 Top-K 结果上加 cross-encoder 精排（如 bge-reranker-v2-m3）
- **父子检索**：小 chunk 检索，返回父 chunk 给 LLM（LangChain `ParentDocumentRetriever`）
- **在线更新**：飞书文档变更时 webhook 触发自动重建对应文件的向量
- **评估体系**：用 RAGAS 框架对检索质量和答案质量做自动评估
