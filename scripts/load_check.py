"""
Проверка защиты /chat от злоупотреблений на локальном API с моком OpenAI (настоящий ключ не нужен
и не используется, деньги не тратятся).

    python -m scripts.load_check

Поднимает мок OpenAI и настоящий сервер (python -m pardus.serve) на 127.0.0.1:8011 во временной папке
и показывает: срабатывают ли лимиты на IP и на сессию, обходится ли кеш пробелом/невидимым символом,
останавливается ли трата на суточном бюджете. Разные IP имитируются заголовком X-Forwarded-For
(сервер доверяет ему только от 127.0.0.1 — как за nginx).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from mock_openai import MockOpenAI  # noqa: E402
from pardus.textio import utf8_stdio  # noqa: E402

PORT = 8011
BASE = f"http://127.0.0.1:{PORT}"
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"


def post(message: str, ip: str, session: str | None = None) -> tuple[int, dict]:
    body = {"message": message}
    if session:
        body["session_id"] = session
    req = urllib.request.Request(f"{BASE}/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json", "X-Forwarded-For": ip})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def main() -> int:
    utf8_stdio()
    failures = []

    def check(name: str, ok: bool, detail: str) -> None:
        print(f"{'✓' if ok else '✗'} {name}: {detail}")
        if not ok:
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp, MockOpenAI(reply="Масса 2,5 кг [1].") as mock:
        env = dict(os.environ, OPENAI_API_KEY="sk-load-check", OPENAI_BASE_URL=mock.url,
                   LOG_SALT="load-check-salt-0123456789", DB_PATH=str(Path(tmp) / "t.db"),
                   INDEX_DIR=str(Path(tmp) / "index"), API_PORT=str(PORT),
                   RATE_PER_MINUTE="6", RATE_PER_DAY="120", SESSION_PER_MINUTE="4", SESSION_PER_DAY="60",
                   DAILY_LLM_LIMIT="12", PYTHONIOENCODING="utf-8",
                   # потолок в минуту для виджета (Н6) здесь мешал бы проверять остальное по отдельности;
                   # он проверяется в tests/test_final.py
                   WEB_LLM_PER_MINUTE="0")
        server = subprocess.Popen([sys.executable, "-m", "pardus.serve"], cwd=ROOT, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(60):
                try:
                    urllib.request.urlopen(f"{BASE}/health", timeout=2)
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.5)
            chat_calls = lambda: len(mock.chat_requests())  # noqa: E731

            # 1. Один IP шлёт 20 разных вопросов подряд
            codes = [post(f"Сколько весит Пардус-Р, вариант {i}?", "203.0.113.1")[0] for i in range(20)]
            check("лимит на IP", codes.count(200) == 6 and codes.count(429) == 14,
                  f"200×{codes.count(200)}, 429×{codes.count(429)}, вызовов модели {chat_calls()}")

            # 2. Одна сессия с разных IP
            sid = "6f1d2c3b-0000-4000-8000-00000000abcd"
            codes = [post(f"Габариты Пардус-У, {i}?", f"198.51.100.{i}", sid)[0] for i in range(8)]
            check("лимит на сессию", codes.count(200) == 4 and codes.count(429) == 4,
                  f"200×{codes.count(200)}, 429×{codes.count(429)}")

            # 3. Кеш: один вопрос в 8 написаниях с разных IP — модель вызывается один раз
            before = chat_calls()
            variants = ["Какой гарантийный срок у Пардус-Р?", "какой  гарантийный срок у пардус-р",
                        "Какой гарантийный срок у Пардус-Р?​", "Какой​ гарантийный срок у Пардус-Р?",
                        "Какой гарантийный срок, у Пардус-Р?", "﻿Какой гарантийный срок у Пардус-Р!!",
                        "Какой гарантийный срок у Пардус-Р?", "  КАКОЙ ГАРАНТИЙНЫЙ СРОК У ПАРДУС-Р  "]
            cached = [post(v, f"192.0.2.{i}")[1].get("from_cache") for i, v in enumerate(variants)]
            check("кеш не обходится", chat_calls() - before == 1 and all(cached[1:]),
                  f"вызовов модели {chat_calls() - before} на {len(variants)} написаний")

            # 4. Суточный бюджет: распределённая атака с 30 IP разными вопросами
            before = chat_calls()
            answers = [post(f"Вопрос номер {i} про Пардус-У", f"100.64.0.{i}")[1].get("answer", "") for i in range(30)]
            refused = sum("дневной лимит" in a and "rzvit.ru" in a for a in answers)
            total = chat_calls()
            check("суточный бюджет", total == 12 and refused == 30 - (12 - before),
                  f"всего вызовов модели {total} из лимита 12, вежливых отказов {refused}")
        finally:
            server.terminate()
            server.wait(timeout=20)

    print("\nИтог:", "все проверки пройдены" if not failures else f"не прошли: {', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
