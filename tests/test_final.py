"""
Финал ревью: новые находки перепроверки (review/RECHECK.md) Н1–Н4.
Каждый тест воспроизводит находку и без исправления падал бы.
"""

import asyncio
import time
from pathlib import Path

import pytest

from pardus import bot
from pardus.assistant import Assistant, _cited
from pardus.devices import PARDUS_R, PARDUS_U, detect_device
from pardus.search import SearchIndex, load_chunks
from test_stage_b import FakeChat, _bot_app, _ctx, _update

ROOT = Path(__file__).resolve().parent.parent
R, U = PARDUS_R, PARDUS_U


@pytest.fixture(scope="module")
def chunks():
    return load_chunks(ROOT / "knowledge" / "chunks.jsonl")


# ── Н1: обход №3 — скобки, двоеточие, подчёркивание, опечатки ──

@pytest.mark.parametrize("q", ["Пардус (У) масса", "Пардус(У) масса", "Пардус:У масса", "Пардус_У масса",
                               "Пордус-У масса", "Пардусс-У масса", "Pardus [U] масса", "«Пардус» (У) масса"])
def test_bypass_spellings_name_the_device(q):
    for session in (None, R, U):
        r = detect_device(q, session)
        assert r.device == U and r.named, (q, session, r)
    assert detect_device(q.replace("У", "Р").replace("[U]", "[R]"), U).device == R


@pytest.mark.parametrize("q", ["Падрус-У масса", "Парндус У масса", "Пврдус-У масса"])
def test_strong_typo_with_other_session_asks(q):
    """Опечатка сильнее одной буквы уверенно не распознаётся, но и не уходит молча в аппарат сессии."""
    assert detect_device(q, R).needs_choice
    assert detect_device(q, None).needs_choice


@pytest.mark.parametrize("q", ["Пардус: у меня вопрос про массу", "Пардус (у детей можно?)"])
def test_preposition_after_punctuation_is_not_a_name(q):
    assert detect_device(q, U).device == U                 # тот же аппарат в сессии — отвечаем
    assert detect_device(q, R).needs_choice                # другой — переспрос, а не «Пардус-У»


def test_bypass_spelling_answer_uses_named_device(tmp_path, chunks):
    application, app = _bot_app(tmp_path, chunks, FakeChat())
    sink = []
    user_data = {"device": R}
    asyncio.run(bot._answer(_update(9, sink), _ctx(application, user_data), "Пардус (У) какая масса?"))
    assert "Пардус-У" in sink[-1] and user_data["device"] == U


# ── Н3: «[1-2-3]» в ответе модели ронял answer() ──

def test_malformed_range_is_ignored():
    assert _cited("[1-2-3]", 6) == []
    assert _cited("[1-2-3, 4]", 6) == [4]
    assert _cited("[2, 4-5]", 6) == [2, 4, 5]


def test_answer_with_malformed_range_does_not_crash(chunks):
    a = Assistant(SearchIndex(chunks), FakeChat("Масса 2,5 кг [1-2-3]."))
    ans = a.answer("Сколько весит Пардус-Р?")
    assert "2,5 кг" in ans.text and not ans.error


# ── Н2: пачка сообщений одного пользователя не занимает все слоты бота ──

def test_flood_from_one_user_does_not_block_others(tmp_path, chunks):
    chat = FakeChat(delay=0.5)
    application, _ = _bot_app(tmp_path, chunks, chat)
    flood, other = [], []

    async def run():
        flooder = [bot._answer(_update(1, flood), _ctx(application, {}), f"Масса Пардус-Р {i}") for i in range(12)]
        tasks = [asyncio.ensure_future(c) for c in flooder]
        await asyncio.sleep(0)                              # флудер успел занять блокировку
        t0 = time.time()
        await bot._answer(_update(2, other), _ctx(application, {}), "Габариты Пардус-Р")
        waited = time.time() - t0
        await asyncio.gather(*tasks)
        return waited

    assert asyncio.run(run()) < 1.0
    assert flood.count(bot.BUSY) == 11                       # лишние вопросы флудера отклонены сразу
    assert len(chat.calls) == 2                              # модель вызвана один раз на каждого


def test_busy_reply_does_not_spend_rate_limit(tmp_path, chunks):
    chat = FakeChat(delay=0.3)
    application, _ = _bot_app(tmp_path, chunks, chat, rate_per_minute=2)
    sink = []

    async def run():
        await asyncio.gather(*[bot._answer(_update(5, sink), _ctx(application, {}), f"Масса Пардус-Р {i}")
                               for i in range(4)])
        await bot._answer(_update(5, sink), _ctx(application, {}), "Гарантия Пардус-Р")

    asyncio.run(run())
    assert sink.count(bot.BUSY) == 3 and bot.RATE_LIMITED not in sink and len(chat.calls) == 2


