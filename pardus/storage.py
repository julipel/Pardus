"""SQLite: кеш ответов и журнал запросов в одном файле (data/pardus.db)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import threading
import time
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
    user_id     TEXT,
    username    TEXT,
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
"""


def normalize_question(q: str) -> str:
    return " ".join(q.lower().replace("ё", "е").strip(" ?!.").split())


class Storage:
    def __init__(self, path: Path, cache_max: int = 2000):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.cache_max = cache_max
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(logs)")}
        if "warning" not in cols:
            self._conn.execute("ALTER TABLE logs ADD COLUMN warning TEXT")

    # ── кеш ──

    @staticmethod
    def cache_key(question: str, device: str, version: str) -> str:
        raw = f"{version}|{device}|{normalize_question(question)}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def cache_get(self, key: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT payload FROM cache WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def cache_set(self, key: str, payload: dict) -> None:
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

    # ── журнал ──

    def log(self, *, channel: str, question: str, user_id: str = "", username: str = "",
            device: Optional[str] = None, answer: str = "", sources: Optional[list] = None,
            from_cache: bool = False, response_ms: int = 0, error: Optional[str] = None,
            warning: Optional[str] = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO logs(channel,user_id,username,question,device,answer,sources,from_cache,response_ms,"
                "error,warning) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (channel, user_id, username, question, device, answer,
                 json.dumps(sources or [], ensure_ascii=False), int(from_cache), response_ms, error, warning),
            )
            self._conn.commit()

    def stats(self) -> dict:
        with self._lock:
            c = self._conn
            total = c.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
            cached = c.execute("SELECT COUNT(*) FROM logs WHERE from_cache=1").fetchone()[0]
            errors = c.execute("SELECT COUNT(*) FROM logs WHERE error IS NOT NULL").fetchone()[0]
            users = c.execute("SELECT COUNT(DISTINCT user_id) FROM logs").fetchone()[0]
            by_device = dict(c.execute("SELECT COALESCE(device,'—'), COUNT(*) FROM logs GROUP BY device").fetchall())
            by_channel = dict(c.execute("SELECT channel, COUNT(*) FROM logs GROUP BY channel").fetchall())
            avg_ms = c.execute("SELECT AVG(response_ms) FROM logs WHERE from_cache=0 AND error IS NULL").fetchone()[0]
            cache_size = c.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        return dict(total=total, from_cache=cached, errors=errors, users=users, by_device=by_device,
                    by_channel=by_channel, avg_ms=int(avg_ms or 0), cache_size=cache_size)

    def export_csv(self) -> bytes:
        with self._lock:
            cur = self._conn.execute("SELECT * FROM logs ORDER BY id")
            rows = cur.fetchall()
            headers = [d[0] for d in cur.description]
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(headers)
        w.writerows(rows)
        return buf.getvalue().encode("utf-8-sig")   # BOM — чтобы Excel открыл кириллицу
