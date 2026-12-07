"""Настройки из переменных окружения (.env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Set, Tuple

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
# Переменные окружения (EnvironmentFile в systemd) важнее .env
load_dotenv(ROOT / ".env", override=False)


def _ids(raw: Optional[str]) -> Set[str]:
    return {x.strip() for x in (raw or "").split(",") if x.strip()}


def _list(raw: Optional[str]) -> Tuple[str, ...]:
    return tuple(x.strip().rstrip("/") for x in (raw or "").split(",") if x.strip())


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
    max_tokens: int = 1500
    embedding_model: str = "text-embedding-3-small"
    llm_timeout: float = 40.0              # с на один запрос к чату (nginx ждёт 90 с: 40 × 2 попытки укладываются)
    embed_timeout: float = 15.0            # с на эмбеддинг вопроса; при сбое поиск откатывается на BM25
    llm_max_retries: int = 1

    top_k: int = 6                         # фрагментов в контекст на один аппарат
    chunks_path: Path = ROOT / "knowledge" / "chunks.jsonl"
    index_dir: Path = ROOT / "data" / "index"
    db_path: Path = ROOT / "data" / "pardus.db"

    # ── защита от злоупотреблений ──
    allowed_origins: Tuple[str, ...] = ()  # CORS: сайты, где встроен виджет; пусто — только свой домен
    daily_llm_limit: int = 300             # вызовов модели в сутки на бота и API вместе; 0 — без лимита
    daily_llm_limit_web: int = 200         # из них виджету не больше (атака на виджет не отключает бота); 0 — без своего
    daily_llm_limit_telegram: int = 0      # из них боту не больше; 0 — без своего (остаток общего)
    web_llm_per_minute: int = 10           # вызовов модели в минуту от виджета всего, со всех IP; 0 — без потолка
    rate_per_minute: int = 6               # вопросов с одного IP / от одного пользователя Telegram
    rate_per_day: int = 120
    session_per_minute: int = 4            # вопросов в одной сессии виджета
    session_per_day: int = 60

    # ── журнал запросов ──
    cache_ttl_days: int = 7                # ответ из кеша не старше; 0 — кеш выключен
    log_salt: str = ""                     # секрет для HMAC идентификаторов пользователей (обязателен)
    log_retention_days: int = 90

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
            allowed_origins=_list(e("ALLOWED_ORIGINS")),
            daily_llm_limit=int(e("DAILY_LLM_LIMIT", str(cls.daily_llm_limit))),
            daily_llm_limit_web=int(e("DAILY_LLM_LIMIT_WEB", str(cls.daily_llm_limit_web))),
            daily_llm_limit_telegram=int(e("DAILY_LLM_LIMIT_TELEGRAM", str(cls.daily_llm_limit_telegram))),
            web_llm_per_minute=int(e("WEB_LLM_PER_MINUTE", str(cls.web_llm_per_minute))),
            rate_per_minute=int(e("RATE_PER_MINUTE", str(cls.rate_per_minute))),
            rate_per_day=int(e("RATE_PER_DAY", str(cls.rate_per_day))),
            session_per_minute=int(e("SESSION_PER_MINUTE", str(cls.session_per_minute))),
            session_per_day=int(e("SESSION_PER_DAY", str(cls.session_per_day))),
            cache_ttl_days=int(e("CACHE_TTL_DAYS", str(cls.cache_ttl_days))),
            log_salt=e("LOG_SALT", "") or "",
            log_retention_days=int(e("LOG_RETENTION_DAYS", str(cls.log_retention_days))),
        )

    def validate_for_service(self) -> None:
        """Проверки перед запуском бота/API. ConfigError → код выхода 78 (systemd не перезапускает)."""
        if len(self.log_salt) < 16:
            raise ConfigError("LOG_SALT не задан или короче 16 символов (сгенерируйте: openssl rand -hex 32)")
        if self.log_retention_days < 1:
            raise ConfigError("LOG_RETENTION_DAYS должен быть ≥ 1")


class ConfigError(Exception):
    """Неверная конфигурация: сервис не должен стартовать и не должен перезапускаться в цикле."""


def get_settings() -> Settings:
    return Settings.from_env()
