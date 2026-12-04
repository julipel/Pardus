"""
Проверка качества на контрольных вопросах.

    python -m eval.run_eval              # маршрутизация, сценарии сессии, поиск — без API
    python -m eval.run_eval --hybrid     # поиск с эмбеддингами (нужен ключ и data/index)
    python -m eval.run_eval --llm        # плюс ответы модели (нужен ключ)

Файлы: eval/questions.yaml (основные) и eval/questions_review.yaml (трудные вопросы ревью).
Формат вопроса:
    q          — текст;  session — аппарат сессии до вопроса (по умолчанию нет)
    route      — ожидаемый маршрут (null — бот должен переспросить)
    docs       — хотя бы один из документов в найденных фрагментах;  docs_all — все из списка
    facts      — что должно быть в ответе модели. Строка («2,5 кг») или {device, value}:
                 значение должно стоять в части ответа про этот аппарат (для сравнений)
    context    — что должно быть в тексте найденных фрагментов (по умолчанию — facts с цифрами)
    forbidden  — чего не должно быть в ответе (цифры другого аппарата)
    refusal    — true: ответ должен быть отказом «в документации нет» без источников
Числа сравниваются с границами («55» не находится в «0,55», «10» — в «105»), без учёта пробела между
числом и единицей, вида тире и десятичного разделителя.
Сценарии (dialogs): шаги {q, route} и {button}. Сессия меняется так же, как в боте и виджете.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pardus.assistant import NO_ANSWER_HINTS, Assistant, format_plain  # noqa: E402
from pardus.config import get_settings  # noqa: E402
from pardus.devices import (_NAME_LETTER_RE, _confident, _letter_device,  # noqa: E402
                            COMMON, allowed_devices, normalize_text)
from pardus.search import SearchIndex, is_detector_section, load_chunks  # noqa: E402
from pardus.textio import utf8_stdio  # noqa: E402

FILES = ("questions.yaml", "questions_review.yaml")


# ── сравнение фактов ──────────────────────────────────────────────────────────

def norm(text: str) -> str:
    t = normalize_text(text).lower()
    t = re.sub(r"(?<=\d)\.(?=\d)", ",", t)            # 2.5 → 2,5
    t = re.sub(r"(?<=\d)\s*-\s*(?=\d)", "-", t)       # 55 - 65 → 55-65
    return re.sub(r"\s+", " ", t)


def fact_re(fact: str) -> re.Pattern:
    f = norm(fact).strip()
    body = r"\s*".join(re.escape(part) for part in f.split(" "))
    pre = r"(?<![\d,])" if f[:1].isdigit() else ""
    post = r"(?!\d|,\d)" if f[-1:].isdigit() else ""     # «4 час» — основа слова: «4 часа» подходит
    return re.compile(pre + body + post)


def has_fact(text: str, fact: str) -> bool:
    return bool(fact_re(fact).search(norm(text)))


def device_segments(text: str) -> List[Tuple[str, str]]:
    """Ответ, разрезанный по упоминаниям аппаратов: [(аппарат, текст после упоминания до следующего)]."""
    t = normalize_text(text)
    marks = [(m.start(), _letter_device(m.group("letter"))) for m in _NAME_LETTER_RE.finditer(t) if _confident(m, t)]
    return [(dev, t[pos: marks[i + 1][0] if i + 1 < len(marks) else len(t)]) for i, (pos, dev) in enumerate(marks)]


def fact_ok(text: str, fact) -> bool:
    if isinstance(fact, str):
        return has_fact(text, fact)
    return any(dev == fact["device"] and has_fact(seg, fact["value"]) for dev, seg in device_segments(text))


def fact_label(fact) -> str:
    return fact if isinstance(fact, str) else f"{fact['device']}: {fact['value']}"


def context_facts(it: dict) -> list:
    if "context" in it:
        return it["context"] or []
    return [f for f in it.get("facts", []) if re.search(r"\d", fact_label(f))]


def context_ok(hits, fact) -> bool:
    if isinstance(fact, str):
        return any(has_fact(h.chunk.text, fact) for h in hits)
    return any(h.chunk.device == fact["device"] and has_fact(h.chunk.text, fact["value"]) for h in hits)


def source_ok(route: str, source) -> bool:
    """Источник ответа — документ аппарата вопроса или общий (для детектора — и разделы РЭ о детекторе)."""
    if source.device in allowed_devices(route):
        return True
    return route == COMMON and "детектор" in source.section.lower()


# ── прогон ────────────────────────────────────────────────────────────────────

class Totals:
    def __init__(self):
        self.n = {k: [0, 0] for k in ("route", "retr", "ans", "dialog")}

    def add(self, kind: str, ok: bool) -> bool:
        self.n[kind][0] += ok
        self.n[kind][1] += 1
        return ok

    def ok(self) -> bool:
        return all(a == b for a, b in self.n.values())

    def report(self, title: str, llm: bool) -> str:
        names = {"route": "Маршрутизация", "dialog": "Сценарии", "retr": "Поиск", "ans": "Ответы"}
        rows = [f"{names[k]:14} {a}/{b}" for k, (a, b) in self.n.items() if b and (k != "ans" or llm)]
        return f"{title}\n  " + "\n  ".join(rows)


def run_question(it: dict, assistant: Assistant, tot: Totals, args) -> str:
    q, session = it["q"], it.get("session")
    route = assistant.resolve_route(q, session)
    line = [f"{'✓' if tot.add('route', route.device == it.get('route')) else '✗'} маршрут {route.device}"]
    device = route.device

    if device and (it.get("docs") or context_facts(it)):
        hits = assistant.retrieve(q, device)
        found = {h.chunk.doc_id for h in hits}
        problems = []
        if it.get("docs") and not found & set(it["docs"]):
            problems.append(f"нет документов {it['docs']}")
        if not set(it.get("docs_all", [])) <= found:
            problems.append(f"не все из {it['docs_all']}")
        missing = [fact_label(f) for f in context_facts(it) if not context_ok(hits, f)]
        if missing:
            problems.append(f"во фрагментах нет {missing}")
        ok = tot.add("retr", not problems)
        line.append(f"{'✓' if ok else '✗'} поиск" + (" — " + "; ".join(problems) if problems else ""))
        if args.verbose or not ok:
            line.append("[" + ", ".join(f"{h.chunk.id}" for h in hits) + "]")

    if args.llm and device and (it.get("facts") or it.get("forbidden") or it.get("refusal")):
        ans = assistant.answer(q, session_device=session)
        problems = []
        missing = [fact_label(f) for f in it.get("facts", []) if not fact_ok(ans.text, f)]
        if missing:
            problems.append(f"нет: {missing}")
        bad = [f for f in it.get("forbidden", []) if has_fact(ans.text, f)]
        if bad:
            problems.append(f"лишнее: {bad}")
        foreign = [s.label() for s in ans.sources if not source_ok(device, s)]
        if foreign:
            problems.append(f"чужие источники: {foreign}")
        if it.get("refusal"):
            if not any(h in ans.text.lower() for h in NO_ANSWER_HINTS) or ans.sources:
                problems.append("ожидался отказ без источников")
        if ans.error:
            problems.append(f"ошибка: {ans.error}")
        ok = tot.add("ans", not problems)
        line.append(f"{'✓' if ok else '✗'} ответ" + (" — " + "; ".join(problems) if problems else ""))
        if args.verbose or not ok:
            line.append("\n" + format_plain(ans) + "\n")

    sess = f" [сессия {session}]" if session else ""
    return f"{q}{sess}\n   " + "  ".join(line)


def run_dialog(d: dict, assistant: Assistant, tot: Totals) -> str:
    """Сессия как в боте: запоминается только route.remember; переспрос откладывает вопрос до кнопки."""
    session: Optional[str] = None
    pending: Optional[str] = None
    out, ok = [], True
    for step in d["steps"]:
        if "button" in step:
            if pending is None:
                session = step["button"]
                out.append(f"   кнопка {step['button']} → сессия {session}")
                continue
            route = assistant.resolve_route(pending, session, step["button"])
            shown, pending = f"кнопка {step['button']}", None
        else:
            route = assistant.resolve_route(step["q"], session)
            shown = step["q"]
            if route.needs_choice:
                pending = step["q"]
        if route.remember:
            session = route.device
        good = route.device == step.get("route", route.device)
        ok &= good
        out.append(f"   {'✓' if good else '✗'} {shown} → {route.device} (ожид. {step.get('route')}), сессия {session}")
    tot.add("dialog", ok)
    return f"{'✓' if ok else '✗'} сценарий: {d['name']}\n" + "\n".join(out)


def load(files: Iterable[str]) -> List[Tuple[str, dict]]:
    out = []
    for name in files:
        path = ROOT / "eval" / name
        if path.exists():
            out.append((name, yaml.safe_load(path.read_text(encoding="utf-8")) or {}))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hybrid", action="store_true")
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--file", action="append", help="только эти файлы из eval/ (по умолчанию — все)")
    args = ap.parse_args(argv)
    utf8_stdio()

    settings = get_settings()
    chunks = load_chunks(settings.chunks_path)
    llm = None
    if args.hybrid or args.llm:
        from pardus.llm import OpenAIClient
        llm = OpenAIClient(settings)
        index = SearchIndex.load(chunks, llm.embed, settings.embedding_model, settings.index_dir)
        if index.is_stale:
            print(f"⚠ {index.status} — запустите python -m scripts.build_index")
    else:
        index = SearchIndex(chunks)
    assistant = Assistant(index, llm.chat if llm else (lambda m: ""), None, top_k=settings.top_k,
                          model_name=settings.model_name)

    all_ok, reports = True, []
    for name, data in load(args.file or FILES):
        tot = Totals()
        print(f"\n══ {name} ══")
        for it in data.get("questions", []):
            print(run_question(it, assistant, tot, args))
        for d in data.get("dialogs", []):
            print(run_dialog(d, assistant, tot))
        reports.append(tot.report(name, args.llm))
        all_ok &= tot.ok()
    print("\n" + "\n".join(reports))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
