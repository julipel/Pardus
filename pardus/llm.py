"""Тонкая обёртка над OpenAI: эмбеддинги и чат. Всё остальное от неё не зависит."""

from __future__ import annotations

from typing import List, Optional, Sequence

import numpy as np

from .config import Settings


class LLMError(Exception):
    """Ошибка обращения к модели. Текст можно показать пользователю."""


class OpenAIClient:
    def __init__(self, settings: Settings):
        from openai import OpenAI  # импорт здесь, чтобы тесты работали без пакета

        if not settings.openai_api_key:
            raise LLMError("Не задан OPENAI_API_KEY")
        self.s = settings
        self.client = OpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url)

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        try:
            r = self.client.embeddings.create(model=self.s.embedding_model, input=list(texts))
        except Exception as e:  # noqa: BLE001
            raise LLMError(f"Ошибка эмбеддингов: {e}") from e
        return np.array([d.embedding for d in r.data], dtype=np.float32)

    def chat(self, messages: List[dict], max_tokens: Optional[int] = None) -> str:
        kwargs = dict(model=self.s.model_name, messages=messages)
        if self.s.temperature is not None:
            kwargs["temperature"] = self.s.temperature
        try:
            r = self.client.chat.completions.create(max_completion_tokens=max_tokens or self.s.max_tokens, **kwargs)
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            if "insufficient_quota" in msg or "quota" in msg:
                raise LLMError("Сервис временно недоступен: закончился баланс API.") from e
            if "rate" in msg and "limit" in msg:
                raise LLMError("Слишком много запросов, попробуйте через минуту.") from e
            raise LLMError("Не удалось получить ответ от модели, попробуйте позже.") from e
        return (r.choices[0].message.content or "").strip()
