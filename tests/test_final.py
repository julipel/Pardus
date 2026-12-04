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
