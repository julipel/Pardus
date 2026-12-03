"""Сборка ассистента из настроек — общая для бота, API и скриптов."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .assistant import Assistant
from .config import Settings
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


def build_index(settings: Settings, llm: OpenAIClient) -> SearchIndex:
    chunks = load_chunks(settings.chunks_path)
    log.info("Считаю эмбеддинги для %d фрагментов…", len(chunks))
    return SearchIndex.build(chunks, llm.embed, settings.embedding_model, settings.index_dir)


def create_app(settings: Settings) -> App:
    llm = OpenAIClient(settings)
    chunks = load_chunks(settings.chunks_path)
    index = SearchIndex.load(chunks, llm.embed, settings.embedding_model, settings.index_dir)
    if index.is_stale:
        log.info("Индекс эмбеддингов отсутствует или устарел — пересобираю.")
        index = build_index(settings, llm)
    storage = Storage(settings.db_path)
    assistant = Assistant(index, llm.chat, storage, top_k=settings.top_k, model_name=settings.model_name)
    log.info("Готово: %d фрагментов, индекс %s, модель %s", len(chunks), index.version, settings.model_name)
    return App(settings, llm, index, storage, assistant)


def reindex(app: App) -> int:
    """Пересчитать эмбеддинги из knowledge/chunks.jsonl и сбросить кеш (для /reindex)."""
    app.index = build_index(app.settings, app.llm)
    app.assistant.index = app.index
    app.storage.cache_clear()
    return len(app.index.chunks)
