"""
SQLite: кеш ответов, журнал запросов и суточный счётчик вызовов модели в одном файле (data/pardus.db).

Журнал: вопрос, ответ, аппарат, источники, время, канал. Имя пользователя не хранится;
Telegram ID и session_id виджета — только как HMAC-SHA256 с секретом LOG_SALT.
Записи старше LOG_RETENTION_DAYS удаляются при старте и не реже раза в сутки.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import re
import sqlite3
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (
    key        TEXT PRIMARY KEY,
    payload    TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL DEFAULT (datetime('now')),
    channel     TEXT NOT NULL,
    user_hash   TEXT,
    question    TEXT NOT NULL,
    device      TEXT,
    answer      TEXT,
    sources     TEXT,
    from_cache  INTEGER NOT NULL DEFAULT 0,
    response_ms INTEGER,
    error       TEXT,
    warning     TEXT
);
CREATE INDEX IF NOT EXISTS logs_ts ON logs(ts);
CREATE TABLE IF NOT EXISTS usage (
    day       TEXT PRIMARY KEY,
    llm_calls INTEGER NOT NULL DEFAULT 0
);
-- Н6: счётчик вызовов модели по каналам (telegram / web); usage выше — старый общий, не используется
CREATE TABLE IF NOT EXISTS llm_usage (
    day     TEXT NOT NULL,
    channel TEXT NOT NULL,
    calls   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, channel)
);
"""

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−﹘﹣－"), "-")


def normalize_question(q: str) -> str:
    """
    Ключ кеша: вопросы, отличающиеся только регистром, пробелами, невидимыми символами,
    пунктуацией и формой записи (NFKC, ё/е, виды дефисов), дают один ключ.
    Числа не склеиваются: «2,5» → «2.5», а «25» остаётся «25».
    """
    q = unicodedata.normalize("NFKC", q)
    q = "".join(ch for ch in q if unicodedata.category(ch) not in ("Cf", "Cc", "Cs") or ch in "\n\t ")
    q = q.lower().replace("ё", "е").translate(_DASHES)
    q = re.sub(r"(?<=\d)\s*[.,]\s*(?=\d)", ".", q)          # десятичный разделитель
    q = re.sub(r"(?<=\d)\s*-\s*(?=\d)", "-", q)              # диапазон 55-65
    q = re.sub(r"(?<![\d])[.\-]|[.\-](?![\d])", " ", q)       # точки/дефисы вне чисел — как пробел
    q = re.sub(r"[^\w.\-]+", " ", q)
    return " ".join(q.split())


