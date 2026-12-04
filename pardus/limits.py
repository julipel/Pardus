"""Ограничение частоты запросов: скользящее окно в памяти процесса (минута и сутки на ключ)."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict, deque
from typing import TYPE_CHECKING, Callable, Deque, Dict, Optional, Tuple

if TYPE_CHECKING:
    from .storage import Storage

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


def client_key(ip: str) -> str:
    """Ключ лимита по адресу клиента. IPv6 — по сети /64: провайдер обычно выдаёт клиенту целый /64,
    и смена адреса внутри него не должна давать новый лимит (Н6). IPv4 и IPv4-mapped — по адресу."""
    import ipaddress
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return ip


class LLMBudget:
    """
    Можно ли сейчас вызвать модель для канала (Н6):
      - суточный лимит общий (деньги) и свой у канала: атака на виджет не отключает Telegram;
      - потолок вызовов в минуту на канал (в памяти процесса): атака растягивается, есть время заметить.
    consume(channel) → None, если можно (вызов уже засчитан), иначе код причины.
    """
    DAILY, PER_MINUTE = "daily_llm_limit", "llm_per_minute"

    def __init__(self, storage: Optional["Storage"], total: int = 0,
                 per_channel: Optional[Dict[str, int]] = None, per_minute: Optional[Dict[str, int]] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.storage, self.total = storage, total
        self.per_channel = dict(per_channel or {})
        self._minute = {ch: RateLimiter(n, 0, clock=clock) for ch, n in (per_minute or {}).items() if n > 0}

    def consume(self, channel: str) -> Optional[str]:
        rl = self._minute.get(channel)
        if rl and not rl.allow(channel)[0]:
            return self.PER_MINUTE
        if self.storage and not self.storage.try_consume_llm(self.total, channel, self.per_channel.get(channel, 0)):
            return self.DAILY
        return None
