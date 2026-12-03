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
    check_tools,
    extract_document,
    load_manifest,
    read_pages_md,
    write_pages_md,
)
from pardus.textio import utf8_stdio  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chunks-only", action="store_true", help="не трогать PDF, взять готовые knowledge/pages/*.md")
    ap.add_argument("--only", help="id документа из sources.yaml")
    args = ap.parse_args()
    utf8_stdio()

    docs = load_manifest(ROOT / "sources.yaml")
    if args.only:
        docs = [d for d in docs if d.id == args.only]
    pages_dir = ROOT / "knowledge" / "pages"

    if not args.chunks_only:
        check_tools(need_ocr=any(d.ocr for d in docs))
        for doc in docs:
            print(f"→ {doc.id}: извлечение текста{' (OCR)' if doc.ocr else ''}…", flush=True)
            pages = extract_document(doc, ROOT / "sources", ROOT / "build" / "ocr")
            write_pages_md(doc, pages, pages_dir)

    all_docs = load_manifest(ROOT / "sources.yaml")
    chunks = []
    for doc in all_docs:
        md = pages_dir / f"{doc.id}.md"
        if not md.exists():
            print(f"⚠ нет {md.relative_to(ROOT)} — пропускаю")
            continue
        chunks.extend(chunk_document(doc, read_pages_md(md)))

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
