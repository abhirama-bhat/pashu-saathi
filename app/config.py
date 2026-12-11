from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


def _ids(name: str) -> tuple[int, ...]:
    values = os.getenv(name, "").strip()
    if not values:
        return ()
    return tuple(int(value.strip()) for value in values.split(",") if value.strip())


@dataclass(frozen=True)
class Settings:
    database_path: Path = ROOT / "data" / "pashu_saathi.sqlite3"
    uploads_path: Path = ROOT / "data" / "uploads"
    model_cache_path: Path = ROOT / "models"
    rules_path: Path = ROOT / "data" / "rules.json"
    templates_path: Path = ROOT / "data" / "templates.json"
    telegram_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat_ids: tuple[int, ...] = _ids("ALLOWED_TELEGRAM_CHAT_IDS")
    escalation_chat_ids: tuple[int, ...] = _ids("ESCALATION_CHAT_IDS")
    urgent_escalation_chat_ids: tuple[int, ...] = _ids("URGENT_ESCALATION_CHAT_IDS")
    llm_provider: str = os.getenv("LLM_PROVIDER", "lyzr").strip().lower()
    llm_base_url: str = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
    llm_api_key: str = os.getenv("LLM_API_KEY", "").strip()
    llm_model: str = os.getenv("LLM_MODEL", "").strip()
    lyzr_api_key: str = os.getenv("LYZR_API_KEY", "").strip()
    lyzr_agent_id: str = os.getenv("LYZR_AGENT_ID", "").strip()
    lyzr_user_id: str = os.getenv("LYZR_USER_ID", "pashu-saathi-demo").strip()
    whisper_model: str = os.getenv("WHISPER_MODEL", "small").strip()
    whisper_device: str = os.getenv("WHISPER_DEVICE", "cpu").strip()
    whisper_compute_type: str = os.getenv("WHISPER_COMPUTE_TYPE", "int8").strip()
    retry_interval_seconds: int = int(os.getenv("RETRY_INTERVAL_SECONDS", "60"))
    retries_before_fallback: int = int(os.getenv("RETRIES_BEFORE_FALLBACK", "1"))


settings = Settings()
