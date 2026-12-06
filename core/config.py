
import os
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")

DATA_DIR = BASE_DIR / "data"
INVOICE_DIR = DATA_DIR / "invoices"
DATABASE_PATH = BASE_DIR / "inventory.db"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "processing.jsonl"

SUPPORTED_FORMATS = {".pdf", ".txt", ".json", ".csv", ".xml"}

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "ollama").lower()

XAI_API_KEY = os.getenv("XAI_API_KEY", "")
XAI_BASE_URL = os.getenv("XAI_BASE_URL", "https://api.x.ai/v1")
XAI_MODEL = os.getenv("XAI_MODEL", "grok-3")

OLLAMA_BASE_URL = os.getenv(
    "OLLAMA_BASE_URL", "http://localhost:11434/v1"
)
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")

APPROVAL_THRESHOLD = 10000
MAX_REFLECTION_ATTEMPTS = 2
MAX_EXTRACTION_ATTEMPTS = 3

DEFAULT_CURRENCY = "USD"