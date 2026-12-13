from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
DEFAULT_REVIEWER_DASHBOARD_URL = "https://pashu-saathi-reviewer.vercel.app/"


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
    reviewer_dashboard_url: str = os.getenv("REVIEWER_DASHBOARD_URL", "").strip() or DEFAULT_REVIEWER_DASHBOARD_URL
    allowed_chat_ids: tuple[int, ...] = _ids("ALLOWED_TELEGRAM_CHAT_IDS")
    photo_analysis_chat_ids: tuple[int, ...] = _ids("PHOTO_ANALYSIS_CHAT_IDS") or allowed_chat_ids
    analyze_registered_farmer_photos: bool = os.getenv("ANALYZE_REGISTERED_FARMER_PHOTOS", "").strip() == "1"
    open_farmer_registration: bool = os.getenv("OPEN_FARMER_REGISTRATION", "").strip() == "1"
    farmer_profiles_enabled: bool = os.getenv("FARMER_PROFILES_ENABLED", "1") == "1"
    escalation_chat_ids: tuple[int, ...] = _ids("ESCALATION_CHAT_IDS")
    urgent_escalation_chat_ids: tuple[int, ...] = _ids("URGENT_ESCALATION_CHAT_IDS")
    emergency_windows_enabled: bool = os.getenv("EMERGENCY_WINDOWS_ENABLED", "1") == "1"
    standard_broadcast_enabled: bool = os.getenv("STANDARD_BROADCAST_ENABLED", "1") == "1"
    emergency_vip_seconds: int = max(1, int(os.getenv("EMERGENCY_VIP_SECONDS", "300")))
    emergency_regular_seconds: int = max(1, int(os.getenv("EMERGENCY_REGULAR_SECONDS", "600")))
    consultation_commission_bps: int = int(os.getenv("CONSULTATION_COMMISSION_BPS", "500"))
    lyzr_api_key: str = os.getenv("LYZR_API_KEY", "").strip()
    lyzr_agent_id: str = os.getenv("LYZR_AGENT_ID", "").strip()
    lyzr_user_id: str = os.getenv("LYZR_USER_ID", "pashu-saathi-demo").strip()
    whisper_model: str = os.getenv("WHISPER_MODEL", "small").strip()
    whisper_device: str = os.getenv("WHISPER_DEVICE", "cpu").strip()
    whisper_compute_type: str = os.getenv("WHISPER_COMPUTE_TYPE", "int8").strip()
    retry_interval_seconds: int = int(os.getenv("RETRY_INTERVAL_SECONDS", "60"))
    retries_before_fallback: int = int(os.getenv("RETRIES_BEFORE_FALLBACK", "1"))


settings = Settings()
