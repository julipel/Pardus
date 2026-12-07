"""Регистрация, класс риска и назначение: нужный фрагмент всегда в контексте, как бы ни ранжировал поиск."""

from pathlib import Path

import pytest

from pardus.assistant import Assistant
from pardus.devices import BOTH, COMMON, PARDUS_R, PARDUS_U
from pardus.search import SearchIndex, load_chunks
from test_stage_b import FakeChat

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def assistant():
    return Assistant(SearchIndex(load_chunks(ROOT / "knowledge" / "chunks.jsonl")), FakeChat())


def _text(hits):
    return "\n".join(h.chunk.text for h in hits)


@pytest.mark.parametrize("q,device,fact", [
    ("номер ру пардус у", PARDUS_U, "Г004-00110-00/04753046"),
    ("Какое регистрационное удостоверение у аппарата?", PARDUS_R, "Г004-00110-00/02416525"),
    ("Он есть в реестре Росздравнадзора?", PARDUS_R, "Г004-00110-00/02416525"),
    ("Какой номер РУ у детектора FRV1417W?", COMMON, "РЗН 2025/25136"),
    ("Какой класс потенциального риска?", PARDUS_U, "2б"),
    ("код НКМИ пардус р", PARDUS_R, "113880"),
    ("Вид медицинского изделия по номенклатуре?", PARDUS_U, "173270"),
    ("Какой код ОКПД2?", PARDUS_R, "26.60.11.113"),
    ("в каких случаях подходит этот аппарат", PARDUS_R, "позвоночника"),
    ("Для чего предназначен аппарат?", PARDUS_U, "флюорограф"),
    ("Есть противопоказания?", PARDUS_R, "маммографии"),
])
def test_pinned_fact_in_context(assistant, q, device, fact):
    assert fact in _text(assistant._pinned(q, device))
    assert fact in _text(assistant._search(q, device, None))


def test_both_registry_numbers_in_comparison(assistant):
    text = _text(assistant._search("напиши номеру РУ обоих аппаратов", BOTH, None))
    assert "Г004-00110-00/02416525" in text and "Г004-00110-00/04753046" in text


def test_both_registry_and_nkmi_in_comparison(assistant):
    text = _text(assistant._search("напиши номера ру и коды нкми обоих аппаратов", BOTH, None))
    for fact in ("Г004-00110-00/02416525", "Г004-00110-00/04753046", "113880", "173270"):
        assert fact in text, fact


def test_prompt_partial_answer_rule():
    from pardus.assistant import SYSTEM_PROMPT
    assert "ни на одну часть вопроса" in SYSTEM_PROMPT and "«В документации не указано …»" in SYSTEM_PROMPT


@pytest.mark.parametrize("q", ["Сколько весит аппарат?", "Как включить аппарат?", "Поверните в ту сторону",
                               "Как работать руками в перчатках?"])
def test_no_pins_for_other_questions(assistant, q):
    assert assistant._pinned(q, PARDUS_R) == []


def test_pinned_device_isolated(assistant):
    for dev in (PARDUS_R, PARDUS_U):
        hits = assistant._pinned("номер РУ и назначение", dev)
        assert hits and {h.chunk.device for h in hits} == {dev}
