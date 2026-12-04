"""
Сборка базы знаний из PDF.

    python -m scripts.build_kb                # PDF → knowledge/pages/*.md → knowledge/chunks.jsonl
    python -m scripts.build_kb --chunks-only  # только пересобрать chunks.jsonl из (исправленных) .md
    python -m scripts.build_kb --only pardus-u_manual

После этого на сервере нужно пересчитать эмбеддинги:
    python -m scripts.build_index      (затем рестарт сервисов или /reindex в Telegram)
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pardus.chunking import chunk_document  # noqa: E402
from pardus.ingest import (  # noqa: E402
    apply_redactions,
    check_tools,
    extract_document,
    load_manifest,
    load_redactions,
    read_pages_md,
    write_pages_md,
)
from pardus.textio import utf8_stdio  # noqa: E402


def docs_to_extract(docs, force: bool = False):
    """Документы, которые извлекаются из PDF заново: вычитанные вручную (edited) — только с --force."""
    return [d for d in docs if force or not d.edited]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chunks-only", action="store_true", help="не трогать PDF, взять готовые knowledge/pages/*.md")
    ap.add_argument("--only", help="id документа из sources.yaml")
    ap.add_argument("--force", action="store_true",
                    help="перезаписать из PDF и документы с edited: true (ручная вычитка будет потеряна)")
    args = ap.parse_args()
    utf8_stdio()

    docs = load_manifest(ROOT / "sources.yaml")
    if args.only:
        docs = [d for d in docs if d.id == args.only]
    pages_dir = ROOT / "knowledge" / "pages"

    redactions = load_redactions(ROOT / "sources.yaml")
    if not args.chunks_only:
        for doc in docs:
            if doc not in docs_to_extract(docs, args.force):
                print(f"· {doc.id}: вычитан вручную (edited: true) — из PDF не пересобираю, нужен --force")
        docs = docs_to_extract(docs, args.force)
        check_tools(need_ocr=any(d.ocr and d.extract == "tesseract" for d in docs))
        for doc in docs:
            how = f" (скан, {doc.extract})" if doc.ocr else ""
            print(f"→ {doc.id}: извлечение текста{how}…", flush=True)
            pages = extract_document(doc, ROOT / "sources", ROOT / "build" / "ocr", redactions)
            write_pages_md(doc, pages, pages_dir)

    all_docs = load_manifest(ROOT / "sources.yaml")
    chunks = []
    for doc in all_docs:
        md = pages_dir / f"{doc.id}.md"
        if not md.exists():
            print(f"⚠ нет {md.relative_to(ROOT)} — пропускаю")
            continue
        # вычёркивание и здесь: .md могли поправить руками после извлечения
        pages = {n: apply_redactions(t, redactions) for n, t in read_pages_md(md).items()}
        chunks.extend(chunk_document(doc, pages))

    out = ROOT / "knowledge" / "chunks.jsonl"
    with out.open("w", encoding="utf-8") as f:
        for c in chunks:
            f.write(json.dumps(c.to_dict(), ensure_ascii=False) + "\n")

    per_doc = Counter(c.doc_id for c in chunks)
    print(f"\n✓ {len(chunks)} фрагментов → {out.relative_to(ROOT)}")
    for doc_id, n in per_doc.items():
        print(f"   {doc_id:22s} {n}")


if __name__ == "__main__":
    main()
