"""Тесты без сети и без OpenAI: модель подменяется заглушкой."""

import json
from pathlib import Path

import pytest

from pardus.assistant import Assistant, _cited, _strip_markdown, format_plain
from pardus.chunking import _is_caps_heading, _is_successor, chunk_document, split_sections
from pardus.devices import BOTH, COMMON, PARDUS_R, PARDUS_U, detect_device
from pardus.ingest import SourceDoc, clean_pages
from pardus.search import SearchIndex, load_chunks, tokenize
from pardus.storage import Storage

ROOT = Path(__file__).resolve().parent.parent
CHUNKS = ROOT / "knowledge" / "chunks.jsonl"


@pytest.fixture(scope="module")
def index():
    return SearchIndex(load_chunks(CHUNKS))


# ── разбиение на разделы ──

def test_successor_rules():
    assert _is_successor((3, 1), (3, 2))
    assert _is_successor((3, 1), (3, 1, 1))
    assert _is_successor((3, 1, 2), (4,))
    assert not _is_successor((4, 2), (1,))        # пункт списка «1.» внутри раздела 4.2
    assert not _is_successor((3, 1), (3, 3))


def test_caps_heading():
    assert _is_caps_heading("ОСНОВНЫЕ ТЕХНИЧЕСКИЕ ДАННЫЕ")
    assert not _is_caps_heading("ВНИМАНИЕ!")
    assert not _is_caps_heading("MADE IN CHINA")
    assert not _is_caps_heading("Масса, не более 2,5 кг")


def test_numbered_sections_and_list_items():
    doc = SourceDoc(id="t", file="t.pdf", device=PARDUS_R, doc_type="manual", title="РЭ", headings="numbered")
    pages = {
        5: "1. КОМПЛЕКТНОСТЬ\n1. Аппарат – 1 шт.\n2. Сумка – 1 шт.\n2. ОСНОВНЫЕ ПРАВИЛА БЕЗОПАСНОСТИ\n"
           "2.1. Общая безопасность\nТекст про безопасность достаточно длинный.",
        6: "2.2. Электрическая безопасность\nЕщё один текст про электричество.",
    }
    titles = [s.title for s in split_sections(doc, pages)]
    assert titles == [
        "1. КОМПЛЕКТНОСТЬ",
        "2. ОСНОВНЫЕ ПРАВИЛА БЕЗОПАСНОСТИ › 2.1. Общая безопасность",
        "2. ОСНОВНЫЕ ПРАВИЛА БЕЗОПАСНОСТИ › 2.2. Электрическая безопасность",
    ]
    chunks = chunk_document(doc, pages)
    assert chunks[-1].page_start == 6 and chunks[-1].device == PARDUS_R


def test_clean_pages_removes_running_headers():
    raw = {i: f"Руководство по эксплуатации, вер. 3.4\nТекст страницы {i}\n{i}" for i in range(1, 8)}
    out = clean_pages(raw)
    assert "Руководство по эксплуатации" not in out[3]
    assert out[3].strip() == "Текст страницы 3"


# ── база знаний ──

def test_knowledge_base_covers_all_documents():
    ids = {json.loads(l)["doc_id"] for l in CHUNKS.open(encoding="utf-8")}
    assert ids == {
        "pardus-r_manual", "pardus-r_passport", "pardus-r_registry",
        "pardus-u_manual", "pardus-u_passport", "pardus-u_registry",
        "detector_manual", "detector_ru", "futureview_manual",
    }


def test_key_facts_present_in_chunks():
    text = {d: "" for d in ("pardus-r_passport", "pardus-u_passport")}
    for line in CHUNKS.open(encoding="utf-8"):
        c = json.loads(line)
        if c["doc_id"] in text:
            text[c["doc_id"]] += c["text"]
    assert "55 - 65 кВ" in text["pardus-r_passport"] and "2,5 кг" in text["pardus-r_passport"]
    assert "55 - 70 кВ" in text["pardus-u_passport"] and "3,5 кг" in text["pardus-u_passport"]


# ── маршрутизация ──

