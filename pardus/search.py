"""
Гибридный поиск: BM25 (точные слова и числа) + эмбеддинги (смысл),
объединённые через Reciprocal Rank Fusion, с фильтром по аппарату.

База маленькая (сотни фрагментов), поэтому векторная БД не нужна:
эмбеддинги лежат в data/index/embeddings.npy и целиком помещаются в память.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import numpy as np

from .chunking import Chunk
from .devices import BOTH, COMMON, PARDUS_R, PARDUS_U, allowed_devices

Embedder = Callable[[Sequence[str]], np.ndarray]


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
    r"\bток\b|\bма\b|миллиампер": "анодный ток мА",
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
    q = _DEVICE_MENTION_RE.sub(" ", question)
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


@dataclass
class Hit:
    chunk: Chunk
    score: float


class SearchIndex:
    def __init__(self, chunks: List[Chunk], embeddings: Optional[np.ndarray] = None,
                 embedder: Optional[Embedder] = None, version: str = "bm25-only"):
        self.chunks = chunks
        self.version = version
        self.bm25 = BM25([tokenize(embedding_text(c)) for c in chunks])
        self.embedder = embedder
        self.emb = None
        if embeddings is not None:
            norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
            self.emb = embeddings / np.clip(norms, 1e-9, None)

    # ---- сборка / загрузка ----

    @classmethod
    def build(cls, chunks: List[Chunk], embedder: Embedder, model: str, index_dir: Path,
              batch: int = 64) -> "SearchIndex":
        texts = [embedding_text(c) for c in chunks]
        vecs = [embedder(texts[i: i + batch]) for i in range(0, len(texts), batch)]
        emb = np.vstack(vecs).astype(np.float32)
        version = chunks_fingerprint(chunks, model)
        index_dir.mkdir(parents=True, exist_ok=True)
        np.save(index_dir / "embeddings.npy", emb)
        (index_dir / "meta.json").write_text(
            json.dumps({"version": version, "model": model, "ids": [c.id for c in chunks]}, ensure_ascii=False),
            encoding="utf-8",
        )
        return cls(chunks, emb, embedder, version)

    @classmethod
    def load(cls, chunks: List[Chunk], embedder: Optional[Embedder], model: str, index_dir: Path) -> "SearchIndex":
        """Загрузить эмбеддинги, если они соответствуют текущим фрагментам; иначе — только BM25."""
        meta_path = index_dir / "meta.json"
        if embedder and meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("version") == chunks_fingerprint(chunks, model):
                emb = np.load(index_dir / "embeddings.npy")
                return cls(chunks, emb, embedder, meta["version"])
        return cls(chunks, None, None, "bm25-only")

    @property
    def is_stale(self) -> bool:
        return self.emb is None

    # ---- поиск ----

    def _ranked(self, query: str, mask: np.ndarray) -> List[int]:
        rrf: Dict[int, float] = defaultdict(float)
        k = 60
        bm = self.bm25.scores(tokenize(prepare_query(query)))
        bm[~mask] = -1
        for rank, i in enumerate(np.argsort(-bm)[:40]):
            if bm[i] > 0:
                rrf[int(i)] += 1 / (k + rank)
        if self.emb is not None and self.embedder is not None:
            q = self.embedder([query])[0]
            q = q / max(np.linalg.norm(q), 1e-9)
            sim = self.emb @ q
            sim[~mask] = -1
            for rank, i in enumerate(np.argsort(-sim)[:40]):
                rrf[int(i)] += 1 / (k + rank)
        return sorted(rrf, key=lambda i: -rrf[i])

    def search(self, query: str, device: str, top_k: int = 6, include_common: bool = True) -> List[Hit]:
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
                for h in self.search(query, d, top_k, include_common=include_common):
                    if h.chunk.id not in seen:
                        seen.add(h.chunk.id)
                        hits.append(h)
            return hits

        allowed = allowed_devices(device)
        if not include_common and device != COMMON:
            allowed = allowed - {COMMON}
        mask = np.array([c.device in allowed for c in self.chunks])
        order = self._ranked(query, mask)[:top_k]
        return [Hit(self.chunks[i], 0.0) for i in order]
