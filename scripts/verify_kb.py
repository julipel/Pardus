"""
Сверка базы знаний с исходными PDF по ключевым значениям.

    python -m scripts.verify_kb            # код 0 — всё сходится, 1 — есть расхождения

Что проверяется:
1. Каждое ключевое значение (РУ, ТУ, кВ, мА, масса, габариты, фокус, число снимков,
   срок службы, гарантия — для обоих аппаратов, детектора и его РУ) лежит в knowledge/chunks.jsonl
   во фрагменте нужного документа ЦЕЛИКОМ (вместе с названием параметра, не разорвано между фрагментами).
2. То же значение есть на указанной странице PDF (pdftotext). Значения, которых нет в текстовом
   слое (страница-картинка или таблица, которую pdftotext разваливает), сверены по картинке
   страницы вручную — у них указано pdf=None и причина.
3. В базе нет известных испорченных строк (склейки номеров, ошибки OCR, вычеркнутый телефон).

Эталоны взяты из review/kb-reviewer.md (приложения A и B) и сверены с картинками страниц.
Запускается и из pytest (tests/test_stage_c.py), поэтому любая пересборка базы, которая
испортит эти значения, роняет тесты.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pardus.ingest import load_manifest  # noqa: E402
from pardus.textio import utf8_stdio  # noqa: E402


@dataclass(frozen=True)
class Fact:
    doc: str                 # id документа из sources.yaml
    page: int                # страница PDF
    text: str                # что должно быть во фрагменте (пробелы и виды тире не важны)
    pdf: Optional[str] = ""  # "" — искать text в PDF; строка — искать её; None — сверено по картинке


IMG = None  # pdf=None: значения нет в текстовом слое, сверено по картинке страницы

FACTS: List[Fact] = [
    # ── «Пардус-Р»: выписка из реестра ──
    Fact("pardus-r_registry", 1, "Г004-00110-00/02416525 (ЕРУЛ - Г004-00110-00/02416525)",
         pdf="Г004-00110-00/02416525 (ЕРУЛ - Г004-"),
    Fact("pardus-r_registry", 1, "регистрации медицинского изделия: 05.06.2025"),
    Fact("pardus-r_registry", 1, "ТУ 26.60.11-113-52128258-2024"),
    # ── «Пардус-Р»: паспорт ──
    # в таблицах pdftotext (xpdf) сдвигает значения на соседние строки, поэтому в PDF ищется только значение
    Fact("pardus-r_passport", 5, "Габаритные размеры, не более 330х200х130 мм"),
    Fact("pardus-r_passport", 5, "Масса, не более 2,5 кг"),
    Fact("pardus-r_passport", 5, "Диапазон анодного напряжения 55 - 65 кВ"),
    Fact("pardus-r_passport", 5, "Шаг установки анодного напряжения 5 кВ"),
    Fact("pardus-r_passport", 5, "Номинальный анодный ток 0,15 мА", pdf="0,15 мА"),
    Fact("pardus-r_passport", 5, "Диапазон времени экспозиции 0,1-0,9 с", pdf="0,1-0,9 с"),
    Fact("pardus-r_passport", 5, "Диаметр фокусного пятна, не более 0,2 мм", pdf="0,2 мм"),
    Fact("pardus-r_passport", 5, "Выходное напряжение аккумуляторной батареи 14-16 В", pdf="14-16 В"),
    Fact("pardus-r_passport", 6, "Номинальная емкость аккумуляторной батареи 2,2-2,9 А·ч"),
    Fact("pardus-r_passport", 6, "Минимальное количество выполняемых снимков на полностью\n250 шт.",
         pdf="250 шт."),
    Fact("pardus-r_passport", 4, "Средний срок службы изделия – 3 года."),
    Fact("pardus-r_passport", 8, "срок эксплуатации – 12 месяцев со дня завершения пуско-наладочных работ"),
    # ── «Пардус-Р»: РЭ ──
    Fact("pardus-r_manual", 20, "Электрические характеристики 22-26 В постоянного тока, максимум 2,5 A",
         pdf="мум 2,5 A"),   # pdftotext разваливает ячейку «максимум»; сверено по картинке
    Fact("pardus-r_manual", 5, "Тел. +7 (812) 946-00-01"),
    # ── «Пардус-У»: выписка из реестра ──
    Fact("pardus-u_registry", 1, "Г004-00110-00/04753046 (ЕРУЛ - Г004-00110-00/04753046)",
         pdf="Г004-00110-00/04753046 (ЕРУЛ - Г004-"),
    Fact("pardus-u_registry", 1, "регистрации медицинского изделия: 07.04.2026"),
    Fact("pardus-u_registry", 1, "ТУ 26.60.11-114-52128258-2025"),
    # ── «Пардус-У»: паспорт ──
    Fact("pardus-u_passport", 6, "Габаритные размеры, не более 260 х 195 х 92 мм"),
    Fact("pardus-u_passport", 6, "Масса 3,5 кг"),
    Fact("pardus-u_passport", 6, "Диапазон анодного напряжения 55 - 70 кВ*"),
    Fact("pardus-u_passport", 6, "Номинальное значение анодного тока 1,5** мА"),
    Fact("pardus-u_passport", 6, "Минимальное время паузы 20 с"),
    Fact("pardus-u_passport", 6, "Выходная мощность генератора, максимальная 105 Вт"),
    Fact("pardus-u_passport", 7, "Номинальный размер фокусного пятна 0,6 мм (±25%)"),
    Fact("pardus-u_passport", 7, "Выходное напряжение аккумуляторной батареи 20,2 – 25,2 В", pdf="20,2 – 25,2 В"),
    Fact("pardus-u_passport", 7, "Номинальная емкость аккумуляторной батареи 1,8 А·ч", pdf="1,8 А·ч"),
    Fact("pardus-u_passport", 7, "Минимальное количество выполняемых снимков на полностью\n100 шт.",
         pdf="100 шт."),
    Fact("pardus-u_passport", 7, "Минимальное значение анодного тока 1,2 мА при 55 кВ и максимальное значение 1,7 мА при 70 кВ"),
    Fact("pardus-u_passport", 5, "Средний срок службы изделия – 3 года."),
    Fact("pardus-u_passport", 10, "Гарантийный срок эксплуатации – 12 месяцев со дня ввода в эксплуатацию"),
    # ── «Пардус-У»: РЭ (номера, которые портила склейка переносов) ──
    Fact("pardus-u_manual", 83, "по ТУ 26.60.11-114-52128258-2025 предназначена", pdf="ТУ 26.60.11-"),
    Fact("pardus-u_manual", 54, "СанПиН 2.6.4115-25", pdf="2.6.4115-"),
    # ── детектор FRV1417W: РЭ (скан, вычитан по картинкам) ──
    Fact("detector_manual", 26, "вход: 100~240 В переменного тока; 1,4~0,7 А; 50~60 Гц", pdf="1,4-0,7 А"),
    Fact("detector_manual", 26, "Детектор, электрические характеристики: 22-26 В постоянного тока, максимум 2,5 А",
         pdf="2,5 А"),
    Fact("detector_manual", 26, "Время работы аккумулятора в режиме ожидания: Максимум 6 ч", pdf="Максимум 6 ч"),
    Fact("detector_manual", 26, "Батарея питания, номинальное напряжение: 11,4 В постоянного тока",
         pdf="11,4 В постоянного тока"),
    Fact("detector_manual", 27, "Детектор, габаритные размеры (ШхГхВ): 460x383x15 мм", pdf=IMG),
    Fact("detector_manual", 27, "Детектор, масса: 2,7 кг", pdf=IMG),
    Fact("detector_manual", 28, "Максимальная доза линейного облучения (типовая) | 88 мкГр", pdf="88 мкГр"),
    Fact("detector_manual", 28, "Разрешение изображения | 2500 x 3052 пикселей", pdf="3052 пикселей"),
    Fact("detector_manual", 29, "Частота передачи | 5,2; 5,3; 5,6; 2,4 ГГц", pdf="5,2, 5,3, 5,6, 2,4 ГГц"),
    Fact("detector_manual", 39, "1 Вт | 1,2 м | 1,2 м | 2,3 м", pdf=IMG),
    Fact("detector_manual", 20, "ВОЗМОЖНЫЕ НЕЖЕЛАТЕЛЬНЫЕ ЯВЛЕНИЯ: Не обнаружено", pdf=IMG),
    # ── детектор: регистрационное удостоверение (скан) ──
    Fact("detector_ru", 1, "от 04 апреля 2025 года № РЗН 2025/25136"),
    Fact("detector_ru", 1, "Номер регистрационного досье № РД-67930/16334 от 17.03.2025"),
    Fact("detector_ru", 1, "Класс потенциального риска применения медицинского изделия 2а"),
    Fact("detector_ru", 1, "26.60.11.130"),
    Fact("detector_ru", 2, "модель FRV1417W - 1 шт.", pdf="модель FRV1417W"),
]

# Строки, которые появлялись из-за дефектов извлечения (review/kb-reviewer.md) или вычеркнуты владельцем
FORBIDDEN = [
    "Г00400110",          # склейка «Г004-\n00110» (№4)
    "26.60.11114",        # ТУ «Пардус-У» (№4)
    "11452128258",
    "2.6.411525",         # СанПиН (№4)
    "60601-12",           # ГОСТ IEC 60601-1-2 (№4)
    "ОСПОРБ99",
    "максиЭлектрические",  # склейка с соседней колонкой
    "1,4-9,7",            # OCR детектора (№5)
    "Macca",
    "ERVI417W",           # OCR РУ детектора (№21)
    "ЗН 2025/25 ",
    "883-00-01",          # вычеркнут (решение владельца 2)
    "ЯРЛЫК БАТАРЕИ`",
]

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—−~"), "-")


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.translate(_DASHES)).strip()


@lru_cache(maxsize=None)
def _pdf_page(path: str, page: int) -> str:
    out = subprocess.run(
        ["pdftotext", "-enc", "UTF-8", "-layout", "-f", str(page), "-l", str(page), path, "-"],
        capture_output=True, check=True,
    ).stdout.decode("utf-8", "replace")
    return norm(out)


def load_chunks(path: Path) -> List[dict]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def verify(chunks_path: Path = ROOT / "knowledge" / "chunks.jsonl",
           sources_dir: Path = ROOT / "sources",
           check_pdf: Optional[bool] = None) -> List[str]:
    """Список расхождений (пустой — всё сходится)."""
    if check_pdf is None:
        check_pdf = shutil.which("pdftotext") is not None
    files: Dict[str, str] = {d.id: d.file for d in load_manifest(ROOT / "sources.yaml")}
    chunks = load_chunks(chunks_path)
    by_doc: Dict[str, List[dict]] = {}
    for c in chunks:
        by_doc.setdefault(c["doc_id"], []).append(c)

    errors: List[str] = []
    for f in FACTS:
        want = norm(f.text)
        hits = [c for c in by_doc.get(f.doc, []) if want in norm(c["text"])]
        if not hits:
            errors.append(f"{f.doc} стр. {f.page}: во фрагментах нет «{f.text}»")
        elif not any(c["page_start"] <= f.page <= c["page_end"] for c in hits):
            errors.append(f"{f.doc}: «{f.text}» найдено, но не на стр. {f.page}")
        if check_pdf and f.pdf is not None:
            pdf_want = norm(f.pdf or f.text)
            if pdf_want not in _pdf_page(str(sources_dir / files[f.doc]), f.page):
                errors.append(f"{f.doc} стр. {f.page}: в PDF нет «{f.pdf or f.text}» — эталон устарел?")

    for c in chunks:
        for bad in FORBIDDEN:
            if bad in c["text"]:
                errors.append(f"{c['id']}: испорченная или вычеркнутая строка «{bad.strip()}»")
    return errors


def main() -> int:
    utf8_stdio()
    check_pdf = shutil.which("pdftotext") is not None
    errors = verify(check_pdf=check_pdf)
    if not check_pdf:
        print("⚠ pdftotext не найден: сверка с PDF пропущена, проверены только фрагменты")
    for e in errors:
        print("✗", e)
    n_img = sum(f.pdf is None for f in FACTS)
    print(f"\n{'✓' if not errors else '✗'} значений: {len(FACTS)} (по картинке: {n_img}), "
          f"запрещённых строк: {len(FORBIDDEN)}, расхождений: {len(errors)}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
