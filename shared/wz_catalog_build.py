"""Build ``data/wz2025/catalog.json`` from the official Destatis WZ 2025 export.

WZ 2025 ONLY. The Destatis bundle also ships *Gegenüberstellungen* (mapping
tables to the retired WZ 2008 and to the GP product classifications); those are
stripped from ``raw/`` on purpose and this builder refuses any input file whose
name does not start with the ``WZ_2025-`` prefix. WZ 2008 codes must never enter
the catalog — the two code lists overlap numerically but mean different things,
so a silent mix would be undetectable downstream.

Source
------
Klassifikationsserver of the Statistische Ämter des Bundes und der Länder:
``https://www.klassifikationsserver.de/klassService/thyme/variant/download/wz2025``
(``file=complete&type=csv``), snapshot ``2026-08-07``, stored in
``data/wz2025/raw/wz2025_destatis_2026-08-07.zip``.

Outputs
-------
``catalog.json``
    The five-level tree: 22 Abschnitte, 87 Abteilungen, 287 Gruppen,
    651 Klassen, 983 Unterklassen. One node is
    ``{code, level, parent, title, includes, also_includes, excludes}``.
``keywords.json``
    ``code → [Stichwort, …]`` (36k official search words, all on level 5).
    Kept in a separate file because only the embedding-index builder needs it —
    :mod:`shared.wz_taxonomy` stays cheap to import.

Usage:
    python -m shared.wz_catalog_build
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

WZ_VERSION = "WZ 2025"

# Every member of the raw archive must carry this prefix. Guards against a
# WZ 2008 / GP file being dropped into raw/ and parsed as if it were WZ 2025.
REQUIRED_MEMBER_PREFIX = "WZ_2025-"

# Expected node count per level — the published shape of WZ 2025. A mismatch
# means the upstream file changed (or is not WZ 2025 at all); the build fails
# loudly rather than emitting a plausible-looking wrong catalog.
EXPECTED_LEVEL_COUNTS = {1: 22, 2: 87, 3: 287, 4: 651, 5: 983}

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_RAW = _PROJECT_ROOT / "data" / "wz2025" / "raw"
_DEFAULT_OUT = _PROJECT_ROOT / "data" / "wz2025"

_WS_RE = re.compile(r"\s+")


def _clean(text: str) -> str:
    """Collapse the CSV's ragged whitespace into single spaces.

    The export flattens the printed layout, so list items arrive as runs of
    two to six spaces. Bullets and the ``- item`` structure are preserved —
    they carry meaning for the embedding text.

    Args:
        text: Raw cell value.

    Returns:
        Whitespace-normalised text, empty string for blank cells.
    """
    return _WS_RE.sub(" ", text).strip()


def _read_csv_member(archive: zipfile.ZipFile, needle: str) -> list[list[str]]:
    """Read one semicolon-separated member of the Destatis archive.

    Args:
        archive: Opened raw WZ 2025 zip.
        needle: Substring identifying the member (e.g. ``"Gliederung_mit"``).

    Returns:
        All rows of the member, including the licence preamble.

    Raises:
        ValueError: No member matches, or the match is not a WZ 2025 file.
    """
    matches = [n for n in archive.namelist() if needle in n]
    if not matches:
        raise ValueError(f"no member matching {needle!r} in {archive.filename}")
    member = matches[0]
    if not Path(member).name.startswith(REQUIRED_MEMBER_PREFIX):
        raise ValueError(
            f"refusing non-WZ-2025 member {member!r} — this builder parses "
            f"{WZ_VERSION} only"
        )
    text = archive.read(member).decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text), delimiter=";", quotechar='"'))


def _split_header(
    rows: list[list[str]], first_cell: str
) -> tuple[list[str], list[list[str]]]:
    """Skip the licence preamble and return ``(header, body)``.

    Args:
        rows: All rows of a Destatis CSV member.
        first_cell: Value the header row starts with (``"Schlüssel WZ 2025"``,
            ``"Stichwort"``).

    Returns:
        The header row and the non-empty rows following it.

    Raises:
        ValueError: The header row is absent.
    """
    for index, row in enumerate(rows):
        if row and row[0].strip() == first_cell:
            body = [r for r in rows[index + 1:] if r and r[0].strip()]
            return row, body
    raise ValueError(f"header row starting with {first_cell!r} not found")


def _parent_code(code: str, level: int, section: str | None) -> str | None:
    """Derive a node's parent from its own code.

    Levels 3–5 are strict prefixes of their parent (``01.11.0`` → ``01.11`` →
    ``01.1`` → ``01``). An Abteilung's parent is the Abschnitt letter, which is
    *not* encoded in the number — it comes from the section the row follows in
    the file, which is why callers pass ``section``.

    Args:
        code: WZ 2025 code of the node.
        level: 1 (Abschnitt) … 5 (Unterklasse).
        section: Code of the Abschnitt currently in scope.

    Returns:
        Parent code, or None for an Abschnitt.

    Raises:
        ValueError: An Abteilung appeared before any Abschnitt.
    """
    if level == 1:
        return None
    if level == 2:
        if section is None:
            raise ValueError(f"Abteilung {code} appears before any Abschnitt")
        return section
    return {3: code[:2], 4: code[:4], 5: code[:5]}[level]


def build_nodes(rows: list[list[str]]) -> list[dict[str, Any]]:
    """Turn the *Gliederung mit Erläuterung* rows into catalog nodes.

    Args:
        rows: Body rows of the Gliederung member (code, level, title, …).

    Returns:
        Nodes in document order, each
        ``{code, level, parent, title, includes, also_includes, excludes}``.

    Raises:
        ValueError: A code is duplicated or the level histogram does not match
            the published shape of WZ 2025.
    """
    nodes: list[dict[str, Any]] = []
    section: str | None = None
    seen: set[str] = set()

    for row in rows:
        code, level = row[0].strip(), int(row[1])
        if code in seen:
            raise ValueError(f"duplicate code {code!r} in source")
        seen.add(code)
        if level == 1:
            section = code
        nodes.append({
            "code": code,
            "level": level,
            "parent": _parent_code(code, level, section),
            "title": _clean(row[2]),
            # Columns: 8 Einschlüsse, 9 Umfasst ferner, 10 Ausschlüsse.
            # 4–7 (Kurz-/Mittel-/Langtitel, Allgemeine Bemerkungen) are empty
            # across all 2030 rows of this release and are not carried over.
            "includes": _clean(row[8]),
            "also_includes": _clean(row[9]),
            "excludes": _clean(row[10]),
        })

    _verify_shape(nodes)
    return nodes


def _verify_shape(nodes: list[dict[str, Any]]) -> None:
    """Fail the build unless the tree has the published WZ 2025 shape.

    Args:
        nodes: Parsed catalog nodes.

    Raises:
        ValueError: The per-level counts differ from :data:`EXPECTED_LEVEL_COUNTS`,
            or a node references a parent that was not parsed.
    """
    counts: dict[int, int] = defaultdict(int)
    for node in nodes:
        counts[node["level"]] += 1
    if dict(counts) != EXPECTED_LEVEL_COUNTS:
        raise ValueError(
            f"unexpected level counts {dict(sorted(counts.items()))} — "
            f"expected {EXPECTED_LEVEL_COUNTS} for {WZ_VERSION}"
        )
    known = {node["code"] for node in nodes}
    orphans = [n["code"] for n in nodes if n["parent"] and n["parent"] not in known]
    if orphans:
        raise ValueError(f"nodes with unknown parent: {orphans[:5]}")


def build_keywords(rows: list[list[str]]) -> dict[str, list[str]]:
    """Group the official Stichwörter by the code they point at.

    Args:
        rows: Body rows of the Stichwörter member (``Stichwort``, ``code``).

    Returns:
        ``code → sorted unique search words``.
    """
    grouped: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        word, code = _clean(row[0]), row[1].strip()
        if word and code:
            grouped[code].add(word)
    return {code: sorted(words) for code, words in sorted(grouped.items())}


def _write_json(path: Path, payload: Any) -> None:
    """Write UTF-8 JSON with stable formatting.

    Args:
        path: Destination file.
        payload: JSON-serialisable object.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1, sort_keys=False)
        handle.write("\n")