# ── Н4: конфиг nginx проходит nginx -t на 1.24 (Ubuntu 24.04) ──

def test_nginx_config_has_no_http2_directive():
    conf = (ROOT / "deploy" / "nginx-pardus.conf").read_text(encoding="utf-8")
    code = "\n".join(line.split("#", 1)[0] for line in conf.splitlines())
    assert "http2 on" not in code
    assert "listen 443 ssl http2;" in code and "listen [::]:443 ssl http2;" in code


# ── Н5: читатель индекса на Windows получал PermissionError, пока писатель делал os.replace ──

def _flaky_np_load(monkeypatch, fails):
    from pardus import search
    real, calls = search.np.load, {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] <= fails:
            raise PermissionError(13, "Отказано в доступе")
        return real(*a, **kw)
    monkeypatch.setattr(search.np, "load", flaky)
    monkeypatch.setattr(search.time, "sleep", lambda s: None)
    return search, calls


def test_index_read_retries_permission_error_on_windows(tmp_path, monkeypatch):
    import numpy as np
    from types import SimpleNamespace
    np.savez(tmp_path / "index.npz", meta=np.array('{"v": 1}'), emb=np.zeros((2, 3)))
    search, calls = _flaky_np_load(monkeypatch, fails=3)
    monkeypatch.setattr(search, "os", SimpleNamespace(name="nt"))
    meta, emb = search._read_index(tmp_path / "index.npz")
    assert meta == {"v": 1} and emb.shape == (2, 3) and calls["n"] == 4


def test_index_read_does_not_retry_on_linux(tmp_path, monkeypatch):
    import numpy as np
    from types import SimpleNamespace
    np.savez(tmp_path / "index.npz", meta=np.array("{}"), emb=np.zeros((1, 1)))
    search, calls = _flaky_np_load(monkeypatch, fails=1)
    monkeypatch.setattr(search, "os", SimpleNamespace(name="posix"))
    with pytest.raises(PermissionError):
        search._read_index(tmp_path / "index.npz")
    assert calls["n"] == 1


# ── Н6: бюджет по каналам, потолок в минуту для виджета, IPv6 по /64, повтор после обрезки списывается ──

import re as _re  # noqa: E402

from pardus.assistant import BUDGET_EXCEEDED, BUSY_NOW  # noqa: E402
from pardus.limits import LLMBudget, client_key  # noqa: E402
from pardus.storage import Storage  # noqa: E402


def test_channel_budgets_shared_across_processes(tmp_path):
    a, b = Storage(tmp_path / "u.db"), Storage(tmp_path / "u.db")          # бот и API — разные процессы
    web = [(a if i % 2 else b).try_consume_llm(10, "web", 3) for i in range(6)]
    assert web.count(True) == 3                                           # виджет упёрся в свой лимит
    tg = [a.try_consume_llm(10, "telegram", 0) for _ in range(10)]
    assert tg.count(True) == 7                                            # бот работает до общего лимита
    assert a.llm_calls_today() == 10 and b.llm_calls_by_channel() == {"telegram": 7, "web": 3}


def test_web_attack_does_not_disable_telegram(tmp_path, chunks):
    storage = Storage(tmp_path / "t.db")
    budget = LLMBudget(storage, total=6, per_channel={"web": 4})
    chat = FakeChat()
    a = Assistant(SearchIndex(chunks), chat, storage, budget=budget)
    web = [a.answer(f"Сколько весит Пардус-Р? {i}", channel="web") for i in range(8)]
    assert sum(x.text == BUDGET_EXCEEDED for x in web) == 4
    tg = [a.answer(f"Габариты Пардус-Р {i}", channel="telegram") for i in range(3)]
    assert [x.text == BUDGET_EXCEEDED for x in tg] == [False, False, True]   # общий лимит 6 = 4 + 2
    assert len(chat.calls) == 6


def test_web_per_minute_ceiling_counts_only_model_calls(tmp_path, chunks):
    now = [0.0]
    storage = Storage(tmp_path / "t.db")
    budget = LLMBudget(storage, per_minute={"web": 2}, clock=lambda: now[0])
    a = Assistant(SearchIndex(chunks), FakeChat(), storage, budget=budget)
    assert not a.answer("Сколько весит Пардус-Р?", channel="web").error
    for _ in range(5):                                                    # из кеша — потолок не тратится
        assert a.answer("Сколько весит Пардус-Р?", channel="web").from_cache
    assert not a.answer("Габариты Пардус-Р", channel="web").error
    third = a.answer("Гарантия Пардус-Р", channel="web")
    assert third.text == BUSY_NOW and third.error == LLMBudget.PER_MINUTE
    assert not a.answer("Гарантия Пардус-У", channel="telegram").error    # у бота потолка нет
    now[0] += 61
    assert not a.answer("Гарантия Пардус-Р", channel="web").error


