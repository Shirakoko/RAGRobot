import os
from dotenv import load_dotenv

load_dotenv()

# 飞书
APP_ID = os.environ["APP_ID"]
APP_SECRET = os.environ["APP_SECRET"]
ENCRYPT_KEY = os.getenv("ENCRYPT_KEY", "")

# LLM
DEEPSEEK_API_KEY = os.environ["DEEPSEEK_API_KEY"]
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

# Embedding
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "BAAI/bge-large-zh-v1.5")
EMBEDDING_DEVICE = os.getenv("EMBEDDING_DEVICE", "cpu")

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
import pathlib
BASE_DIR = pathlib.Path(__file__).parent
KNOWLEDGE_DIR = BASE_DIR / "knowledge"
CHROMA_DIR = BASE_DIR / "chroma_db"
DOC_LINK_MAP_FILE = BASE_DIR / "doc_link_map.json"
