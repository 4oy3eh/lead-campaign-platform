"""Site-document cleaning for retrieval: drop navigation fragments, Impressum, JSON-LD.

    python clean_docs.py          (writes docs_clean.json next to inputs.json)

The crawl's HOME / LEISTUNGEN / UEBER sections are mostly menu items joined by
" | " and " / ". A fragment is kept when it has at least MIN_WORDS words;
TITLE, META and H1-H3 are kept whole; IMPRESSUM and JSONLD are dropped.

Historical: needs the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
MIN_WORDS = 6
KEEP_WHOLE = ("TITLE", "META", "H1-H3")
DROP = ("IMPRESSUM", "JSONLD")
SECTION = re.compile(r"^([A-Z][A-Z0-9-]{2,}):\s?", re.M)


def clean(text: str) -> str:
    """The document with menu fragments, Impressum and JSON-LD removed.

    Args:
        text: An assembled crawl document (``NAME: content`` sections).

    Returns:
        The cleaned document in the same section format.
    """
    marks = list(SECTION.finditer(text))
    out = []
    for i, mark in enumerate(marks):
        name = mark.group(1)
        body = text[mark.end():marks[i + 1].start() if i + 1 < len(marks) else len(text)]
        if name in DROP:
            continue
        if name not in KEEP_WHOLE:
            parts = re.split(r"\s(?:\\?\||/)\s", body)
            body = " ".join(p.strip() for p in parts if len(p.split()) >= MIN_WORDS)
        body = re.sub(r"\s+", " ", body).strip()
        if body:
            out.append(f"{name}: {body}")
    return "\n".join(out) if out else text


def main() -> None:
    """Write docs_clean.json: key -> cleaned text, and print the size change."""
    inputs = json.loads((HERE / "inputs.json").read_text("utf-8"))
    cleaned = {d["key"]: clean(d["text"]) for d in inputs["docs"]}
    before = sum(len(d["text"]) for d in inputs["docs"])
    after = sum(len(t) for t in cleaned.values())
    (HERE / "docs_clean.json").write_text(json.dumps(cleaned, ensure_ascii=False), "utf-8")
    print(f"{len(cleaned)} documents, characters {before:,} -> {after:,} ({after / before:.0%})")


if __name__ == "__main__":
    main()
