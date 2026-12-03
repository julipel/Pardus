"""Этап C: база знаний (№4, №5, №21, №22, №23, №55, №56, решения владельца 1 и 2).

Каждый тест падает на коде или базе до исправления.
"""

import json
import shutil
from pathlib import Path

import pytest

from pardus.assistant import DOC_PRIORITY, SYSTEM_PROMPT, Assistant, order_by_source
from pardus.chunking import Chunk, chunk_document, split_sections
from pardus.devices import BOTH, COMMON, PARDUS_R, PARDUS_U
from pardus.ingest import (
    SourceDoc,
    _page_count,
    _text_layer,
    apply_redactions,
    clean_pages,
    join_hyphens,
    load_manifest,
    load_redactions,
)
from pardus.search import Hit, SearchIndex, load_chunks
from scripts.build_kb import docs_to_extract
from scripts.verify_kb import FACTS, verify

ROOT = Path(__file__).resolve().parent.parent
CHUNKS = ROOT / "knowledge" / "chunks.jsonl"
PDFTOTEXT = shutil.which("pdftotext") is not None


def _doc(**kw) -> SourceDoc:
    base = dict(id="t", file="t.pdf", device=PARDUS_R, doc_type="manual", title="РЭ")
    base.update(kw)
    return SourceDoc(**base)


# ── №4: склейка переносов не трогает номера и названия ──

def test_hyphen_join_keeps_codes_and_names():
    assert join_hyphens("из-\nделие") == "изделие"                       # перенос слова
    assert join_hyphens("(ЕРУЛ - Г004-\n00110-00/02416525)") == "(ЕРУЛ - Г004-00110-00/02416525)"
    assert join_hyphens("ТУ 26.60.11-\n114-52128258-2025") == "ТУ 26.60.11-114-52128258-2025"
    assert join_hyphens("СанПиН 2.6.4115-\n25") == "СанПиН 2.6.4115-25"
    assert join_hyphens("ГОСТ IEC 60601-1-\n2.") == "ГОСТ IEC 60601-1-2."
    assert join_hyphens("ООО «НПО «ТЕХНО-\nМЕД»") == "ООО «НПО «ТЕХНО-МЕД»"


def test_clean_pages_keeps_registry_number():
    raw = {1: "4. Регистрационный номер: Г004-00110-00/02416525 (ЕРУЛ - Г004-\n00110-00/02416525);"}
    assert "ЕРУЛ - Г004-00110-00/02416525" in clean_pages(raw)[1]


# ── №22: номер страницы удаляется только у края и только если согласуется с нумерацией ──

def test_single_numbers_inside_tables_survive():
    # «1» стоит на каждой странице: раньше её снимали и регулярка номера страницы, и поиск колонтитулов
    raw = {
        n: f"Комплектность, лист {n}\nАппарат с рентгеновской трубкой\n1\nДетектор FRV1417W\n1\nТекст {n}\n{n}"
        for n in range(5, 12)
    }
    out = clean_pages(raw)
    for n in range(5, 12):
        lines = out[n].splitlines()
        assert lines.count("1") == 2, out[n]               # количества «1» в комплектности
        assert lines[-1] == f"Текст {n}"                   # номер страницы снят


def test_page_number_with_offset_removed_and_row_numbers_kept():
    # напечатанный номер = номер PDF − 2; в середине — номера строк таблицы «2», «3»
    raw = {n: f"Таблица\n2\nЖелтый цвет светодиода\n3\nДетектор не включается\nКонец\n- {n - 2} -" for n in range(10, 16)}
    out = clean_pages(raw)
    assert "\n2\n" in f"\n{out[12]}\n" and "\n3\n" in f"\n{out[12]}\n"
    assert not out[12].rstrip().endswith("10 -")


def test_real_knowledge_has_quantities_back():
    md = (ROOT / "knowledge" / "pages" / "pardus-u_manual.md").read_text(encoding="utf-8")
    assert "Конус ограничительный 1 ООО «Петерконсалт», Россия" in md
    assert "2 | Желтый цвет светодиода |" in md and "3 | Детектор не включается |" in md
    md_r = (ROOT / "knowledge" / "pages" / "pardus-r_manual.md").read_text(encoding="utf-8")
    assert "«ПАРДУС-Р с рентгеновской трубкой 1" in md_r


