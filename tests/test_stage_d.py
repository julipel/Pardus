"""
Этап D ревью: маршрутизация и ответ (№3, №6, №7, №8, №12, №24, №32, №33, №46, №47; попутно №10, №44, №45).
Каждый тест воспроизводит находку из review/*.md и без исправления падал бы.
"""

import asyncio
import re
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from mock_openai import MockOpenAI
from pardus import bot
from pardus.assistant import Assistant, _cited, _context_block
from pardus.config import Settings
from pardus.devices import BOTH, COMMON, PARDUS_R, PARDUS_U, allowed_devices, detect_device
from pardus.llm import LLMError, OpenAIClient
from pardus.search import SearchIndex, load_chunks, prepare_query
from pardus.storage import Storage
from test_stage_b import FakeChat, SALT, _bot_app, _ctx, _update, client_for

ROOT = Path(__file__).resolve().parent.parent
CHUNKS = ROOT / "knowledge" / "chunks.jsonl"
R, U = PARDUS_R, PARDUS_U


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


@pytest.fixture(scope="module")
def chunks():
    return load_chunks(CHUNKS)


@pytest.fixture(scope="module")
def index(chunks):
    return SearchIndex(chunks)


# ── №3: названный аппарат распознаётся при любом написании и важнее сессии ──

@pytest.mark.parametrize("q,expected", [
    ("Пардус‑Р сколько весит", R),         # неразрывный дефис
    ("Пардус−У сколько весит", U),         # знак минус
    ("Пардус­Р масса", R),                 # мягкий перенос
    ("Пардус/Р масса", R),
    ("Пардус.Р масса", R),
    ("Пардус 'Р' масса", R),
    ("Пaрдус-У: кожно-фокусное расстояние", U),  # латинская «a»
    ("Пардс-Р масса", R),                        # опечатка
    ("Сколько снимков на одном заряде у Pardus-Y?", U),
    ("PardusR масса", R),
    ("Вопрос по Пардусу-Р: размер фокусного пятна?", R),   # было «оба»
    ("Сколько весит Пардусе-У?", U),
])
def test_named_device_beats_session(q, expected):
    other = U if expected == R else R
    for session in (None, other, BOTH):
        route = detect_device(q, session_device=session)
        assert route.device == expected and route.named and route.remember, (q, session)


# ── №7: «у» как предлог и падежное окончание — не название; сомнение при другой сессии — переспрос ──

@pytest.mark.parametrize("q", ["Можно ли пардус у детей использовать?", "Пардус у вас в наличии?",
                               "Расскажите про Пардус. У меня вопрос про массу", "Пардус-Т масса"])
def test_doubtful_name_is_asked_not_guessed(q):
    assert detect_device(q).device is None
    assert detect_device(q, session_device=R).device is None      # было pardus-u (сессия переключалась)


def test_dative_case_is_not_a_device():
    assert detect_device("Вопрос по Пардусу: сколько весит?", session_device=R).device == R   # было pardus-u
    assert detect_device("Вопрос по Пардусу: сколько весит?").device is None
    assert detect_device("Пардус у вас в наличии?", session_device=U).device == U             # согласуется с сессией


# ── №32: пары «Р/У», сравнение без слова «аппарат», «а у второго» ──

@pytest.mark.parametrize("q", ["Пардус-Р/У: какая масса?", "Пардус Р и У — масса", "Пардусы Р и У отличаются по массе?",
                               "Какой вес у обоих?", "Чем они отличаются?", "Разница в кВ между Р и У", "Сравни массу",
                               "В каком из аппаратов трубка 0,39БДМ17-70?"])
def test_comparisons_recognized(q):
    assert detect_device(q).device == BOTH
    assert detect_device(q, session_device=R).device == BOTH


def test_second_device_switches():
    assert detect_device("А у второго?", session_device=R).device == U
    assert detect_device("а у второго аппарата какой вес?", session_device=U).device == R
    assert detect_device("А у второго?").device is None
    assert detect_device("Есть ли другой режим съемки?", session_device=R).device == R


# ── №33: ложное «оба» и BOTH в сессии ──

@pytest.mark.parametrize("q", ["Какие различные режимы экспозиции есть у аппарата?",
                               "Проба аппарата после длительного хранения — что делать?",
                               "Какой из режимов выбрать на аппарате для снимка кисти?"])
def test_no_false_comparison(q):
    assert detect_device(q).device is None
    assert detect_device(q, session_device=R).device == R


