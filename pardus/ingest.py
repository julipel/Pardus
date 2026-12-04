"""
Шаг 1 конвейера: PDF → постраничный текст.

Для каждого документа из sources.yaml создаётся knowledge/pages/<id>.md
с маркерами страниц:

    <!-- page 12 -->
    текст страницы...

Эти файлы — «чистовик» базы знаний: их можно читать и править руками
(например, исправить ошибку OCR), после чего пересобрать фрагменты
командой `python -m scripts.build_kb --chunks-only`.

Внешние утилиты (нужны только для этого шага, не на сервере):
  - pdftotext / pdftoppm (пакет poppler-utils)
  - tesseract с языками rus и eng (для документов с ocr: true)
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

PAGE_MARK = "<!-- page {n} -->"
PAGE_MARK_RE = re.compile(r"^<!-- page (\d+) -->$", re.M)


@dataclass
class SourceDoc:
    id: str
    file: str
    device: str
    doc_type: str
    title: str
    headings: str = "none"
    ocr: bool = False
    pages: Optional[List[int]] = None
    skip: List[int] = field(default_factory=list)
    numbered_caps_level1: bool = True
    # откуда брать текст скана (ocr: true): tesseract — распознать заново,
    # embedded — встроенный текстовый слой PDF (FineReader), если он точнее
    extract: str = "tesseract"
    # .md вычитан вручную по картинкам страниц: build_kb не перезаписывает его из PDF без --force
    edited: bool = False

    def __post_init__(self) -> None:
        if self.pages is not None and len(self.pages) != 2:
            raise ValueError(f"{self.id}: pages — это диапазон [первая, последняя], а не список")
        if self.extract not in ("tesseract", "embedded"):
            raise ValueError(f"{self.id}: extract должен быть tesseract или embedded")


def load_manifest(path: Path) -> List[SourceDoc]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [SourceDoc(**d) for d in data["documents"]]


# ── Вычёркивание (решение владельца: личный телефон и т.п. не попадает в базу) ──

Redactions = List[Tuple["re.Pattern[str]", str]]


def load_redactions(path: Path) -> Redactions:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [(re.compile(r["pattern"]), r.get("replace", "")) for r in data.get("redact") or []]


def apply_redactions(text: str, rules: Redactions) -> str:
    for rx, repl in rules:
        text = rx.sub(repl, text)
    return text


# ── Извлечение текста ─────────────────────────────────────────────────────────

def _page_count(pdf: Path) -> int:
    if shutil.which("pdfinfo"):
        out = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, check=True).stdout
        m = re.search(r"^Pages:\s+(\d+)", out, re.M)
        if m:
            return int(m.group(1))
    # pdfinfo есть не везде (Git Bash): pdftotext завершает каждую страницу символом \f
    out = subprocess.run(
        ["pdftotext", "-enc", "UTF-8", str(pdf), "-"], capture_output=True, check=True,
    ).stdout.decode("utf-8", "replace")
    return out.count("\f")


def _text_layer(pdf: Path, page: int) -> str:
    # без -enc UTF-8 pdftotext под Windows/MinGW теряет кириллицу
    return subprocess.run(
        ["pdftotext", "-enc", "UTF-8", "-layout", "-f", str(page), "-l", str(page), str(pdf), "-"],
        capture_output=True, check=True,
    ).stdout.decode("utf-8", "replace")


def _ocr_page(pdf: Path, page: int, cache_dir: Path) -> str:
    cached = cache_dir / f"{page:03d}.txt"
    if cached.exists():
        return cached.read_text(encoding="utf-8")
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        prefix = Path(tmp) / "p"
        subprocess.run(
            ["pdftoppm", "-r", "300", "-gray", "-png", "-f", str(page), "-l", str(page), str(pdf), str(prefix)],
            check=True,
        )
        img = next(Path(tmp).glob("p*.png"))
        subprocess.run(
            ["tesseract", str(img), str(cached.with_suffix("")), "-l", "rus+eng", "--psm", "3"],
            check=True, capture_output=True,
        )
    return cached.read_text(encoding="utf-8")


def page_numbers(doc: SourceDoc, total: int) -> List[int]:
    first, last = (doc.pages or [1, total])
    return [p for p in range(first, min(last, total) + 1) if p not in set(doc.skip)]


# ── Очистка ───────────────────────────────────────────────────────────────────

_PAGE_NUM_RE = re.compile(r"^\s*[-–—]?\s*(\d{1,3})\s*[-–—]?\s*$")
EDGE_LINES = 2        # номер страницы ищем только среди первых и последних непустых строк


def _edge_numbers(n: int, lines: List[str]) -> List[Tuple[int, int]]:
    """Строки-числа у края страницы: (индекс строки, «напечатанный номер − номер страницы PDF»)."""
    filled = [i for i, l in enumerate(lines) if l]
    out = []
    for i in dict.fromkeys(filled[:EDGE_LINES] + filled[-EDGE_LINES:]):
        m = _PAGE_NUM_RE.match(lines[i])
        if m:
            out.append((i, int(m.group(1)) - n))
    return out


def _page_offset(pages: Dict[int, List[str]]) -> Optional[int]:
    """Смещение нумерации документа — самое частое среди строк-чисел у края страниц."""
    counter: Counter = Counter(off for n, lines in pages.items() for _, off in _edge_numbers(n, lines))
    if not counter:
        return None
    off, cnt = counter.most_common(1)[0]
    return off if cnt >= max(2, len(pages) // 4) else None


def _norm_line(line: str) -> str:
    line = line.replace("­", "").replace(" ", " ").replace("\f", "")
    line = re.sub(r"[ \t]+", " ", line).strip()
    return line


def _repeated_lines(pages: Dict[int, List[str]]) -> set:
    """Колонтитулы: строки, повторяющиеся на большой доле страниц."""
    if len(pages) < 4:
        return set()
    counter: Counter = Counter()
    for lines in pages.values():
        counter.update({l for l in lines if l})
    limit = max(3, int(len(pages) * 0.3))
    # строка без букв («1», «2,5») — значение таблицы, а не колонтитул, даже если повторяется
    return {l for l, c in counter.items() if c >= limit and len(l) < 120 and re.search(r"[^\W\d_]", l)}


# Типичные ошибки OCR (латиница, распознанная кириллицей) в документах Futuraytec
OCR_FIXES = [
    (re.compile(r"\b[РP][иu][*б]?[иu]?[гr][еe][\\/]?[МM][еe][мw]\b"), "FutureView"),
    (re.compile(r"[ОOЭСCГ0][!lI1][СC][ОO0][МM]"), "DICOM"),
    (re.compile(r"\bРАС\$"), "PACS"),
]


# Колонтитулы сканов: распознаются каждый раз чуть по-разному, поэтому — по шаблону
OCR_HEADER_RE = re.compile(r"^.{0,12}(FutureView\s*)?Руководство по эксплуатации\s*,\s*вер[.,]\s*3\.4[\d.]*.*$", re.M)


def fix_ocr(text: str) -> str:
    text = OCR_HEADER_RE.sub("", text)
    for rx, repl in OCR_FIXES:
        text = rx.sub(repl, text)
    return text


# Перенос слова — строчная буква с обеих сторон: «из-\nделие» → «изделие».
# Дефис в номере или названии («Г004-\n00110», «26.60.11-\n114», «Пардус-\nР»)
# сохраняется, убирается только перевод строки.
_HYPHEN_WORD_RE = re.compile(r"([а-яёa-z])-\n([а-яёa-z])")
_HYPHEN_CODE_RE = re.compile(r"(\w)-\n(\w)")


def join_hyphens(text: str) -> str:
    text = _HYPHEN_WORD_RE.sub(r"\1\2", text)
    return _HYPHEN_CODE_RE.sub(r"\1-\2", text)


def clean_pages(raw: Dict[int, str], ocr: bool = False) -> Dict[int, str]:
    pages = {n: [_norm_line(l) for l in t.splitlines()] for n, t in raw.items()}
    boiler = _repeated_lines(pages)
    offset = _page_offset(pages)
    result: Dict[int, str] = {}
    for n, lines in pages.items():
        # номер страницы удаляется, только если стоит у края и согласуется с нумерацией
        # документа; одиночные числа в таблицах («1» шт., номер строки) остаются
        page_num = {i for i, off in _edge_numbers(n, lines) if offset is not None and off == offset}
        kept = ["" if (l in boiler or i in page_num) else l for i, l in enumerate(lines)]
        text = join_hyphens("\n".join(kept))
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        result[n] = fix_ocr(text) if ocr else text
    return result


# ── Запись ────────────────────────────────────────────────────────────────────

def extract_document(
    doc: SourceDoc, sources_dir: Path, ocr_cache: Path, redactions: Optional[Redactions] = None,
) -> Dict[int, str]:
    pdf = sources_dir / doc.file
    total = _page_count(pdf)
    raw: Dict[int, str] = {}
    tesseract = doc.ocr and doc.extract == "tesseract"
    for n in page_numbers(doc, total):
        raw[n] = _ocr_page(pdf, n, ocr_cache / doc.id) if tesseract else _text_layer(pdf, n)
    pages = clean_pages(raw, ocr=doc.ocr)
    return {n: apply_redactions(t, redactions or []) for n, t in pages.items()}


def write_pages_md(doc: SourceDoc, pages: Dict[int, str], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    header = (
        f"<!-- doc: {doc.id} | device: {doc.device} | type: {doc.doc_type} -->\n"
        f"# {doc.title}\n\n"
    )
    body = "\n\n".join(f"{PAGE_MARK.format(n=n)}\n{t}" for n, t in sorted(pages.items()))
    path = out_dir / f"{doc.id}.md"
    path.write_text(header + body + "\n", encoding="utf-8")
    return path


def read_pages_md(path: Path) -> Dict[int, str]:
    text = path.read_text(encoding="utf-8")
    parts = PAGE_MARK_RE.split(text)
    # parts = [header, n1, text1, n2, text2, ...]
    return {int(parts[i]): parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}


def check_tools(need_ocr: bool) -> None:
    missing = [t for t in ("pdftotext",) if not shutil.which(t)]
    if need_ocr:
        missing += [t for t in ("pdftoppm", "tesseract") if not shutil.which(t)]
    if missing:
        raise SystemExit(
            "Не найдены утилиты: " + ", ".join(missing)
            + ". Установите poppler-utils и tesseract-ocr (+ tesseract-ocr-rus)."
        )
