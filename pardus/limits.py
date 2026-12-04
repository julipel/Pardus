"""Ограничение частоты запросов: скользящее окно в памяти процесса (минута и сутки на ключ)."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict, deque
from typing import Callable, Deque, Optional, Tuple

MINUTE = 60.0
DAY = 86400.0


class RateLimiter:
    """
    allow(key) → (True, 0) или (False, через сколько секунд можно снова).
    Ключ — IP, «tg:<id>» или «sid:<session>». Не больше max_keys ключей: самые давние вытесняются,
    поэтому поток случайных session_id не съест память.
    """

    def __init__(self, per_minute: int, per_day: int, max_keys: int = 50_000,
                 clock: Callable[[], float] = time.monotonic):
        self.per_minute = per_minute
        self.per_day = per_day
        self.max_keys = max_keys
        self.clock = clock
        self._hits: "OrderedDict[str, Deque[float]]" = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str) -> Tuple[bool, int]:
        if self.per_minute <= 0 and self.per_day <= 0:
            return True, 0
        now = self.clock()
        with self._lock:
            q = self._hits.get(key)
            if q is None:
                q = self._hits[key] = deque()
                while len(self._hits) > self.max_keys:
                    self._hits.popitem(last=False)
            else:
                self._hits.move_to_end(key)
            while q and now - q[0] >= DAY:
                q.popleft()
            retry = self._retry_after(q, now)
            if retry:
                return False, retry
            q.append(now)
            return True, 0

    def _retry_after(self, q: Deque[float], now: float) -> Optional[int]:
        if self.per_day > 0 and len(q) >= self.per_day:
            return max(1, math.ceil(q[-self.per_day] + DAY - now))
        if self.per_minute > 0:
            recent = [t for t in q if now - t < MINUTE]
            if len(recent) >= self.per_minute:
                return max(1, math.ceil(recent[-self.per_minute] + MINUTE - now))
        return None