# ── №23: заголовок с запятой в конце склеивается со второй строкой ──

def test_heading_ending_with_comma_is_joined():
    doc = _doc(headings="numbered")
    pages = {
        14: "1. ОПИСАНИЕ ИЗДЕЛИЯ\n1.1. Аппарат\nТекст про аппарат.\n"
            "1.2. Детектор рентгеновского излучения\n"
            "1.2.1. Детектор рентгеновского излучения плоскопанельный цифровой,\n"
            "модель FRV1417W\nДетектор применяется для оцифровки.\n"
            "1.2.2. Светодиодный индикатор и кнопка питания\nТекст про индикатор.",
    }
    titles = [s.title.split(" › ")[-1] for s in split_sections(doc, pages)]
    assert "1.2.1. Детектор рентгеновского излучения плоскопанельный цифровой, модель FRV1417W" in titles
    assert "1.2.2. Светодиодный индикатор и кнопка питания" in titles


def test_real_manual_has_sections_4_2_x():
    sections = {json.loads(l)["section"].split(" › ")[-1].split(" ")[0]
                for l in CHUNKS.open(encoding="utf-8") if '"pardus-r_manual"' in l}
    assert {f"4.2.{i}." for i in range(1, 10)} <= sections


def test_short_section_kept_with_its_title():
    doc = _doc(headings="caps", device=COMMON, doc_type="detector_manual")
    pages = {20: "ПРОТИВОПОКАЗАНИЯ\nНе выявлены у данного изделия на текущий момент.\n"
                 "ВОЗМОЖНЫЕ НЕЖЕЛАТЕЛЬНЫЕ ЯВЛЕНИЯ\nНе обнаружено\nЭКСПЛУАТАЦИЯ ИЗДЕЛИЯ\nТекст про эксплуатацию изделия."}
    texts = [c.text for c in chunk_document(doc, pages)]
    assert "ВОЗМОЖНЫЕ НЕЖЕЛАТЕЛЬНЫЕ ЯВЛЕНИЯ: Не обнаружено" in texts


# ── решение 2: мобильный номер вычеркивается при сборке ──

def test_redaction_rules_from_manifest():
    rules = load_redactions(ROOT / "sources.yaml")
    text = "Саранск, ул. Лодыгина, д. 3.\nТел. +7 (921) 883-00-01\nЭл. почта: peterconsult@mail.ru"
    out = apply_redactions(text, rules)
    assert "883-00-01" not in out and "peterconsult@mail.ru" in out
    assert apply_redactions("Тел. +7 (812) 946-00-01", rules) == "Тел. +7 (812) 946-00-01"


def test_no_redacted_number_anywhere_in_knowledge():
    for path in [CHUNKS, *(ROOT / "knowledge" / "pages").glob("*.md")]:
        assert "883-00-01" not in path.read_text(encoding="utf-8"), path.name


# ── №21, №55, №56: манифест и извлечение ──

def test_manifest_detector_uses_embedded_layer_and_is_protected():
    docs = {d.id: d for d in load_manifest(ROOT / "sources.yaml")}
    for doc_id in ("detector_manual", "detector_ru"):
        assert docs[doc_id].ocr and docs[doc_id].extract == "embedded" and docs[doc_id].edited
    assert docs["futureview_manual"].edited
    assert docs["detector_manual"].pages == [3, 43]           # стр. 44 — уже титул FutureView
    ids = {d.id for d in docs_to_extract(docs.values())}
    assert "detector_manual" not in ids and "pardus-r_manual" in ids
    assert {d.id for d in docs_to_extract(docs.values(), force=True)} == set(docs)


def test_pages_must_be_a_range():
    with pytest.raises(ValueError):
        _doc(pages=[2, 5, 14])
    with pytest.raises(ValueError):
        _doc(extract="ocrmypdf")


@pytest.mark.skipif(not PDFTOTEXT, reason="нет pdftotext")
def test_text_layer_is_utf8_and_page_count_without_pdfinfo(monkeypatch):
    pdf = ROOT / "sources" / "pardus-r_registry.pdf"
    assert "Регистрационный номер" in _text_layer(pdf, 1)
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda t: None if t == "pdfinfo" else real_which(t))
    assert _page_count(pdf) == 3


