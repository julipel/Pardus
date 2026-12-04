"""Сборка ассистента из настроек — общая для бота, API и скриптов."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .assistant import Assistant
from .config import Settings
from .filelock import exclusive_lock
from .limits import LLMBudget
from .llm import OpenAIClient
from .search import SearchIndex, load_chunks
from .storage import Storage

log = logging.getLogger("pardus")


@dataclass
class App:
    settings: Settings
    llm: OpenAIClient
    index: SearchIndex
    storage: Storage
    assistant: Assistant


def load_index(settings: Settings, llm: OpenAIClient) -> SearchIndex:
    """Только загрузка. Без индекса или с устаревшим — работаем на BM25 и предупреждаем в логе."""
    chunks = load_chunks(settings.chunks_path)
    index = SearchIndex.load(chunks, llm.embed, settings.embedding_model, settings.index_dir)
    if index.is_stale:
        log.warning("Индекс эмбеддингов не используется (%s). Поиск только BM25. "
                    "Соберите индекс: python -m scripts.build_index", index.status)
    return index


def build_index(settings: Settings, llm: OpenAIClient) -> SearchIndex:
    """Пересчитать эмбеддинги и атомарно записать индекс. Вызывается только из scripts.build_index.

    Под файловой блокировкой: второй одновременный запуск получит LockBusy, а не испортит файл.
    """
    with exclusive_lock(settings.index_dir / ".build.lock"):
        chunks = load_chunks(settings.chunks_path)
        log.info("Считаю эмбеддинги для %d фрагментов…", len(chunks))
        index = SearchIndex.build(chunks, llm.embed, settings.embedding_model)
        path = index.save(settings.index_dir)
        log.info("Индекс записан: %s", path)
        return index


def make_budget(settings: Settings, storage: Storage) -> LLMBudget:
    """Суточный бюджет: общий и по каналам, плюс потолок в минуту для виджета (Н6)."""
    return LLMBudget(storage, settings.daily_llm_limit,
                     per_channel={"web": settings.daily_llm_limit_web, "telegram": settings.daily_llm_limit_telegram},
                     per_minute={"web": settings.web_llm_per_minute})


def create_app(settings: Settings) -> App:
    settings.validate_for_service()
    llm = OpenAIClient(settings)
    index = load_index(settings, llm)
    storage = Storage(settings.db_path, salt=settings.log_salt, retention_days=settings.log_retention_days,
                      cache_ttl_days=settings.cache_ttl_days)
    assistant = Assistant(index, llm.chat, storage, top_k=settings.top_k, model_name=settings.model_name,
                          daily_llm_limit=settings.daily_llm_limit, budget=make_budget(settings, storage))
    if settings.daily_llm_limit <= 0:
        log.warning("DAILY_LLM_LIMIT=0: суточного лимита вызовов модели нет")
    log.info("Готово: %d фрагментов, индекс %s (%s), модель %s",
             len(index.chunks), index.version, index.status, settings.model_name)
    return App(settings, llm, index, storage, assistant)


def reload_index(app: App) -> SearchIndex:
    """Перечитать с диска фрагменты и индекс, собранный scripts.build_index (для /reindex), и сбросить кеш."""
    index = load_index(app.settings, app.llm)
    app.index = index
    app.assistant.index = index
    app.storage.cache_clear()
    return index