def test_comparison_without_names_is_not_remembered(index):
    a = Assistant(index, FakeChat())
    assert a.answer("Сравните оба аппарата по массе", session_device=R).remember_device is None
    assert a.answer("Пардус-Р и Пардус-У: масса").remember_device == BOTH
    assert a.answer("Какое разрешение у детектора?", session_device=U).remember_device is None
    assert a.answer("Сколько весит Пардус-У?", session_device=R).remember_device == U


def test_bot_session_follows_remember_device(tmp_path, chunks):
    application, _ = _bot_app(tmp_path, chunks, FakeChat())
    ud = {}

    async def ask(q):
        await bot._answer(_update(1, []), _ctx(application, ud), q)
        return ud.get("device")

    assert asyncio.run(ask("Сколько весит Пардус-Р?")) == R
    assert asyncio.run(ask("Сравните оба аппарата по массе")) == R          # было both
    assert asyncio.run(ask("Какое разрешение у детектора?")) == R
    assert asyncio.run(ask("Можно ли пардус у детей использовать?")) == R  # было pardus-u
    assert ud.get("pending") == "Можно ли пардус у детей использовать?"     # переспрос с кнопками
    assert asyncio.run(ask("Сколько весит Пардус‑У?")) == U


def test_widget_remembers_only_what_server_says(tmp_path, chunks):
    js = (ROOT / "static" / "widget.js").read_text(encoding="utf-8")
    assert "setDevice(data.remember_device)" in js and "data.device !== 'common'" not in js
    c, _ = client_for(tmp_path, chunks)
    with c:
        cmp_ = c.post("/chat", json={"message": "Сравните оба аппарата по массе", "device": R}).json()
        named = c.post("/chat", json={"message": "Масса Пардус-У?", "device": R}).json()
    assert cmp_["device"] == BOTH and cmp_["remember_device"] is None
    assert named["remember_device"] == U


# ── №46: детектор со «словами излучателя» ──

@pytest.mark.parametrize("q", ["Сколько весит детектор?", "Какой гарантийный срок на детектор?", "Гарантия на детектор",
                               "Какой номер РУ у детектора FRV1417W?", "Комплект поставки детектора FRV1417W"])
def test_detector_questions_go_common(q):
    assert detect_device(q).device == COMMON
    assert detect_device(q, session_device=R).device == COMMON       # было pardus-r


def test_detector_plus_device_words_still_ask():
    assert detect_device("Сколько весит аппарат с детектором?").device is None
    assert detect_device("Какая масса детектора и аппарата?").device is None
    assert detect_device("Какой Wi-Fi у детектора и сколько кВ у излучателя?").device is None


def test_allowed_devices_rejects_unknown():
    with pytest.raises(ValueError):
        allowed_devices(None)


# ── №47: force_device не перекрывает аппарат из текста ──

def test_forced_device_does_not_override_named(index, tmp_path, chunks):
    a = Assistant(index, FakeChat())
    assert a.answer("Сколько весит Пардус-У?", session_device=R, forced_device=R).device == U
    assert a.answer("Сколько весит?", forced_device=U).device == U                       # кнопка работает
    c, _ = client_for(tmp_path, chunks)
    with c:
        r = c.post("/chat", json={"message": "Сколько весит Пардус-У?", "device": R, "force_device": True}).json()
    assert r["device"] == U


# ── №6: маршрут детектора видит текстовые разделы РЭ, и они выше OCR ──

@pytest.mark.parametrize("q", ["Какой размер пикселя у детектора FRV1417W?", "Время работы детектора от аккумулятора",
                               "Сколько весит детектор?", "Какой ток потребления детектора?"])
def test_common_route_gets_text_manual_first(index, q):
    hits = Assistant(index, FakeChat()).retrieve(q, COMMON)
    assert not hits[0].chunk.ocr and hits[0].chunk.doc_type == "manual", [h.chunk.id for h in hits]
    assert "детектор" in hits[0].chunk.section.lower()


def test_detector_section_labelled_common_in_context(index):
    a = Assistant(index, FakeChat())
    hit = a.retrieve("Какой размер пикселя у детектора FRV1417W?", COMMON)[0]
    block = _context_block(1, hit.chunk, COMMON)
    assert block.startswith("[1] общее: детектор (из РЭ «Пардус-")
    assert _context_block(1, hit.chunk, hit.chunk.device).startswith("[1] Пардус-")


def test_device_route_still_has_no_foreign_chunks(index):
    for q in ["масса", "детектор масса", "разрешение детектора"]:
        for dev, other in ((R, U), (U, R)):
            assert all(h.chunk.device != other for h in index.search(q, dev, top_k=20))


