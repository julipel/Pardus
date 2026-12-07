"""Вопросы не по теме, отказ без источников, версия промпта в ключе кеша, MAX_TOKENS по умолчанию."""

from pathlib import Path

import pytest

from pardus import assistant as asst
from pardus.assistant import OFF_TOPIC, OFF_TOPIC_MARKER, SYSTEM_PROMPT, Assistant, format_plain, is_off_topic
from pardus.config import Settings
from pardus.search import SearchIndex, load_chunks
from pardus.storage import Storage
from test_stage_b import FakeChat

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def index():
    return SearchIndex(load_chunks(ROOT / "knowledge" / "chunks.jsonl"))


@pytest.mark.parametrize("reply", [OFF_TOPIC_MARKER, f" {OFF_TOPIC_MARKER}.\n", f"«{OFF_TOPIC_MARKER}»",
                                   OFF_TOPIC_MARKER.lower(), OFF_TOPIC_MARKER.replace("_", " ")])
def test_off_topic_marker_variants(reply):
    assert is_off_topic(reply)


@pytest.mark.parametrize("reply", ["Масса 2,5 кг [1].", f"{OFF_TOPIC_MARKER}: но масса 2,5 кг [1]", ""])
def test_not_off_topic(reply):
    assert not is_off_topic(reply)


def test_off_topic_answer_fixed_no_sources_not_cached(index, tmp_path):
    st = Storage(tmp_path / "t.db")
    chat = FakeChat(reply=OFF_TOPIC_MARKER)
    a = Assistant(index, chat, st, model_name="m")
    ans = a.answer("Какая завтра в Москве будет погода? Пардус-Р")
    assert ans.text == OFF_TOPIC and not ans.sources and not ans.error
    assert "rzvit" not in format_plain(ans) and "Источники" not in format_plain(ans)
    a.answer("Какая завтра в Москве будет погода? Пардус-Р")
    assert len(chat.calls) == 2                                   # не из кеша


def test_no_answer_phrase_drops_sources(index, tmp_path):
    a = Assistant(index, FakeChat(reply="В документации этого нет. [1] Обратитесь к дистрибьютору."),
                  Storage(tmp_path / "t.db"), model_name="m")
    assert not a.answer("Где купить Пардус-Р?").sources
    a = Assistant(index, FakeChat(reply="В предоставленных фрагментах не указано. [1]"),
                  Storage(tmp_path / "t2.db"), model_name="m")
    assert not a.answer("Где купить Пардус-Р?").sources


def test_prompt_rules():
    p = SYSTEM_PROMPT
    assert OFF_TOPIC_MARKER in p and "«В документации этого нет.»" in p
    assert "Отвечай только на заданный вопрос" in p
    assert "не упоминай «фрагменты»" in p
    assert "к фразам о том" in p and "сведений нет" in p


def test_cache_key_depends_on_prompt(index, monkeypatch):
    a = Assistant(index, FakeChat(), model_name="m")
    v1 = a.version
    monkeypatch.setattr(asst, "PROMPT_VERSION", "deadbeef")
    assert a.version != v1 and a.version.endswith(":deadbeef")


def test_max_tokens_default():
    assert Settings.max_tokens == 1500
    assert "MAX_TOKENS=1500" in (ROOT / "env.example").read_text(encoding="utf-8")
