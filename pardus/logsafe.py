"""Логирование без секретов: токен Telegram и ключ OpenAI вырезаются из любых сообщений и трейсбеков."""

from __future__ import annotations

import logging
import re

_SECRET_RE = re.compile(r"(?<!\d)\d{5,}:[A-Za-z0-9_-]{30,}|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{10,}")


def redact(text: str) -> str:
    return _SECRET_RE.sub("***", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(level: int = logging.INFO) -> None:
    """Единая настройка для бота, API и скриптов. httpx на INFO пишет URL с токеном бота — глушим."""
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(handler)
    root.setLevel(level)
    for noisy in ("httpx", "httpx2", "httpcore", "httpcore2", "telegram.ext.Updater"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
