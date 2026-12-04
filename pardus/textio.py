"""Вывод в консоль: всегда UTF-8, иначе в Windows (cp1251) скрипты падают на «✓»."""

import sys


def utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # не TextIOWrapper (например, перехвачен pytest)
            pass
