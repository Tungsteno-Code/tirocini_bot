"""Configuration loader for tirocini-bot."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
from typing import Any

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "si", "sì", "on"}


def _parse_csv(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(item.strip().lower() for item in value.split(",") if item.strip())


def _default_agy_path() -> str:
    return shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    allowed_user_id: int
    dry_run: bool = True

    agy_path: str = field(default_factory=_default_agy_path)
    agy_model: str = "gemini-helium-medium"
    agy_timeout_seconds: int = 120

    min_relevance_score: int = 55
    high_score_alert_threshold: int = 80
    company_cooldown_days: int = 30
    follow_up_days: int = 12
    max_emails_per_day: int = 10

    db_path: Path = BASE_DIR / "data" / "tirocini.db"
    profile_path: Path = BASE_DIR / "profile.json"
    sources_path: Path = BASE_DIR / "sources.json"
    cv_it_pdf_path: Path = BASE_DIR / "cv_it.pdf"
    cv_en_pdf_path: Path = BASE_DIR / "cv_en.pdf"

    email_enabled: bool = False
    email_address: str = ""
    email_from_name: str = ""
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    gmail_app_password: str = ""
    imap_folder: str = "INBOX"
    email_lookback_days: int = 14
    email_alert_senders: tuple[str, ...] = field(default_factory=tuple)
    email_alert_subject_keywords: tuple[str, ...] = field(default_factory=tuple)

    profile: dict[str, Any] = field(default_factory=dict)
    sources: dict[str, Any] = field(default_factory=dict)


def load_json_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(
            f"File di configurazione mancante: {path}. Copia il relativo *.example.json e personalizzalo."
        )
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Il file JSON deve contenere un oggetto radice: {path}")
    return data


def _resolve_path(env_key: str, default: Path) -> Path:
    raw = os.getenv(env_key, "").strip()
    return Path(raw).expanduser() if raw else default


def load_settings(
    env_path: Path | None = None,
    *,
    require_telegram: bool = True,
) -> Settings:
    """Load settings from .env and JSON config files."""
    if env_path is None:
        env_path = BASE_DIR / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    user_id_raw = os.getenv("ALLOWED_USER_ID", "").strip()

    if require_telegram:
        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN non impostato nel file .env.")
        if not user_id_raw or not user_id_raw.isdigit() or int(user_id_raw) <= 0:
            raise ValueError("ALLOWED_USER_ID deve essere un intero positivo nel file .env.")
        allowed_user_id = int(user_id_raw)
    else:
        allowed_user_id = int(user_id_raw) if user_id_raw.isdigit() else 0

    profile_path = _resolve_path("PROFILE_PATH", BASE_DIR / "profile.json")
    sources_path = _resolve_path("SOURCES_PATH", BASE_DIR / "sources.json")
    profile = load_json_file(profile_path)
    sources = load_json_file(sources_path)

    agy_raw = os.getenv("AGY_PATH", "").strip()
    agy_path = agy_raw if (agy_raw and agy_raw != "agy") else _default_agy_path()

    settings = Settings(
        telegram_bot_token=token,
        allowed_user_id=allowed_user_id,
        dry_run=_parse_bool(os.getenv("DRY_RUN"), default=True),
        agy_path=agy_path,
        agy_model=os.getenv("AGY_MODEL", "gemini-helium-medium").strip(),
        agy_timeout_seconds=int(os.getenv("AGY_TIMEOUT_SECONDS", "120")),
        min_relevance_score=int(os.getenv("MIN_RELEVANCE_SCORE", "55")),
        high_score_alert_threshold=int(os.getenv("HIGH_SCORE_ALERT_THRESHOLD", "80")),
        company_cooldown_days=int(os.getenv("COMPANY_COOLDOWN_DAYS", "30")),
        follow_up_days=int(os.getenv("FOLLOW_UP_DAYS", "12")),
        max_emails_per_day=int(os.getenv("MAX_EMAILS_PER_DAY", "10")),
        db_path=_resolve_path("DB_PATH", BASE_DIR / "data" / "tirocini.db"),
        profile_path=profile_path,
        sources_path=sources_path,
        cv_it_pdf_path=_resolve_path("CV_IT_PDF_PATH", BASE_DIR / "cv_it.pdf"),
        cv_en_pdf_path=_resolve_path("CV_EN_PDF_PATH", BASE_DIR / "cv_en.pdf"),
        email_enabled=_parse_bool(os.getenv("EMAIL_ENABLED"), default=False),
        email_address=os.getenv("EMAIL_ADDRESS", str(profile.get("email", ""))).strip(),
        email_from_name=os.getenv("EMAIL_FROM_NAME", str(profile.get("full_name", ""))).strip(),
        imap_host=os.getenv("IMAP_HOST", "imap.gmail.com").strip(),
        imap_port=int(os.getenv("IMAP_PORT", "993")),
        smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
        smtp_port=int(os.getenv("SMTP_PORT", "465")),
        gmail_app_password=os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip(),
        imap_folder=os.getenv("IMAP_FOLDER", "INBOX").strip(),
        email_lookback_days=int(os.getenv("EMAIL_LOOKBACK_DAYS", "14")),
        email_alert_senders=_parse_csv(
            os.getenv(
                "EMAIL_ALERT_SENDERS",
                "indeed,indeedemail,almalaurea,polito,linkedin,stepstone,infojobs,glassdoor,subito",
            )
        ),
        email_alert_subject_keywords=_parse_csv(
            os.getenv(
                "EMAIL_ALERT_SUBJECT_KEYWORDS",
                "tirocinio,stage,internship,trainee,opportunita,offerta,nuova posizione",
            )
        ),
        profile=profile,
        sources=sources,
    )

    if settings.email_enabled and not settings.gmail_app_password:
        raise ValueError("EMAIL_ENABLED=true ma GMAIL_APP_PASSWORD è vuota nel .env.")
    if settings.email_enabled and not settings.email_address:
        raise ValueError("EMAIL_ENABLED=true ma EMAIL_ADDRESS è vuota nel .env.")

    return settings
