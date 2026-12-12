import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# 飞书
APP_ID = os.getenv("APP_ID", "")
APP_SECRET = os.getenv("APP_SECRET", "")

# LLM
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

# Embedding
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-large-zh-v1.5"
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL)
EMBEDDING_DEVICE = os.getenv("EMBEDDING_DEVICE", "cpu")
EMBEDDING_MODEL_PATH = os.getenv("EMBEDDING_MODEL_PATH", "").strip()

# 检索
RAG_TOP_K = int(os.getenv("RAG_TOP_K", "5"))
RAG_CONTEXT_MAX_CHARS = int(os.getenv("RAG_CONTEXT_MAX_CHARS", "6000"))
USE_HYBRID = os.getenv("USE_HYBRID", "false").lower() == "true"
HYBRID_VECTOR_WEIGHT = float(os.getenv("HYBRID_VECTOR_WEIGHT", "0.6"))

# 对话
MAX_HISTORY_TURNS = int(os.getenv("MAX_HISTORY_TURNS", "10"))
HISTORY_TTL_MINUTES = int(os.getenv("HISTORY_TTL_MINUTES", "30"))

# 机器人
BOT_PERSONA = os.getenv("BOT_PERSONA", "")
ALLOWED_CHAT_IDS: set[str] = set(
    s.strip()
    for s in os.getenv("ALLOWED_CHAT_IDS", "").split(",")
    if s.strip()
)

# 路径
BASE_DIR = Path(__file__).parent
FEISHU_SOURCES_FILE = BASE_DIR / "feishu_sources.json"
RAG_GROUNDED = os.getenv("RAG_GROUNDED", "false").strip().lower() == "true"
FEISHU_INDEX_DIR = BASE_DIR / "chroma_db" / ("feishu-grounded" if RAG_GROUNDED else "feishu")
