"""
Пересчитать эмбеддинги для knowledge/chunks.jsonl (нужен OPENAI_API_KEY).

    python -m scripts.build_index

Единственный способ собрать индекс: сервисы его только загружают, а без него
работают на BM25. Запись атомарная, два одновременных запуска не испортят файл
(второй завершится с кодом 2). Кеш ответов сбрасывается.
После сборки перезапустите сервисы или выполните /reindex в боте.
"""

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pardus.config import get_settings  # noqa: E402
from pardus.factory import build_index  # noqa: E402
from pardus.filelock import LockBusy  # noqa: E402
from pardus.llm import OpenAIClient  # noqa: E402
from pardus.storage import Storage  # noqa: E402
from pardus.textio import utf8_stdio  # noqa: E402


def main() -> int:
    utf8_stdio()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    s = get_settings()
    try:
        idx = build_index(s, OpenAIClient(s))
    except LockBusy:
        print("Индекс уже собирается другим процессом — дождитесь его завершения.", file=sys.stderr)
        return 2
    Storage(s.db_path).cache_clear()
    print(f"✓ Индекс {idx.version}: {len(idx.chunks)} фрагментов → {s.index_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
