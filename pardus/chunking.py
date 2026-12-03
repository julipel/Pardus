"""
Шаг 2 конвейера: постраничный текст → разделы → фрагменты (chunks).

Каждый фрагмент знает, к какому аппарату, документу, разделу и страницам
он относится. Эти метаданные используются для фильтрации при поиске
и для ссылок на источник в ответе.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, List, Optional, Tuple

from .ingest import SourceDoc

MAX_CHARS = 1400      # целевой размер фрагмента
OVERLAP_LINES = 2     # сколько строк повторять в начале следующего фрагмента


@dataclass
class Chunk:
    id: str
    doc_id: str
    device: str
    doc_type: str
    doc_title: str
    section: str          # «3.1. Технические характеристики аппарата …» или «КОМПЛЕКТНОСТЬ»
    page_start: int
    page_end: int
    text: str
    ocr: bool = False      # текст получен распознаванием скана — возможны ошибки в цифрах

    def header(self) -> str:
        pages = f"стр. {self.page_start}" if self.page_start == self.page_end else f"стр. {self.page_start}–{self.page_end}"
        sec = f" · {self.section}" if self.section else ""
        return f"{self.doc_title}{sec} · {pages}"

    def to_dict(self) -> dict:
        return asdict(self)


# ── Заголовки ─────────────────────────────────────────────────────────────────

_NUM_HEADING_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,3})(\.?)\s+(\S.{1,140})$")
_CAPS_STOP = {"ВНИМАНИЕ", "ВНИМАНИЕ!", "ПРИМЕЧАНИЕ", "ОСТОРОЖНО", "ПРЕДУПРЕЖДЕНИЕ", "ДЛЯ ЗАМЕТОК"}


def _is_caps_heading(line: str) -> bool:
    s = line.strip()
    if len(s) < 6 or len(s) > 90 or s.endswith(("!", ":", ",")):
        return False
    letters = [c for c in s if c.isalpha()]
    if len(letters) < 5:
        return False
    cyr_upper = sum(1 for c in letters if c.isupper())
    if cyr_upper / len(letters) < 0.9:
        return False
    cyr = sum(1 for c in letters if "А" <= c.upper() <= "Я" or c in "Ёё")
    if cyr / len(letters) < 0.7:                # «MADE IN CHINA», «AC/DC ADAPTOR» — надписи, не заголовки
        return False
    if re.search(r"Т\.\s?Д\.?$|\s\w\.$", s):     # обрыв предложения «… И Т. Д»
        return False
    if s.strip(" .!") in _CAPS_STOP:
        return False
    if re.search(r"\d{2,}", s):              # «IEC 60601», коды — не заголовки
        return False
    return True


def _num_tuple(s: str) -> Tuple[int, ...]:
    return tuple(int(x) for x in s.split("."))


def _is_successor(prev: Tuple[int, ...], cur: Tuple[int, ...]) -> bool:
    """Номер cur может идти следующим после prev (3.1 → 3.2, 3.1.1, 4)."""
    if not prev:
        return cur in {(1,), (1, 1)} or len(cur) == 1 and cur[0] <= 2
    if cur == prev + (1,):
        return True
    for depth in range(len(prev), 0, -1):
        if len(cur) == depth and cur[:-1] == prev[: depth - 1] and cur[-1] == prev[depth - 1] + 1:
            return True
    return False


def _numbered_heading(line: str, prev: Tuple[int, ...], caps_level1: bool) -> Optional[Tuple[Tuple[int, ...], str]]:
    m = _NUM_HEADING_RE.match(line.strip())
    if not m:
        return None
    num, dot, title = _num_tuple(m.group(1)), m.group(2), m.group(3).strip()
    if not title[0].isupper() and not title[0] in "«\"":
        return None
    if title.endswith((";", ",")) or re.search(r"\s\d+\s*шт", title):
        return None
    if not _is_successor(prev, num):
        return None
    if len(title.split()) > 14:
        return None
    if len(num) == 1:
        if caps_level1 and not _is_caps_heading(title):
            return None
        # без капса заголовок 1-го уровня — короткий и с точкой после номера: «4. Настройка»
        if not caps_level1 and (not dot or len(title.split()) > 5):
            return None
    return num, f"{m.group(1)}. {title}"


# ── Разбиение на разделы ──────────────────────────────────────────────────────

@dataclass
class _Section:
    title: str
    lines: List[Tuple[int, str]]   # (page, line)


def split_sections(doc: SourceDoc, pages: Dict[int, str]) -> List[_Section]:
    sections: List[_Section] = [_Section(title="", lines=[])]
    prev_num: Tuple[int, ...] = ()
    stack: Dict[int, str] = {}     # уровень → заголовок, для пути «2. … › 2.3. …»
    pending_caps: Optional[str] = None

    items = [(page, line) for page in sorted(pages) for line in pages[page].splitlines()]
    skip_next = False
    for idx, (page, line) in enumerate(items):
        if skip_next:                       # вторая строка заголовка уже вошла в него
            skip_next = False
            continue
        s = line.strip()
        title: Optional[str] = None
        if doc.headings == "numbered":
            hit = _numbered_heading(s, prev_num, doc.numbered_caps_level1)
            if not hit and s.endswith(",") and idx + 1 < len(items):
                # заголовок перенесён на вторую строку: «4.2.1. Детектор … цифровой,» + «модель FRV1417W»
                nxt = items[idx + 1][1].strip()
                if nxt and not _NUM_HEADING_RE.match(nxt):
                    hit = _numbered_heading(f"{s} {nxt}", prev_num, doc.numbered_caps_level1)
                    skip_next = bool(hit)
            if hit:
                prev_num, own = hit
                level = len(prev_num)
                stack = {k: v for k, v in stack.items() if k < level}
                stack[level] = own
                title = " › ".join(stack[k] for k in sorted(stack))
            elif not prev_num and _is_caps_heading(s):
                title = s                       # «ВВЕДЕНИЕ», «КОМПЛЕКТНОСТЬ» до раздела 1
        elif doc.headings == "caps" and _is_caps_heading(s):
            # заголовок из двух строк капсом склеиваем
            cur = sections[-1]
            if cur.lines == [] and cur.title and pending_caps:
                cur.title = f"{cur.title} {s}"
                continue
            title = s

        if title:
            sections.append(_Section(title=title, lines=[]))
            pending_caps = title if doc.headings == "caps" else None
        else:
            if s:
                pending_caps = None
            sections[-1].lines.append((page, line))

    return [s for s in sections if any(l.strip() for _, l in s.lines)]


# ── Нарезка на фрагменты ──────────────────────────────────────────────────────

def _paragraph_blocks(lines: List[Tuple[int, str]]) -> List[List[Tuple[int, str]]]:
    blocks, cur = [], []
    for p, l in lines:
        if not l.strip():
            if cur:
                blocks.append(cur)
                cur = []
        else:
            cur.append((p, l))
    if cur:
        blocks.append(cur)
    return blocks


def _pack(blocks: List[List[Tuple[int, str]]], max_chars: int) -> Iterable[List[Tuple[int, str]]]:
    cur: List[Tuple[int, str]] = []
    size = 0
    for block in blocks:
        bsize = sum(len(l) + 1 for _, l in block)
        if cur and size + bsize > max_chars:
            yield cur
            tail = cur[-OVERLAP_LINES:] if OVERLAP_LINES else []
            cur, size = list(tail), sum(len(l) + 1 for _, l in tail)
        # очень длинный абзац режем по строкам
        if bsize > max_chars:
            for p, l in block:
                if cur and size + len(l) > max_chars:
                    yield cur
                    cur, size = [], 0
                cur.append((p, l))
                size += len(l) + 1
            cur.append((block[-1][0], ""))
            continue
        cur.extend(block + [(block[-1][0], "")])
        size += bsize
    if any(l.strip() for _, l in cur):
        yield cur


def chunk_document(doc: SourceDoc, pages: Dict[int, str], max_chars: int = MAX_CHARS) -> List[Chunk]:
    chunks: List[Chunk] = []
    for section in split_sections(doc, pages):
        for part in _pack(_paragraph_blocks(section.lines), max_chars):
            text = "\n".join(l for _, l in part).strip()
            text = re.sub(r"\n{2,}", "\n", text)
            if text and len(text) < 30 and section.title:
                # короткий раздел («ВОЗМОЖНЫЕ НЕЖЕЛАТЕЛЬНЫЕ ЯВЛЕНИЯ: Не обнаружено») — с заголовком он содержателен
                text = f"{section.title.split(' › ')[-1]}: {text}"
            if len(text) < 30:
                continue
            page_nums = [p for p, l in part if l.strip()]
            chunks.append(
                Chunk(
                    id=f"{doc.id}:{len(chunks):04d}",
                    doc_id=doc.id,
                    device=doc.device,
                    doc_type=doc.doc_type,
                    doc_title=doc.title,
                    section=section.title,
                    page_start=min(page_nums),
                    page_end=max(page_nums),
                    text=text,
                    ocr=doc.ocr,
                )
            )
    return chunks