def build(raw_dir: Path, out_dir: Path) -> dict[str, int]:
    """Parse the raw archive and write catalog + keyword files.

    Args:
        raw_dir: Directory holding ``wz2025_destatis_*.zip``.
        out_dir: Directory receiving ``catalog.json`` and ``keywords.json``.

    Returns:
        Counters for the caller to print (``nodes``, ``leaves``, ``keywords``).

    Raises:
        FileNotFoundError: No WZ 2025 archive in ``raw_dir``.
    """
    archives = sorted(raw_dir.glob("wz2025_destatis_*.zip"))
    if not archives:
        raise FileNotFoundError(f"no wz2025_destatis_*.zip in {raw_dir}")
    archive_path = archives[-1]

    with zipfile.ZipFile(archive_path) as archive:
        _, gliederung = _split_header(
            _read_csv_member(archive, "Gliederung_mit"), "Schlüssel WZ 2025"
        )
        _, stichworte = _split_header(
            _read_csv_member(archive, "Stich"), "Stichwort"
        )

    nodes = build_nodes(gliederung)
    keywords = build_keywords(stichworte)

    _write_json(out_dir / "catalog.json", {
        "version": WZ_VERSION,
        "source": "klassifikationsserver.de — Statistische Ämter des Bundes "
                  "und der Länder",
        "snapshot": archive_path.stem.rsplit("_", 1)[-1],
        "archive": archive_path.name,
        "note": "Erläuterungstexte are the provisional release of 2025-07-03.",
        "nodes": nodes,
    })
    _write_json(out_dir / "keywords.json", {
        "version": WZ_VERSION,
        "archive": archive_path.name,
        "keywords": keywords,
    })

    return {
        "nodes": len(nodes),
        "leaves": sum(1 for n in nodes if n["level"] == 5),
        "keywords": sum(len(w) for w in keywords.values()),
    }


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--raw", type=Path, default=_DEFAULT_RAW,
                        help="directory holding the Destatis WZ 2025 archive")
    parser.add_argument("--out", type=Path, default=_DEFAULT_OUT,
                        help="directory for catalog.json / keywords.json")
    args = parser.parse_args()

    stats = build(args.raw, args.out)
    # ASCII only: the Windows console this build runs on is cp1252.
    print(f"{WZ_VERSION}: {stats['nodes']} nodes, {stats['leaves']} leaves, "
          f"{stats['keywords']} keywords -> {args.out}")


if __name__ == "__main__":
    main()