def csv_safe(value):
    """Ячейка CSV не должна начинаться с символа, который Excel/LibreOffice примет за формулу."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r", "\n", "|"):
        return "'" + value
    return value


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class Storage:
    def __init__(self, path: Path, cache_max: int = 2000, salt: str = "", retention_days: int = 90,
                 cache_ttl_days: float = 7):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.cache_max = cache_max
        self.salt = salt
        self.retention_days = retention_days
        self.cache_ttl = cache_ttl_days * 86400
        self._lock = threading.Lock()
        self._last_purge = 0.0
        # Файл общий для бота и API (два процесса): WAL + ожидание блокировки вместо «database is locked».
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=15)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.executescript(_SCHEMA)
        self._migrate()
        self._conn.commit()
        self.purge_old()

    def _migrate(self) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(logs)")}
        if "user_id" in cols and "user_hash" not in cols:
            # Старые записи хранили ID в открытом виде — их нельзя восстановить в HMAC, удаляем идентификатор.
            self._conn.execute("ALTER TABLE logs RENAME COLUMN user_id TO user_hash")
            self._conn.execute("UPDATE logs SET user_hash = NULL")
        if "username" in cols:
            self._conn.execute("ALTER TABLE logs DROP COLUMN username")
        if "warning" not in cols:
            self._conn.execute("ALTER TABLE logs ADD COLUMN warning TEXT")

    # ── идентификаторы ──

    def user_hash(self, channel: str, raw_id: Optional[str]) -> Optional[str]:
        """HMAC-SHA256(LOG_SALT, канал:ID). Без соли идентификатор не сохраняется вовсе."""
        if not raw_id or not self.salt:
            return None
        return hmac.new(self.salt.encode(), f"{channel}:{raw_id}".encode(), hashlib.sha256).hexdigest()[:32]

    # ── кеш ──

    @staticmethod
    def cache_key(question: str, device: str, version: str) -> str:
        raw = f"{version}|{device}|{normalize_question(question)}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def cache_get(self, key: str) -> Optional[dict]:
        """Запись старше CACHE_TTL_DAYS не отдаётся и удаляется (№8: ошибочный ответ не живёт вечно)."""
        if self.cache_ttl <= 0:
            return None
        with self._lock:
            row = self._conn.execute("SELECT payload, created_at FROM cache WHERE key=?", (key,)).fetchone()
            if row and time.time() - row[1] > self.cache_ttl:
                self._conn.execute("DELETE FROM cache WHERE key=?", (key,))
                self._conn.commit()
                row = None
        return json.loads(row[0]) if row else None

    def cache_set(self, key: str, payload: dict) -> None:
        if self.cache_ttl <= 0:
            return
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO cache(key, payload, created_at) VALUES (?,?,?)",
                (key, json.dumps(payload, ensure_ascii=False), time.time()),
            )
            self._conn.execute(
                "DELETE FROM cache WHERE key NOT IN (SELECT key FROM cache ORDER BY created_at DESC LIMIT ?)",
                (self.cache_max,),
            )
            self._conn.commit()

    def cache_clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM cache")
            self._conn.commit()

    # ── суточный бюджет вызовов модели (общий для всех процессов) ──

    def try_consume_llm(self, limit: int, channel: str = "all", channel_limit: int = 0) -> bool:
        """Атомарно засчитать вызов модели, если сегодня не превышен ни общий limit (все каналы вместе),
        ни channel_limit этого канала. 0 — без ограничения. Общий счётчик в SQLite: бот и API — разные процессы."""
        day = _utc_day()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                total = self._conn.execute(
                    "SELECT COALESCE(SUM(calls), 0) FROM llm_usage WHERE day=?", (day,)).fetchone()[0]
                own = self._conn.execute(
                    "SELECT COALESCE(SUM(calls), 0) FROM llm_usage WHERE day=? AND channel=?",
                    (day, channel)).fetchone()[0]
                ok = not (limit > 0 and total >= limit) and not (channel_limit > 0 and own >= channel_limit)
                if ok:
                    self._conn.execute(
                        "INSERT INTO llm_usage(day, channel, calls) VALUES (?, ?, 1) "
                        "ON CONFLICT(day, channel) DO UPDATE SET calls = calls + 1", (day, channel))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return ok

    def llm_calls_today(self, channel: Optional[str] = None) -> int:
        sql, args = "SELECT COALESCE(SUM(calls), 0) FROM llm_usage WHERE day=?", [_utc_day()]
        if channel:
            sql, args = sql + " AND channel=?", args + [channel]
        with self._lock:
            return self._conn.execute(sql, args).fetchone()[0]

    def llm_calls_by_channel(self) -> dict:
        with self._lock:
            return dict(self._conn.execute(
                "SELECT channel, calls FROM llm_usage WHERE day=? ORDER BY channel", (_utc_day(),)).fetchall())

    # ── журнал ──

    def log(self, *, channel: str, question: str, user_id: str = "",
            device: Optional[str] = None, answer: str = "", sources: Optional[list] = None,
            from_cache: bool = False, response_ms: int = 0, error: Optional[str] = None,
            warning: Optional[str] = None) -> None:
        """user_id — исходный Telegram ID или session_id: в базу попадает только его HMAC."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO logs(channel,user_hash,question,device,answer,sources,from_cache,response_ms,"
                "error,warning) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (channel, self.user_hash(channel, user_id), question, device, answer,
                 json.dumps(sources or [], ensure_ascii=False), int(from_cache), response_ms, error, warning),
            )
            self._conn.commit()
        if time.time() - self._last_purge > 86400:
            self.purge_old()

    def purge_old(self) -> int:
        """Удалить записи журнала старше срока хранения. Вызывается при старте и раз в сутки из log()."""
        with self._lock:
            cur = self._conn.execute("DELETE FROM logs WHERE ts < datetime('now', ?)",
                                     (f"-{int(self.retention_days)} days",))
            self._conn.execute("DELETE FROM usage WHERE day < date('now', '-400 days')")
            self._conn.execute("DELETE FROM llm_usage WHERE day < date('now', '-400 days')")
            self._conn.commit()
            self._last_purge = time.time()
        return cur.rowcount

    def stats(self) -> dict:
        with self._lock:
            c = self._conn
            total = c.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
            cached = c.execute("SELECT COUNT(*) FROM logs WHERE from_cache=1").fetchone()[0]
            errors = c.execute("SELECT COUNT(*) FROM logs WHERE error IS NOT NULL").fetchone()[0]
            users = c.execute("SELECT COUNT(DISTINCT user_hash) FROM logs").fetchone()[0]
            by_device = dict(c.execute("SELECT COALESCE(device,'—'), COUNT(*) FROM logs GROUP BY device").fetchall())
            by_channel = dict(c.execute("SELECT channel, COUNT(*) FROM logs GROUP BY channel").fetchall())
            avg_ms = c.execute("SELECT AVG(response_ms) FROM logs WHERE from_cache=0 AND error IS NULL").fetchone()[0]
            cache_size = c.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        return dict(total=total, from_cache=cached, errors=errors, users=users, by_device=by_device,
                    by_channel=by_channel, avg_ms=int(avg_ms or 0), cache_size=cache_size,
                    llm_calls_today=self.llm_calls_today(),
                    llm_calls_by_channel=self.llm_calls_by_channel())

    def export_csv(self) -> bytes:
        with self._lock:
            cur = self._conn.execute("SELECT * FROM logs ORDER BY id")
            rows = cur.fetchall()
            headers = [d[0] for d in cur.description]
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(headers)
        w.writerows([csv_safe(v) for v in row] for row in rows)
        return buf.getvalue().encode("utf-8-sig")   # BOM — чтобы Excel открыл кириллицу
