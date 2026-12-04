"""
Гибридный поиск: BM25 (точные слова и числа) + эмбеддинги (смысл),
объединённые через Reciprocal Rank Fusion, с фильтром по аппарату.

База маленькая (сотни фрагментов), поэтому векторная БД не нужна:
эмбеддинги лежат в data/index/index.npz и целиком помещаются в память.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .chunking import Chunk
from .devices import BOTH, COMMON, PARDUS_R, PARDUS_U, allowed_devices

Embedder = Callable[[Sequence[str]], np.ndarray]
log = logging.getLogger("pardus.search")


# ── Токенизация для BM25 ──────────────────────────────────────────────────────

_TOKEN_RE = re.compile(r"[a-zа-я]+|\d+(?:[.,]\d+)?", re.I)
_STOP = set(
    "и в во на с со по к ко о об от до из за для не ни а но или же ли бы то это этот эта эти "
    "как что какой какая какие каков сколько где когда при через под над у есть быть the of and "
    "мне можно нужно ли ваш ваша".split()
)
_SUFFIXES = sorted(
    "ями ами ого его ому ему ыми ими ая яя ое ее ые ие ый ий ой ей ую юю ам ям ах ях ом ем ов ев "
    "ию ия ья ье ьи ы и а я о е у ю ь".split(),
    key=len, reverse=True,
)


def _stem(word: str) -> str:
    if len(word) <= 4 or not re.match(r"[а-я]", word):
        return word
    for suf in _SUFFIXES:
        if word.endswith(suf) and len(word) - len(suf) >= 4:
            word = word[: -len(suf)]
            break
    return word[:7]


def tokenize(text: str) -> List[str]:
    text = text.lower().replace("ё", "е")
    out = []
    for t in _TOKEN_RE.findall(text):
        if t[0].isdigit():
            out.append(t.replace(",", "."))
        elif t not in _STOP and len(t) > 1:
            out.append(_stem(t))
    return out


# Разговорные слова → термины документации (только для BM25; эмбеддинги понимают и так)
_SYNONYMS = {
    r"\bвес(ит|ят|а)?\b|\bтяжел": "масса",
    r"размер": "габаритные размеры",
    r"дезинф|продезинф|протир|чист|мыть": "очистка дезинфекция",
    r"заряд|батаре|аккум": "аккумуляторная батарея зарядка",
    r"напряжен|\bкв\b|киловольт": "анодное напряжение кВ",
    r"\bток\b(?!\s+(потреблени|утечк))|\bма\b|миллиампер": "анодный ток мА",
    r"потреблени|потребля": "электрические характеристики вход",
    r"разрешени\w* (у |of )?(детектор|изображени|снимк)|пиксел": "разрешение изображения пикселей шаг пикселя",
    r"дет(ей|и|ск)|ребен|педиатр": "педиатрия дети фильтр",
    r"\bру\b|регистрац|удостоверен": "регистрационное удостоверение регистрационный номер",
    r"гаранти": "гарантийный срок гарантия",
    r"ошибк|не работает|не включ|сломал|неисправ": "возможные неисправности",
    r"срок служб|сколько прослужит": "срок службы",
    r"хранить|хранени|транспорт|перевоз": "правила хранения транспортирования",
    r"комплект|что входит|в комплекте": "комплектность",
    r"показан|противопоказ|для чего|назначени": "назначение показания противопоказания",
    r"снимк|экспозиц|съемк": "режим съемки параметры съемки",
}
_DEVICE_MENTION_RE = re.compile(r"(пардус\w*|pardus)[\s\-–—«»\"]*[рpruуy]?\b|аппарат\w*", re.I)


def prepare_query(question: str) -> str:
    """Убрать название аппарата (фильтр по нему уже есть) и добавить термины документации."""
    q = _DEVICE_MENTION_RE.sub(" ", question.replace("ё", "е").replace("Ё", "Е"))   # «тяжёлый» → «тяжел»
    extra = [terms for rx, terms in _SYNONYMS.items() if re.search(rx, q, re.I)]
    return " ".join([q] + extra)


class BM25:
    def __init__(self, docs: List[List[str]], k1: float = 1.4, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tf = [Counter(d) for d in docs]
        self.len = np.array([len(d) for d in docs], dtype=float)
        self.avg = float(self.len.mean()) if len(docs) else 0.0
        df = Counter(t for d in docs for t in set(d))
        n = len(docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def scores(self, query: List[str]) -> np.ndarray:
        s = np.zeros(len(self.tf))
        for t in set(query):
            idf = self.idf.get(t)
            if not idf:
                continue
            for i, tf in enumerate(self.tf):
                f = tf.get(t)
                if f:
                    s[i] += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.len[i] / self.avg))
        return s


# ── Индекс ────────────────────────────────────────────────────────────────────

def load_chunks(path: Path) -> List[Chunk]:
    with path.open(encoding="utf-8") as f:
        return [Chunk(**json.loads(line)) for line in f if line.strip()]


def embedding_text(c: Chunk) -> str:
    return f"{c.header()}\n{c.text}"


def chunks_fingerprint(chunks: List[Chunk], model: str) -> str:
    h = hashlib.sha256(model.encode())
    for c in chunks:
        h.update(embedding_text(c).encode())
    return h.hexdigest()[:16]


def is_detector_section(c: Chunk) -> bool:
    """Раздел текстового РЭ аппарата о детекторе (характеристики, батарея, маркировка, неисправности).
    Детектор у обоих аппаратов один и тот же, поэтому такие разделы годятся и для вопросов «про детектор»:
    в них цифры набраны текстом, а не распознаны со скана (№6)."""
    return c.device in (PARDUS_R, PARDUS_U) and c.doc_type == "manual" and not c.ocr         and "детектор" in c.section.lower()


@dataclass
class Hit:
    chunk: Chunk
    score: float


INDEX_FILE = "index.npz"


def _replace(src: Path, dst: Path, attempts: int = 50) -> None:
    """os.replace атомарен. В Windows он отказывает, пока dst открыт читателем, — тогда короткие повторы."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if os.name != "nt" or i == attempts - 1:
                raise
            time.sleep(0.02)


