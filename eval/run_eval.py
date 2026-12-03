"""
Проверка качества на контрольных вопросах (eval/questions.yaml).

    python -m eval.run_eval              # маршрутизация + поиск, без API
    python -m eval.run_eval --hybrid     # поиск с эмбеддингами (нужен ключ и data/index)
    python -m eval.run_eval --llm        # плюс ответы модели (нужен ключ)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pardus.assistant import Assistant, format_plain  # noqa: E402
from pardus.config import get_settings  # noqa: E402
from pardus.devices import detect_device  # noqa: E402
from pardus.search import SearchIndex, load_chunks  # noqa: E402
from pardus.textio import utf8_stdio  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hybrid", action="store_true")
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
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
    assistant = Assistant(index, llm.chat if llm else (lambda m: ""), None, top_k=settings.top_k)

    items = yaml.safe_load((ROOT / "eval" / "questions.yaml").read_text(encoding="utf-8"))["questions"]
    route_ok = retr_ok = retr_total = ans_ok = ans_total = 0
    for it in items:
        q = it["q"]
        route = detect_device(q)
        r_ok = route.device == it.get("route")
        route_ok += r_ok
        line = [f"{'✓' if r_ok else '✗'} маршрут {route.device}"]

        if it.get("docs") and route.device:
            retr_total += 1
            hits = assistant.retrieve(q, route.device)
            found = {h.chunk.doc_id for h in hits}
            ok = bool(found & set(it["docs"])) and set(it.get("docs_all", [])) <= found
            retr_ok += ok
            line.append(f"{'✓' if ok else '✗'} поиск")
            if args.verbose or not ok:
                line.append("[" + ", ".join(f"{h.chunk.doc_id}:{h.chunk.page_start}" for h in hits) + "]")

        if args.llm and route.device and (it.get("facts") or it.get("forbidden")):
            ans_total += 1
            ans = assistant.answer(q)
            low = ans.text.lower()
            missing = [f for f in it.get("facts", []) if f.lower() not in low]
            bad = [f for f in it.get("forbidden", []) if f.lower() in low]
            ok = not missing and not bad
            ans_ok += ok
            line.append(f"{'✓' if ok else '✗'} ответ")
            if missing:
                line.append(f"нет: {missing}")
            if bad:
                line.append(f"лишнее: {bad}")
            if args.verbose or not ok:
                line.append("\n" + format_plain(ans) + "\n")

        print(f"{q}\n   " + "  ".join(line))

    n = len(items)
    print(f"\nМаршрутизация: {route_ok}/{n}")
    print(f"Поиск:         {retr_ok}/{retr_total}")
    if args.llm:
        print(f"Ответы:        {ans_ok}/{ans_total}")
    return 0 if route_ok == n and retr_ok == retr_total and ans_ok == ans_total else 1


if __name__ == "__main__":
    raise SystemExit(main())