@pytest.mark.parametrize("q,expected", [
    ("Какое напряжение у Пардус-Р?", PARDUS_R),
    ("пардус-у вес", PARDUS_U),
    ("Пардус У вес", PARDUS_U),
    ("пардус у вес", None),      # строчная «у» через пробел может быть предлогом («пардус у детей») — переспрос
    ("Pardus-R battery", PARDUS_R),
    ("Чем Пардус-Р отличается от Пардус-У", BOTH),
    ("какой аппарат выбрать для ФАПа", BOTH),
    ("Как отправить снимок в PACS?", COMMON),
    ("Как зарегистрировать лицензию FutureView?", COMMON),
    ("Какая масса детектора и аппарата?", None),     # про аппарат — без названия нельзя
    ("Сколько весит?", None),
])
def test_detect_device(q, expected):
    assert detect_device(q).device == expected


def test_session_device_used_when_not_named():
    assert detect_device("Сколько весит?", session_device=PARDUS_U).device == PARDUS_U
    assert detect_device("А у Пардус-Р?", session_device=PARDUS_U).device == PARDUS_R


# ── поиск ──

def test_tokenize_keeps_numbers():
    assert "2.5" in tokenize("Масса 2,5 кг")


@pytest.mark.parametrize("device,other", [(PARDUS_R, PARDUS_U), (PARDUS_U, PARDUS_R)])
def test_search_never_returns_other_device(index, device, other):
    for q in ["анодное напряжение", "масса", "гарантия", "регистрационное удостоверение", "комплектность"]:
        hits = index.search(q, device, top_k=10)
        assert hits
        assert all(h.chunk.device in (device, COMMON) for h in hits), q


def test_search_both_gets_each_device(index):
    hits = index.search("технические характеристики", BOTH, top_k=4, include_common=False)
    devices = {h.chunk.device for h in hits}
    assert devices == {PARDUS_R, PARDUS_U}


# ── ассистент ──

class FakeChat:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def __call__(self, messages):
        self.calls.append(messages)
        return self.reply


def test_asks_for_device(index):
    a = Assistant(index, FakeChat("x"))
    ans = a.answer("Какое анодное напряжение?")
    assert ans.needs_device and ans.device is None


def test_answer_sources_from_citations(index, tmp_path):
    chat = FakeChat("**Диапазон** 55–70 кВ [1], шаг 5 кВ [1, 2].")
    a = Assistant(index, chat, Storage(tmp_path / "t.db"), top_k=4, model_name="m")
    ans = a.answer("Какой диапазон анодного напряжения у Пардус-У?")
    assert ans.device == PARDUS_U
    assert "**" not in ans.text
    assert [s.n for s in ans.sources] == [1, 2]
    prompt = chat.calls[0][1]["content"]
    assert "Пардус-У" in prompt and "| Пардус-Р |" not in prompt

    again = a.answer("какой диапазон анодного напряжения у пардус-у")
    assert again.from_cache and len(chat.calls) == 1
    assert "Источники:" in format_plain(again)


def test_no_sources_when_not_found(index):
    a = Assistant(index, FakeChat("В документации этого нет [1]. Обратитесь к производителю."))
    ans = a.answer("Сколько стоит Пардус-У?")
    assert ans.sources == []


def test_llm_error_is_not_cached(index, tmp_path):
    def boom(_):
        raise RuntimeError("Сервис недоступен")
    st = Storage(tmp_path / "t.db")
    a = Assistant(index, boom, st)
    ans = a.answer("Масса Пардус-Р?")
    assert ans.error and st.stats()["cache_size"] == 0


def test_helpers():
    assert _cited("a [1], b [2–4], c [3, 5]") == [1, 2, 3, 4, 5]
    assert _strip_markdown("## Заголовок\n* пункт") == "Заголовок\n– пункт"


def test_storage_log_and_csv(tmp_path):
    st = Storage(tmp_path / "t.db")
    st.log(channel="telegram", question="Вопрос?", user_id="1", device=PARDUS_R, answer="Ответ")
    assert st.stats()["total"] == 1
    assert "Вопрос?" in st.export_csv().decode("utf-8-sig")
