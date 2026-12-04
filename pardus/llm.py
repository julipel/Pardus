"""Тонкая обёртка над OpenAI: эмбеддинги и чат. Всё остальное от неё не зависит."""

from __future__ import annotations

import logging
import re
from contextvars import ContextVar
from typing import Callable, List, Optional, Sequence

import numpy as np

from .config import Settings

log = logging.getLogger("pardus.llm")

# Модели, которые не принимают temperature ≠ 1 (reasoning): o1/o3/o4…, gpt-5*, gpt-6*.
_NO_TEMPERATURE_RE = re.compile(r"^(o\d|gpt-[5-9])", re.I)


# Н6: повторный вызов модели (после обрезанного ответа) тоже тратит бюджет. Assistant кладёт сюда функцию,
# которая засчитывает ещё один вызов своего канала и возвращает False, если бюджет исчерпан.
extra_call_gate: ContextVar[Optional[Callable[[], bool]]] = ContextVar("extra_call_gate", default=None)


class LLMError(Exception):
    """Ошибка обращения к модели. str(e) — текст для пользователя, .code — короткая причина для журнала."""

    def __init__(self, message: str, code: str = "llm_error"):
        super().__init__(message)
        self.code = code


def model_accepts_temperature(model: str) -> bool:
    return not _NO_TEMPERATURE_RE.match(model or "")


def describe_error(e: BaseException) -> str:
    """Короткое описание исключения OpenAI для журнала: класс, HTTP-код, код ошибки, параметр, request_id."""
    parts = [type(e).__name__]
    for attr in ("status_code", "code", "param", "request_id"):
        v = getattr(e, attr, None)
        if v:
            parts.append(f"{attr}={v}")
    return " ".join(parts)


def _is_quota(e: BaseException) -> bool:
    code = getattr(e, "code", None) or ""
    return code == "insufficient_quota" or "insufficient_quota" in str(e)


class OpenAIClient:
    def __init__(self, settings: Settings):
        import openai  # импорт здесь, чтобы тесты работали без пакета

        if not settings.openai_api_key:
            raise LLMError("Не задан OPENAI_API_KEY", code="no_api_key")
        self.s = settings
        self._openai = openai
        timeout = openai.Timeout(settings.llm_timeout, connect=5.0)
        self.client = openai.OpenAI(
            api_key=settings.openai_api_key, base_url=settings.openai_base_url,
            timeout=timeout, max_retries=settings.llm_max_retries,
        )
        self._embed_client = self.client.with_options(timeout=openai.Timeout(settings.embed_timeout, connect=5.0))
        # temperature передаём, только если она задана и модель её принимает;
        # если API всё равно отверг параметр — запоминаем и больше не шлём.
        self._send_temperature = settings.temperature is not None and model_accepts_temperature(settings.model_name)

    # ── эмбеддинги ──

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        try:
            r = self._embed_client.embeddings.create(model=self.s.embedding_model, input=list(texts))
        except Exception as e:  # noqa: BLE001
            log.warning("Ошибка эмбеддингов: %s", describe_error(e))
            raise LLMError("Ошибка эмбеддингов", code=describe_error(e)) from e
        return np.array([d.embedding for d in r.data], dtype=np.float32)

    # ── чат ──

    def chat(self, messages: List[dict], max_tokens: Optional[int] = None) -> str:
        o = self._openai
        kwargs = dict(model=self.s.model_name, messages=messages,
                      max_completion_tokens=max_tokens or self.s.max_tokens)
        if self._send_temperature:
            kwargs["temperature"] = self.s.temperature
        try:
            try:
                r = self.client.chat.completions.create(**kwargs)
            except o.BadRequestError as e:
                if getattr(e, "param", None) == "temperature" and "temperature" in kwargs:
                    log.warning("Модель %s не принимает temperature — повторяю без неё", self.s.model_name)
                    self._send_temperature = False
                    kwargs.pop("temperature")
                    r = self.client.chat.completions.create(**kwargs)
                else:
                    raise
        except o.RateLimitError as e:
            log.error("OpenAI 429: %s", describe_error(e))
            if _is_quota(e):
                raise LLMError("Сервис временно недоступен: закончился баланс API.", code=describe_error(e)) from e
            raise LLMError("Слишком много запросов, попробуйте через минуту.", code=describe_error(e)) from e
        except o.APITimeoutError as e:
            log.error("OpenAI таймаут: %s", describe_error(e))
            raise LLMError("Модель не ответила вовремя, попробуйте ещё раз.", code=describe_error(e)) from e
        except Exception as e:  # noqa: BLE001 — 400/401/5xx/сеть
            log.error("Ошибка OpenAI: %s: %s", describe_error(e), str(e)[:300])
            raise LLMError("Не удалось получить ответ от модели, попробуйте позже.", code=describe_error(e)) from e
        try:
            choice = r.choices[0]
            text = (choice.message.content or "").strip()
            finish = getattr(choice, "finish_reason", None)
        except (AttributeError, IndexError, TypeError) as e:
            log.error("Неожиданный формат ответа OpenAI: %s", type(e).__name__)
            raise LLMError("Не удалось получить ответ от модели, попробуйте позже.", code="bad_response") from e
        # №8: оборванный («Масса — 2,»), отфильтрованный или пустой ответ — это ошибка, а не ответ.
        # Он не показывается как ответ и не попадает в кеш.
        if finish == "length":
            limit = kwargs["max_completion_tokens"]
            if max_tokens is None:                     # один повтор с удвоенным лимитом
                gate = extra_call_gate.get()
                if gate is not None and not gate():
                    log.error("Ответ обрезан, повтор не сделан: исчерпан бюджет вызовов модели")
                    raise LLMError("Не удалось получить полный ответ, попробуйте задать вопрос короче.",
                                   code="finish_reason=length; daily_llm_limit")
                log.warning("Ответ обрезан на %s токенах — повторяю с лимитом %s", limit, limit * 2)
                return self.chat(messages, max_tokens=limit * 2)
            log.error("Ответ модели обрезан (finish_reason=length, лимит %s)", limit)
            raise LLMError("Не удалось получить полный ответ, попробуйте задать вопрос короче.",
                           code="finish_reason=length")
        if finish == "content_filter":
            log.error("Ответ модели отфильтрован (finish_reason=content_filter)")
            raise LLMError("Не удалось получить ответ на этот вопрос. Переформулируйте его, пожалуйста.",
                           code="finish_reason=content_filter")
        if not text:
            log.error("Пустой ответ модели (finish_reason=%s)", finish)
            raise LLMError("Не удалось получить ответ от модели, попробуйте позже.", code=f"empty finish_reason={finish}")
        return text
