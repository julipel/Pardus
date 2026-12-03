"""
Пересчитать эмбеддинги для knowledge/chunks.jsonl (нужен OPENAI_API_KEY).

    python -m scripts.build_index

Бот и API делают это сами при старте, если индекс устарел; скрипт нужен,
чтобы сделать это заранее, не перезапуская сервисы. Кеш ответов сбрасывается.
"""

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pardus.config import get_settings  # noqa: E402
from pardus.factory import build_index  # noqa: E402
from pardus.llm import OpenAIClient  # noqa: E402
from pardus.storage import Storage  # noqa: E402

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    s = get_settings()
    idx = build_index(s, OpenAIClient(s))
    Storage(s.db_path).cache_clear()
    print(f"✓ Индекс {idx.version}: {len(idx.chunks)} фрагментов → {s.index_dir}")