def test_consumption_current_finds_electrical_table(index):
    hits = Assistant(index, FakeChat()).retrieve("Какой ток потребления детектора?", COMMON)
    assert any("1,4" in h.chunk.text and "2,5" in h.chunk.text and not h.chunk.ocr for h in hits)
    assert "анодный ток" not in prepare_query("Какой ток потребления детектора?")


# ── №10 (попутно): параметр аппарата — таблица паспорта всегда в контексте ──

@pytest.mark.parametrize("q,device,fact", [("Какая масса у Пардус-У?", U, "3,5 кг"), ("Какой тяжёлый Пардус-У?", U, "3,5 кг"),
                                           ("Сколько снимков на одном заряде у PardusR?", R, "250 шт")])
def test_passport_table_in_context_for_parameters(index, q, device, fact):
    hits = Assistant(index, FakeChat()).retrieve(q, device)
    assert hits[0].chunk.doc_type == "passport"
    assert any(fact in h.chunk.text for h in hits), [h.chunk.id for h in hits]


def test_comparison_by_preposition_po_has_no_detector(index):
    hits = Assistant(index, FakeChat()).retrieve("Сравните оба аппарата по массе", BOTH)
    assert all(h.chunk.device != COMMON for h in hits)                       # №45: «по» ≠ «ПО»
    assert any(h.chunk.device == COMMON for h in Assistant(index, FakeChat()).retrieve("Сравните ПО аппаратов", BOTH))


# ── №8: обрезанный, отфильтрованный, пустой ответ — ошибка, а не ответ; кеш с TTL ──

def _llm(url, tmp_path, **kw):
    s = replace(Settings(openai_api_key="sk-test", openai_base_url=url, model_name="gpt-4.1-mini",
                         llm_timeout=5.0, db_path=tmp_path / "t.db", log_salt=SALT, max_tokens=100), **kw)
    return OpenAIClient(s)


def test_truncated_answer_retried_once_then_error(tmp_path):
    with MockOpenAI(reply="Масса аппарата — 2,", finish_reason="length") as m:
        with pytest.raises(LLMError) as e:
            _llm(m.url, tmp_path).chat([{"role": "user", "content": "x"}])
        limits = [b["max_completion_tokens"] for b in m.chat_requests()]
    assert limits == [100, 200] and "length" in e.value.code


def test_truncated_then_complete_is_returned(tmp_path):
    def handler(path, body):
        if path.endswith("/chat/completions") and body["max_completion_tokens"] == 200:
            return 200, {"id": "c", "object": "chat.completion", "created": 0, "model": "m",
                         "choices": [{"index": 0, "finish_reason": "stop",
                                      "message": {"role": "assistant", "content": "Масса 2,5 кг [1]."}}]}
        return None
    with MockOpenAI(handler, reply="Масса — 2,", finish_reason="length") as m:
        assert _llm(m.url, tmp_path).chat([{"role": "user", "content": "x"}]) == "Масса 2,5 кг [1]."


@pytest.mark.parametrize("reply,finish", [("", "stop"), ("Частичный", "content_filter"), ("   ", "stop")])
def test_filtered_or_empty_is_error(tmp_path, reply, finish):
    with MockOpenAI(reply=reply, finish_reason=finish) as m:
        with pytest.raises(LLMError):
            _llm(m.url, tmp_path).chat([{"role": "user", "content": "x"}])


def test_bad_llm_answer_not_cached(index, tmp_path):
    with MockOpenAI(reply="", finish_reason="stop") as m:
        st = Storage(tmp_path / "t.db")
        a = Assistant(index, _llm(m.url, tmp_path).chat, st, model_name="m")
        ans = a.answer("Сколько весит Пардус-Р?")
    assert ans.error and ans.text and st.stats()["cache_size"] == 0


@pytest.mark.parametrize("reply", ["В документации этого нет. Обратитесь к дистрибьютору.",
                                   "Масса аппарата около двух с половиной килограммов."])   # без ссылок [n]
def test_refusal_and_uncited_not_cached(index, tmp_path, reply):
    chat = FakeChat(reply)
    a = Assistant(index, chat, Storage(tmp_path / "t.db"), model_name="m")
    a.answer("Сколько весит Пардус-Р?")
    assert not a.answer("Сколько весит Пардус-Р?").from_cache and len(chat.calls) == 2