# ── №5, №21: значения в базе совпадают с PDF ──

def test_verify_kb_passes():
    assert verify(check_pdf=PDFTOTEXT) == []


def test_verify_kb_catches_corruption(tmp_path):
    lines = CHUNKS.read_text(encoding="utf-8").splitlines()
    bad = [l.replace("Г004-00110-00/02416525 (ЕРУЛ - Г004-00110", "Г004-00110-00/02416525 (ЕРУЛ - Г00400110")
            .replace("максимум 2,5 А", "максимум 25 А") for l in lines]
    p = tmp_path / "chunks.jsonl"
    p.write_text("\n".join(bad) + "\n", encoding="utf-8")
    errors = verify(p, check_pdf=False)
    assert any("Г00400110" in e for e in errors)
    assert any("pardus-r_registry" in e and "во фрагментах нет" in e for e in errors)
    assert any("detector_manual" in e and "2,5 А" in e for e in errors)


def test_facts_cover_both_devices_detector_and_its_ru():
    docs = {f.doc for f in FACTS}
    assert {"pardus-r_passport", "pardus-u_passport", "pardus-r_registry", "pardus-u_registry",
            "detector_manual", "detector_ru"} <= docs


def test_detector_ru_found_on_common_route():
    index = SearchIndex(load_chunks(CHUNKS))
    hits = index.search("номер регистрационного удостоверения детектора FRV1417W", COMMON, 6)
    assert hits[0].chunk.doc_id == "detector_ru"
    assert "РЗН 2025/25136" in hits[0].chunk.text


# ── решение 1: паспорт — эталон и идёт первым в контексте ──

def _hit(doc_type: str, device: str = PARDUS_U, n: int = 0) -> Hit:
    c = Chunk(id=f"{doc_type}:{n}", doc_id=f"{device}_{doc_type}", device=device, doc_type=doc_type,
              doc_title="", section="", page_start=1, page_end=1, text="x")
    return Hit(c, 1.0)


def test_order_by_source_passport_first_stable():
    hits = [_hit("manual", n=1), _hit("passport", n=2), _hit("manual", n=3), _hit("registry", n=4),
            _hit("detector_manual", COMMON, 5), _hit("passport", n=6)]
    ids = [h.chunk.id for h in order_by_source(hits)]
    assert ids == ["passport:2", "passport:6", "registry:4", "manual:1", "manual:3", "detector_manual:5"]
    both = [_hit("manual", PARDUS_U, 1), _hit("passport", PARDUS_U, 2),
            _hit("manual", PARDUS_R, 3), _hit("passport", PARDUS_R, 4)]
    assert [(h.chunk.device, h.chunk.doc_type) for h in order_by_source(both, device_first=True)] == [
        (PARDUS_R, "passport"), (PARDUS_R, "manual"), (PARDUS_U, "passport"), (PARDUS_U, "manual")]
    assert DOC_PRIORITY["passport"] < DOC_PRIORITY["manual"]


@pytest.mark.parametrize("q,device", [
    ("Какой номинальный анодный ток у Пардус-У?", PARDUS_U),
    ("Какая масса Пардус-Р?", PARDUS_R),
    ("Сравни анодный ток Пардус-Р и Пардус-У", BOTH),
])
def test_retrieval_puts_passport_before_manual(q, device):
    assistant = Assistant(SearchIndex(load_chunks(CHUNKS)), lambda m: "")
    hits = assistant.retrieve(q, device)
    for dev in {h.chunk.device for h in hits}:
        ranks = [DOC_PRIORITY.get(h.chunk.doc_type, 3) for h in hits if h.chunk.device == dev]
        assert ranks == sorted(ranks), [(h.chunk.doc_id) for h in hits]
    assert any(h.chunk.doc_type == "passport" for h in hits)


def test_prompt_requires_both_formulations_on_discrepancy():
    p = SYSTEM_PROMPT.lower()
    assert "эталон" in p and "паспорт" in p and "расходятся" in p and "обе формулировки" in p
