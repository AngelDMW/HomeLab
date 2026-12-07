import os
from pathlib import Path

DATA_DIR = Path(os.getenv("DEV_FACTORY_DATA_DIR", "/app/data"))
DB_PATH = DATA_DIR / "dev_ledger.sqlite3"

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
CORP_INTERNAL_TOKEN = os.getenv("CORP_INTERNAL_TOKEN", "").strip()
SENTINEL_URL = os.getenv("SENTINEL_URL", "http://192.168.1.3:9090").strip().rstrip("/")
DEV_FACTORY_DEFAULT_MODEL = os.getenv("DEV_FACTORY_DEFAULT_MODEL", "google/gemini-2.5-flash").strip()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
CORP_TELEGRAM_CHAT_ID = os.getenv("CORP_TELEGRAM_CHAT_ID", "").strip()
DEV_FACTORY_WEBHOOK_SECRET = os.getenv("DEV_FACTORY_WEBHOOK_SECRET", "").strip()

POLLER_INTERVAL_SEC = int(os.getenv("DEV_FACTORY_POLLER_INTERVAL", "10"))
AUTOPILOT_INTERVAL_SEC = int(os.getenv("DEV_FACTORY_AUTOPILOT_INTERVAL", "60"))
ROADMAP_SYNC_INTERVAL_SEC = int(os.getenv("DEV_FACTORY_ROADMAP_INTERVAL", "900"))
SSE_POLL_INTERVAL_SEC = int(os.getenv("DEV_FACTORY_SSE_INTERVAL", "6"))
POLLER_LOCK_PATH = os.getenv("DEV_FACTORY_POLLER_LOCK", "/tmp/dev_factory_poller.lock")