def test_cache_ttl(index, tmp_path):
    st = Storage(tmp_path / "t.db", cache_ttl_days=1)
    chat = FakeChat()
    a = Assistant(index, chat, st, model_name="m")
    a.answer("Сколько весит Пардус-Р?")
    assert a.answer("Сколько весит Пардус-Р?").from_cache
    st._conn.execute("UPDATE cache SET created_at = created_at - 2 * 86400")
    st._conn.commit()
    assert not a.answer("Сколько весит Пардус-Р?").from_cache and len(chat.calls) == 2
    off = Storage(tmp_path / "u.db", cache_ttl_days=0)
    b = Assistant(index, FakeChat(), off, model_name="m")
    b.answer("Сколько весит Пардус-Р?")
    assert not b.answer("Сколько весит Пардус-Р?").from_cache and off.stats()["cache_size"] == 0


def test_cache_ttl_setting():
    assert Settings().cache_ttl_days == 7


# ── №12: диапазон ссылок ограничен ──

def test_cited_range_is_bounded():
    t0 = time.time()
    assert _cited("Ответ [1-999999999].", 6) == []
    assert _cited("Ответ [1-999999999].") == []
    assert time.time() - t0 < 0.1
    assert _cited("[2-9], [5], [0], [12]", 4) == [2, 3, 4]
    assert _cited("a [1], b [2–4], c [3, 5]") == [1, 2, 3, 4, 5]


def test_answer_with_huge_range_is_fast(index):
    a = Assistant(index, FakeChat("Масса 2,5 кг [1-100000000]."))
    t0 = time.time()
    a.answer("Сколько весит Пардус-Р?")
    assert time.time() - t0 < 2


# ── №24: eval ловит то, что раньше пропускал ──

from eval import run_eval as ev  # noqa: E402


def test_eval_numbers_have_boundaries_and_units():
    assert not ev.has_fact("Анодное напряжение 0,55–1,65 кВ", "55")
    assert not ev.has_fact("Срок службы 13 лет", "3 л")
    assert ev.has_fact("Срок службы 3 года", "3 г")
    assert ev.has_fact("до 70кВ", "70 кВ")                       # forbidden ловит запись без пробела
    assert ev.has_fact("максимум 1,5мА", "1,5 мА")
    assert ev.has_fact("Масса 2.5 кг", "2,5 кг")
    assert not ev.has_fact("Масса 2,55 кг", "2,5")
    assert not ev.has_fact("мощность 105", "10")
    assert ev.has_fact("55 – 65 кВ", "55-65 кВ")


def test_eval_legit_65_kv_for_u_is_not_forbidden():
    answer = "Диапазон 55–70 кВ, ступени 55, 60, 65 кВ и 70 кВ [1]."
    assert not ev.has_fact(answer, "55-65 кВ")


def test_eval_comparison_facts_bound_to_device():
    swapped = "Пардус-Р: 55–70 кВ, 3,5 кг. Пардус-У: 55–65 кВ, 2,5 кг."
    right = "– Пардус-Р: масса 2,5 кг [1]\n– Пардус-У: масса 3,5 кг [2]"
    fact = {"device": R, "value": "2,5 кг"}
    assert not ev.fact_ok(swapped, fact) and ev.fact_ok(right, fact)
    assert ev.fact_ok(right, {"device": U, "value": "3,5 кг"})


def test_eval_retrieval_requires_fact_in_fragments():
    it = {"q": "Какая масса у Пардус-У?", "route": U, "docs": ["pardus-u_manual"], "facts": ["3,5 кг"]}
    a = SimpleNamespace(resolve_route=lambda q, s=None, f=None: detect_device(q, s),
                        retrieve=lambda q, d: [SimpleNamespace(chunk=c) for c in load_chunks(CHUNKS)
                                               if c.id == "pardus-u_manual:0029"])
    tot = ev.Totals()
    out = ev.run_question(it, a, tot, SimpleNamespace(verbose=False, llm=False))
    assert tot.n["retr"] == [0, 1] and "3,5 кг" in out        # раньше: «✓ поиск», раз нашёлся pardus-u_manual


def test_eval_sources_of_other_device_rejected():
    src = SimpleNamespace(device=R, section="ОСНОВНЫЕ ТЕХНИЧЕСКИЕ ДАННЫЕ")
    assert not ev.source_ok(U, src) and ev.source_ok(R, src) and ev.source_ok(BOTH, src)
    assert ev.source_ok(COMMON, SimpleNamespace(device=U, section="3.2. Технические характеристики детектора"))


def test_eval_passes_including_review_questions_and_dialogs(capsys):
    assert ev.main([]) == 0
    out = capsys.readouterr().out
    assert "questions_review.yaml" in out and re.search(r"Маршрутизация\s+29/29", out)
    assert re.search(r"Сценарии\s+(\d+)/\1", out)
