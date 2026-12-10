import logging
import os
from pathlib import Path
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Base directories
BASE_DIR = Path(__file__).resolve().parent
KNOWLEDGE_BASE_DIR = BASE_DIR / "knowledge_base"
UPLOADS_DIR = BASE_DIR / "uploads"
CHROMA_DB_DIR = BASE_DIR / "chroma_db"

# Ensure directories exist
for directory in [KNOWLEDGE_BASE_DIR, UPLOADS_DIR, CHROMA_DB_DIR]:
    directory.mkdir(parents=True, exist_ok=True)

# Knowledge Base Categories
CATEGORIES = [
    "Companies", "DSA", "Resume", "HR", "Aptitude",
    "React", "Python", "SQL", "DBMS", "OS", "Networks"
]

for category in CATEGORIES:
    (KNOWLEDGE_BASE_DIR / category).mkdir(exist_ok=True)

# Ollama Settings
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3.2:3b")
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
OLLAMA_NUM_PREDICT = int(os.getenv("OLLAMA_NUM_PREDICT", "350"))

# Embeddings Settings
EMBEDDING_MODEL_NAME = "all-MiniLM-L6-v2"
COLLECTION_NAME = "placement_knowledge"

# File size limit (20 MB)
MAX_FILE_SIZE = 20 * 1024 * 1024

# CORS Origins (comma-separated)
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "http://localhost:5173,http://localhost:3000").split(",")
    if origin.strip()
]

# Server & Logging Settings
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))
UVICORN_RELOAD = os.getenv("UVICORN_RELOAD", "false").lower() == "true"
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Authentication & Authorization Settings
FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "placement-3558b")
FIREBASE_CREDENTIALS_PATH = os.getenv("FIREBASE_CREDENTIALS_PATH", "").strip()
SESSION_TTL_HOURS = int(os.getenv("SESSION_TTL_HOURS", "168"))
ADMIN_EMAILS = {
    email.strip().lower()
    for email in os.getenv("ADMIN_EMAILS", "").split(",")
    if email.strip()
}


def configure_logging() -> None:
    """Configure application-wide structured logging."""
    logging.basicConfig(
        level=getattr(logging, LOG_LEVEL, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
