"""Repeatable configuration loaded from environment (.env) and workflow_rules.json."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

def _load_dotenv_fallback(path: Path) -> bool:
    if not path.exists():
        return False
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
    return True


try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(dotenv_path: Any = None, *_args: Any, **_kwargs: Any) -> bool:
        return _load_dotenv_fallback(Path(dotenv_path) if dotenv_path else Path(".env"))

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _load_rules(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Settings:
    llm_base_url: str = field(default_factory=lambda: os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/"))
    llm_api_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "gpt-4o-mini"))
    db_path: Path = field(default_factory=lambda: Path(os.getenv("DB_PATH", str(BASE_DIR / "bi_platform.db"))))
    rules_path: Path = field(default_factory=lambda: Path(os.getenv("WORKFLOW_RULES_PATH", str(BASE_DIR / "workflow_rules.json"))))
    chunk_size: int = field(default_factory=lambda: int(os.getenv("CHUNK_SIZE", "600")))
    chunk_overlap: int = field(default_factory=lambda: int(os.getenv("CHUNK_OVERLAP", "100")))
    bm25_top_k: int = field(default_factory=lambda: int(os.getenv("BM25_TOP_K", "6")))
    max_retries: int = field(default_factory=lambda: int(os.getenv("MAX_RETRIES", "3")))
    retry_backoff: float = field(default_factory=lambda: float(os.getenv("RETRY_BACKOFF_SECONDS", "1.0")))
    request_timeout: float = field(default_factory=lambda: float(os.getenv("REQUEST_TIMEOUT_SECONDS", "30")))

    @property
    def rules(self) -> dict[str, Any]:
        return _load_rules(self.rules_path)


def get_settings() -> Settings:
    return Settings()