def test_factory_budget_from_settings(tmp_path):
    from dataclasses import replace
    from pardus.config import Settings
    from pardus.factory import make_budget
    s = replace(Settings(), daily_llm_limit=50, daily_llm_limit_web=30, daily_llm_limit_telegram=0,
                web_llm_per_minute=5)
    b = make_budget(s, Storage(tmp_path / "t.db"))
    assert b.total == 50 and b.per_channel == {"web": 30, "telegram": 0}
    assert set(b._minute) == {"web"} and b._minute["web"].per_minute == 5


def test_env_defaults_keep_telegram_share():
    from pardus.config import Settings
    s = Settings()
    assert 0 < s.daily_llm_limit_web < s.daily_llm_limit and s.web_llm_per_minute > 0


@pytest.mark.parametrize("a,b,same", [
    ("2001:db8:1:2::1", "2001:db8:1:2:ffff:ffff:ffff:fffe", True),
    ("2001:db8:1:2::1", "2001:db8:1:3::1", False),
    ("203.0.113.5", "203.0.113.6", False),
    ("::ffff:203.0.113.5", "203.0.113.5", True),
])
def test_client_key_groups_ipv6_by_64(a, b, same):
    assert (client_key(a) == client_key(b)) is same
    assert client_key("unknown") == "unknown"


def test_api_rate_limit_shared_within_ipv6_64(tmp_path, chunks):
    from starlette.testclient import TestClient
    from test_stage_b import client_for
    c, _ = client_for(tmp_path, chunks, ip="2001:db8:5:6::1", rate_per_minute=2)
    with c:
        assert c.post("/chat", json={"message": "Масса Пардус-Р"}).status_code == 200
        assert c.post("/chat", json={"message": "Габариты Пардус-Р"}).status_code == 200
        same64 = TestClient(c.app, client=("2001:db8:5:6:dead:beef:0:1", 5000))   # другой адрес той же /64
        assert same64.post("/chat", json={"message": "Гарантия Пардус-Р"}).status_code == 429
        other64 = TestClient(c.app, client=("2001:db8:5:7::1", 5000))
        assert other64.post("/chat", json={"message": "Гарантия Пардус-Р"}).status_code == 200


def test_nginx_limits_key_ipv6_by_64():
    conf = (ROOT / "deploy" / "nginx-pardus.conf").read_text(encoding="utf-8")
    code = "\n".join(line.split("#", 1)[0] for line in conf.splitlines())
    for zone in ("pardus_chat", "pardus_misc", "pardus_conn"):
        assert _re.search(rf"limit_(req|conn)_zone\s+\$pardus_client\s+zone={zone}:", code), zone
    rules = _re.findall(r'"~\*(.+?)"\s+\$1;', code)
    assert len(rules) == 2

    def key(addr):
        for r in rules:
            m = _re.match(r, addr, _re.I)
            if m:
                return m.group(1)
        return "v4:" + addr

    assert key("2001:db8:1:2:aaaa::1") == key("2001:db8:1:2:bbbb:cccc:dddd:eeee") == "2001:db8:1:2"
    assert key("2001:db8::1") == key("2001:db8::5:6:7:8") == "2001:db8"
    assert key("2001:db8:1:2::1") != key("2001:db8:1:3::1")
    assert key("203.0.113.5") == "v4:203.0.113.5" and key("::1") == "v4:::1"


def test_truncation_retry_spends_budget(tmp_path):
    from mock_openai import MockOpenAI
    from test_stage_d import _llm
    storage = Storage(tmp_path / "b.db")

    def run(total):
        budget = LLMBudget(storage, total=total)
        with MockOpenAI(reply="Масса аппарата — 2,", finish_reason="length") as m:
            a = Assistant(SearchIndex(load_chunks(ROOT / "knowledge" / "chunks.jsonl")),
                          _llm(m.url, tmp_path).chat, storage, budget=budget)
            ans = a.answer(f"Сколько весит Пардус-Р? {total}")
            return ans, len(m.chat_requests())

    ans, calls = run(total=1)                     # на повтор бюджета нет — второго вызова модели нет
    assert calls == 1 and "daily_llm_limit" in ans.error and storage.llm_calls_today() == 1
    ans, calls = run(total=3)                     # есть — повтор делается и списывается
    assert calls == 2 and storage.llm_calls_today() == 3


def test_bot_stats_show_calls_by_channel(tmp_path, chunks):
    application, app = _bot_app(tmp_path, chunks, FakeChat(), telegram_admin_ids=("9",))
    app.storage.try_consume_llm(0, "web")
    app.storage.try_consume_llm(0, "telegram")
    app.storage.try_consume_llm(0, "telegram")
    sink = []
    asyncio.run(bot.stats_cmd(_update(9, sink), _ctx(application, {})))
    assert "Вызовов модели сегодня: 3" in sink[0] and "telegram: 2" in sink[0] and "web: 1 из 200" in sink[0]
