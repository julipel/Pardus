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
from typing import Dict, List, Optional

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


def load_manifest(path: Path) -> List[SourceDoc]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [SourceDoc(**d) for d in data["documents"]]


# ── Извлечение текста ─────────────────────────────────────────────────────────

def _page_count(pdf: Path) -> int:
    out = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, check=True).stdout
    m = re.search(r"^Pages:\s+(\d+)", out, re.M)
    return int(m.group(1)) if m else 0


def _text_layer(pdf: Path, page: int) -> str:
    return subprocess.run(
        ["pdftotext", "-layout", "-f", str(page), "-l", str(page), str(pdf), "-"],
        capture_output=True, text=True,
    ).stdout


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

_PAGE_NUM_RE = re.compile(r"^\s*[-–—]?\s*\d{1,3}\s*[-–—]?\s*$")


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
    return {l for l, c in counter.items() if c >= limit and len(l) < 120}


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


def clean_pages(raw: Dict[int, str], ocr: bool = False) -> Dict[int, str]:
    pages = {n: [_norm_line(l) for l in t.splitlines()] for n, t in raw.items()}
    boiler = _repeated_lines(pages)
    result: Dict[int, str] = {}
    for n, lines in pages.items():
        kept: List[str] = []
        for l in lines:
            if l in boiler or _PAGE_NUM_RE.match(l):
                kept.append("")
                continue
            kept.append(l)
        text = "\n".join(kept)
        text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)          # переносы «из-\nделие»
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        result[n] = fix_ocr(text) if ocr else text
    return result


# ── Запись ────────────────────────────────────────────────────────────────────

def extract_document(doc: SourceDoc, sources_dir: Path, ocr_cache: Path) -> Dict[int, str]:
    pdf = sources_dir / doc.file
    total = _page_count(pdf)
    raw: Dict[int, str] = {}
    for n in page_numbers(doc, total):
        raw[n] = _ocr_page(pdf, n, ocr_cache / doc.id) if doc.ocr else _text_layer(pdf, n)
    return clean_pages(raw, ocr=doc.ocr)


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
    missing = [t for t in ("pdftotext", "pdftoppm", "pdfinfo") if not shutil.which(t)]
    if need_ocr and not shutil.which("tesseract"):
        missing.append("tesseract")
    if missing:
        raise SystemExit(
            "Не найдены утилиты: " + ", ".join(missing)
            + ". Установите poppler-utils и tesseract-ocr (+ tesseract-ocr-rus)."
        )