def _read_index(path: Path, attempts: int = 50) -> Tuple[dict, np.ndarray]:
    """Прочитать index.npz. В Windows файл на мгновение недоступен (PermissionError), пока писатель
    подменяет его через os.replace, — тогда короткие повторы, как в _replace (Н5). На Linux такого нет."""
    for i in range(attempts):
        try:
            with np.load(path, allow_pickle=False) as z:
                return json.loads(str(z["meta"])), z["emb"]
        except PermissionError:
            if os.name != "nt" or i == attempts - 1:
                raise
            time.sleep(0.02)
    raise AssertionError("unreachable")


class SearchIndex:
    """
    BM25 всегда; эмбеддинги — если в index_dir лежит индекс, собранный для этих же фрагментов
    и этой же модели. Индекс собирает только scripts.build_index (build + save);
    сервисы его только загружают (load) и без него работают на BM25.
    """

    def __init__(self, chunks: List[Chunk], embeddings: Optional[np.ndarray] = None,
                 embedder: Optional[Embedder] = None, version: Optional[str] = None,
                 status: str = "bm25-only", model: str = ""):
        self.chunks = chunks
        # Версия участвует в ключе кеша ответов, поэтому и в режиме BM25 зависит от фрагментов.
        self.version = version or "bm25-" + chunks_fingerprint(chunks, "")
        self.status = status
        self.model = model
        self.bm25 = BM25([tokenize(embedding_text(c)) for c in chunks])
        self.embedder = embedder
        self.emb = None
        if embeddings is not None:
            norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
            self.emb = embeddings / np.clip(norms, 1e-9, None)

    # ---- сборка / сохранение / загрузка ----

    @classmethod
    def build(cls, chunks: List[Chunk], embedder: Embedder, model: str, batch: int = 64) -> "SearchIndex":
        texts = [embedding_text(c) for c in chunks]
        vecs = [embedder(texts[i: i + batch]) for i in range(0, len(texts), batch)]
        emb = np.vstack(vecs).astype(np.float32)
        if emb.shape[0] != len(chunks) or not np.isfinite(emb).all():
            raise ValueError(f"эмбеддинги: {emb.shape[0]} строк на {len(chunks)} фрагментов или NaN/inf")
        return cls(chunks, emb, embedder, chunks_fingerprint(chunks, model), "ok", model)

    def save(self, index_dir: Path) -> Path:
        """Атомарно: всё в одном файле, пишется во временный и подменяется через os.replace."""
        if self.emb is None:
            raise ValueError("нечего сохранять: индекс без эмбеддингов")
        raw = self.emb.astype(np.float32)
        meta = {"version": self.version, "ids": [c.id for c in self.chunks], "dim": int(raw.shape[1])}
        index_dir.mkdir(parents=True, exist_ok=True)
        target = index_dir / INDEX_FILE
        tmp = index_dir / f".{INDEX_FILE}.{os.getpid()}.tmp"
        try:
            with open(tmp, "wb") as f:
                np.savez(f, emb=raw, meta=np.array(json.dumps(meta, ensure_ascii=False)))
                f.flush()
                os.fsync(f.fileno())
            _replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink()
        return target

    @classmethod
    def load(cls, chunks: List[Chunk], embedder: Optional[Embedder], model: str, index_dir: Path) -> "SearchIndex":
        """Загрузить эмбеддинги, если они в точности соответствуют фрагментам и модели; иначе — только BM25."""
        path = index_dir / INDEX_FILE
        if embedder is None:
            return cls(chunks, status="bm25-only: нет клиента эмбеддингов")
        if not path.exists():
            return cls(chunks, status=f"bm25-only: нет файла {path}")
        try:
            meta, emb = _read_index(path)
        except Exception as e:  # noqa: BLE001 — битый/обрезанный файл
            return cls(chunks, status=f"bm25-only: не читается {path.name}: {type(e).__name__}")
        expected = chunks_fingerprint(chunks, model)
        if meta.get("version") != expected:
            return cls(chunks, status="bm25-only: индекс устарел (фрагменты или модель изменились)")
        consistent = (meta.get("ids") == [c.id for c in chunks] and emb.ndim == 2
                      and emb.shape[0] == len(chunks) and emb.shape[1] == meta.get("dim")
                      and bool(np.isfinite(emb).all()))
        if not consistent:
            return cls(chunks, status="bm25-only: индекс не согласован с фрагментами")
        return cls(chunks, emb, embedder, expected, "ok", model)

    @property
    def is_stale(self) -> bool:
        return self.emb is None

    # ---- поиск ----

    def embed_query(self, query: str) -> Tuple[Optional[np.ndarray], Optional[str]]:
        """Вектор вопроса (один раз на запрос). (None, причина) — если векторный поиск недоступен."""
        if self.emb is None or self.embedder is None:
            return None, None
        if not re.search(r"\w", query):
            return None, None
        try:
            q = np.asarray(self.embedder([query])[0], dtype=np.float32)
        except Exception as e:  # noqa: BLE001 — сеть, квота, таймаут
            reason = getattr(e, "code", None) or type(e).__name__
            log.warning("Эмбеддинг вопроса не получен (%s) — поиск только BM25", reason)
            return None, f"эмбеддинг вопроса: {reason}"
        if q.shape != (self.emb.shape[1],) or not np.isfinite(q).all():
            log.warning("Эмбеддинг вопроса неверной формы %s — поиск только BM25", q.shape)
            return None, f"эмбеддинг вопроса: форма {q.shape}"
        return q / max(float(np.linalg.norm(q)), 1e-9), None

    def _ranked(self, query: str, mask: np.ndarray, qvec: Optional[np.ndarray]) -> List[int]:
        rrf: Dict[int, float] = defaultdict(float)
        k = 60
        bm = self.bm25.scores(tokenize(prepare_query(query)))
        bm[~mask] = -1
        for rank, i in enumerate(np.argsort(-bm)[:40]):
            if bm[i] > 0:
                rrf[int(i)] += 1 / (k + rank)
        if qvec is not None and self.emb is not None:
            sim = self.emb @ qvec
            allowed = np.flatnonzero(mask)
            for rank, i in enumerate(allowed[np.argsort(-sim[allowed])][:40]):
                rrf[int(i)] += 1 / (k + rank)
        return sorted(rrf, key=lambda i: -rrf[i])

    def search(self, query: str, device: str, top_k: int = 6, include_common: bool = True,
               qvec: Optional[np.ndarray] = None) -> List[Hit]:
        """
        device = pardus-r / pardus-u / common: фрагменты этого аппарата + общие.
        device = both: отдельно лучшие по каждому аппарату (чтобы один не вытеснил другой);
        общие документы (детектор, ПО) одинаковы для обоих, поэтому при сравнении
        берутся только если вопрос касается их.
        """
        if device == BOTH:
            hits: List[Hit] = []
            seen = set()
            for d in (PARDUS_R, PARDUS_U):
                for h in self.search(query, d, top_k, include_common=include_common, qvec=qvec):
                    if h.chunk.id not in seen:
                        seen.add(h.chunk.id)
                        hits.append(h)
            return hits

        allowed = allowed_devices(device)
        if not include_common and device != COMMON:
            allowed = allowed - {COMMON}
        mask = np.array([c.device in allowed or (device == COMMON and is_detector_section(c)) for c in self.chunks])
        order = self._ranked(query, mask, qvec)[:top_k]
        return [Hit(self.chunks[i], 0.0) for i in order]
