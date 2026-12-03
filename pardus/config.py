"""Настройки из переменных окружения (.env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Set

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=True)


def _ids(raw: Optional[str]) -> Set[str]:
    return {x.strip() for x in (raw or "").split(",") if x.strip()}


def _opt_float(raw: Optional[str]) -> Optional[float]:
    return float(raw.strip()) if raw is not None and raw.strip() else None


@dataclass(frozen=True)
class Settings:
    openai_api_key: Optional[str] = None
    openai_base_url: Optional[str] = None
    telegram_bot_token: Optional[str] = None
    telegram_admin_ids: Set[str] = field(default_factory=set)

    model_name: str = "gpt-4.1-mini"
    temperature: Optional[float] = None    # не задано — не передавать; reasoning-моделям не передаётся никогда
    max_tokens: int = 900
    embedding_model: str = "text-embedding-3-small"
    llm_timeout: float = 40.0              # с на один запрос к чату (nginx ждёт 90 с: 40 × 2 попытки укладываются)
    embed_timeout: float = 15.0            # с на эмбеддинг вопроса; при сбое поиск откатывается на BM25
    llm_max_retries: int = 1

    top_k: int = 6                         # фрагментов в контекст на один аппарат
    chunks_path: Path = ROOT / "knowledge" / "chunks.jsonl"
    index_dir: Path = ROOT / "data" / "index"
    db_path: Path = ROOT / "data" / "pardus.db"

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.getenv
        return cls(
            openai_api_key=e("OPENAI_API_KEY"),
            openai_base_url=e("OPENAI_BASE_URL") or None,
            telegram_bot_token=e("TELEGRAM_BOT_TOKEN"),
            telegram_admin_ids=_ids(e("TELEGRAM_ADMIN_IDS")),
            model_name=e("MODEL_NAME", cls.model_name),
            temperature=_opt_float(e("TEMPERATURE")),
            max_tokens=int(e("MAX_TOKENS", str(cls.max_tokens))),
            embedding_model=e("EMBEDDING_MODEL", cls.embedding_model),
            llm_timeout=float(e("LLM_TIMEOUT", str(cls.llm_timeout))),
            embed_timeout=float(e("EMBED_TIMEOUT", str(cls.embed_timeout))),
            llm_max_retries=int(e("LLM_MAX_RETRIES", str(cls.llm_max_retries))),
            top_k=int(e("TOP_K", str(cls.top_k))),
            chunks_path=Path(e("CHUNKS_PATH", str(cls.chunks_path))),
            index_dir=Path(e("INDEX_DIR", str(cls.index_dir))),
            db_path=Path(e("DB_PATH", str(cls.db_path))),
        )


def get_settings() -> Settings:
    return Settings.from_env()
