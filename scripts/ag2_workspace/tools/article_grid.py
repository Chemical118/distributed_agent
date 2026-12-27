#!/usr/bin/env python3
"""Cache one selected JATS/HTML table with explicit cell spans expanded.

Use this for approved aggregate tables. The grid lives in its own versioned
paper_reader entry. Existing article extracts remain byte-for-byte unchanged.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import tempfile

from lxml import etree
if __package__:
    from . import paper_reader as reader
else:
    import paper_reader as reader

MAX_COLUMNS = 2048
MAX_CELLS = 2_000_000
MAX_CHARS = 64 << 20


def span(cell, key, left):
    value = cell.get(key, "1").strip()
    if key == "rowspan" and value == "0":
        return left
    if not re.fullmatch("[0-9]{1,6}", value) or not int(value):
        raise ValueError("Invalid table span")
    return int(value)


def grid(table):
    """Keep blanks, repeat explicit merged values and reject ambiguous layouts."""
    if table.xpath(".//table"):
        raise ValueError("Nested tables require direct review.")
    rows = []
    counts = []
    copies = nchars = widest = 0
    # Spans stop at the boundary of the table row group.
    sections = table.xpath("./thead|./tbody|./tfoot")
    if sections and table.xpath("./tr"):
        raise ValueError("Mixed row group formats")
    for block in sections or [table]:
        raw = block.xpath("./tr")
        if not raw:
            continue
        if len(rows) + len(raw) > 100000:
            raise ValueError("Too many rows")
        cells = [{} for _ in raw]
        for i, tr in enumerate(raw):
            j = 0
            for c in tr.xpath("./td|./th"):
                while j in cells[i]:
                    j += 1
                nr = span(c, "rowspan", len(raw) - i)
                nc = span(c, "colspan", len(raw) - i)
                if nr > len(raw) - i or j + nc > MAX_COLUMNS:
                    raise ValueError("Cell extends outside a row group or width limit")
                value = " ".join("".join(c.itertext()).split())
                copies += nr * nc
                nchars += nr * nc * len(value)
                if copies > MAX_CELLS or nchars > MAX_CHARS:
                    raise ValueError("Expanded table is too large.")
                for k in range(i, i + nr):
                    for col in range(j, j + nc):
                        if col in cells[k]:
                            raise ValueError("Overlapping cell spans")
                        cells[k][col] = value
                j += nc
            if cells[i]:
                widest = max(widest, max(cells[i]) + 1)
        rows.extend(cells)
        counts.append((block.tag, len(raw)))
    if not rows or not widest or widest * len(rows) > MAX_CELLS:
        raise ValueError("Empty or oversized table")
    return [[row.get(i, "") for i in range(widest)] for row in rows], counts


def selected(path, fmt, ordinal):
    parser = (etree.HTMLParser(no_network=True) if fmt == "html" else
              etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
    doc = etree.parse(str(path), parser)
    for e in doc.iter():
        if isinstance(e.tag, str):
            e.tag = e.tag.rsplit("}", 1)[-1].lower()
    for el in doc.xpath("//script|//style|//nav|//noscript|//template"):
        el.getparent().remove(el)
    scope = (doc.xpath("//body") or [doc.getroot()])[0]
    if fmt == "html" and scope.xpath(".//article"):
        scope = scope.xpath(".//article")[0]
    all_tables = scope.xpath(".//table-wrap|.//table[not(ancestor::table-wrap)]")
    if not 1 <= ordinal <= len(all_tables):
        raise ValueError("Unknown table ordinal")
    block = all_tables[ordinal - 1]
    name = " ".join(reader.plain(t) for t in block.xpath("./label|./caption"))
    choices = [block] if block.tag == "table" else block.xpath(".//table")
    if len(choices) != 1:
        raise ValueError("Table absent or ambiguous")
    rows, sections = grid(choices[0])
    return name or f"Table {ordinal}", rows, sections


def index(path, ordinal, root=None):
    if type(ordinal) is not int or not 1 <= ordinal <= 100000:
        raise ValueError("Expected a positive table ordinal")
    path = Path(path).resolve(strict=True)
    fmt = reader.kind(path)
    if fmt not in ("jats", "html"):
        raise ValueError("Use uncompressed JATS or HTML for explicit cell spans")
    start = path.stat()
    digest = reader.sha(path)
    folder = reader.roots(root)
    key = f"{digest}-{fmt}gridv1{ordinal}"
    dest = folder / key
    tag = f"table-{ordinal}"
    with reader.exclusive(folder, key):
        if dest.is_symlink():
            raise ValueError("Unexpected symlink")
        if dest.is_dir():
            meta = reader.info(key, root, verify=True)
            if set(meta["parts"]) != {tag} or meta.get("source_sha256") != digest:
                raise ValueError("Wrong source or selection")
            return meta, True
        name, rows, groups = selected(path, fmt, ordinal)
        meta = dict(key=key, version=reader.VERSION, source_sha256=digest,
                    format=fmt, source_size=start.st_size, row_groups=groups,
                    layout="span-v1")
        tmp = Path(tempfile.mkdtemp(prefix=".grid-", dir=folder))
        try:
            w = reader.Writer(tmp, meta)
            with w.stream(tag, name[:140], rows=len(rows), columns=len(rows[0])) as h:
                h.write(" ".join(name.split()) + "\n")
                for j, row in enumerate(rows, 1):
                    h.write(str(j) + "\t" + "\t".join(row) + "\n")
            now = path.stat()
            if (start.st_ino, start.st_mtime_ns, start.st_size) != (
                    now.st_ino, now.st_mtime_ns, now.st_size):
                raise ValueError("Source changed during extraction.")
            (tmp / "index.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.rename(dest)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp)
    return reader.info(key, root, verify=True), False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--table", required=True, type=int)
    parser.add_argument("--root", type=Path)
    opt = parser.parse_args()
    entry, hit = index(opt.source, opt.table, opt.root)
    part = f"table-{opt.table}"
    print(json.dumps(dict(key=entry["key"], part=part, cache_hit=hit,
                          rows=entry["parts"][part]["rows"],
                          columns=entry["parts"][part]["columns"])))
