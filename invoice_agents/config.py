"""Runtime configuration loaded from the environment (.env supported).

The API key is read here and nowhere else; it is never logged or echoed.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# Business rules
HIGH_VALUE_THRESHOLD = 10_000.00
PRICE_TOLERANCE = 0.10          # unit price > 10% off inventory price -> warning
MONEY_TOLERANCE = 0.01          # rounding slack for math checks
MAX_QUANTITY = 10_000           # anything above is treated as absurd

# Input guardrails
ALLOWED_EXTENSIONS = {".txt", ".json", ".csv", ".xml", ".pdf"}
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 20_000

# Agent loop limits
MAX_INGEST_RETRIES = 2
MAX_CRITIC_ROUNDS = 2


@dataclass(frozen=True)
class Settings:
    api_key: str | None
    model: str | None
    base_url: str
    db_path: Path
    log_dir: Path

    @property
    def online(self) -> bool:
        """LLM mode is available only with both a key and a model name."""
        return bool(self.api_key and self.model)


def get_settings() -> Settings:
    return Settings(
        api_key=os.getenv("XAI_API_KEY") or None,
        model=os.getenv("XAI_MODEL") or None,
        base_url=os.getenv("XAI_BASE_URL", "https://api.x.ai/v1"),
        db_path=PROJECT_ROOT / os.getenv("INVOICE_DB_PATH", "inventory.db"),
        log_dir=PROJECT_ROOT / os.getenv("LOG_DIR", "logs"),
    )
