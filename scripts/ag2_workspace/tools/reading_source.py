"""Read-only, digest-checked input and exact section citations for read_ranges."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re

if __package__:
    from . import paper_reader as reader
else:
    import paper_reader as reader


PROSE = ("body", "abstract", "discussion", "conclusion", "resources", "captions")
PART = r"[a-z]+(?:-[1-9][0-9]*)?"
TABLE = r"(?:sheet|table)-[1-9][0-9]*"


def fingerprint(*values):
    return hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def cache_root(cache):
    root = cache or os.environ.get("PAPER_READER_CACHE") or reader.DEFAULT
    return Path(root).expanduser().resolve()


def _checked_lines(path, entry):
    """Exhaust before displaying anything. Check the same bytes used for output."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for raw in stream:
            digest.update(raw)
            yield raw.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8")
    if digest.hexdigest() != entry["sha256"]:
        raise ValueError("Source digest mismatch. Discard this request.")


def aliases(prose, markers):
    """Match exact unique lines across views, retaining ambiguous occurrences.

    A blank separator is an alias only when both its neighbors agree too.
    Equal captions for two figures must never merge with one another.
    """
    positions = defaultdict(dict)
    for part, lines in prose.items():
        for n, line in enumerate(lines, 1):
            if part == "body" and n in markers:
                continue
            key = line
            if not line.strip():
                if n == 1 or n == len(lines) or not lines[n - 2].strip() or not lines[n].strip():
                    continue
                key = (lines[n - 2], line, lines[n])
            by_part = positions[key]
            by_part[part] = 0 if part in by_part else n
    result = {}
    for by_part in positions.values():
        refs = tuple((part, n) for part, n in by_part.items() if n)
        if len(refs) > 1:
            for ref in refs:
                result[ref] = refs
    return result


class Document:
    """One immutable version, addressed by a cache key or a local text path."""

    def __init__(self, source, cache, expected=None):
        self.plain = Path(source).suffix.lower() in (".txt", ".md")
        self.prose = {}
        self.aliases = {}
        self.markers = []
        if self.plain:
            path = Path(source).expanduser().resolve(strict=True)
            if not path.is_file():
                raise ValueError("Expected a regular text file")
            self.folder = path.parent
            self.fmt = "text"
            digest = reader.sha(path)
            self.parts = {"body": {"file": path.name, "sha256": digest}}
            # Equal files at different locations can be distinct approved sheets.
            self.version = fingerprint("text-v1", str(path), digest)
            if expected is not None and expected != digest:
                raise ValueError("Text does not match the supplied SHA-256")
            return

        if expected is not None:
            raise ValueError("--sha256 is for plain text. Supply a cache key for extracts.")
        reader.check_key(source)
        root = cache_root(cache)
        version = root / reader.VERSION
        self.folder = version / source
        index = self.folder / "index.json"
        # reader.info normally calls roots(), which can create a cache on a miss.
        if (not index.is_file() or index.is_symlink() or self.folder.is_symlink()
                or version.is_symlink()):
            raise ValueError("Expected an existing local cache entry")
        meta = reader.info(source, root)
        self.parts = meta["parts"]
        self.fmt = meta["format"]
        if meta["source_sha256"] != source[:64] or any(
            not re.fullmatch(PART, part) or entry["file"] != part + ".txt"
            for part, entry in self.parts.items()
        ):
            raise ValueError("Invalid cache source or part identity")
        self.version = fingerprint("cache-v1", meta)
        self.page_count = meta.get("page_count")
        self.low_text_pages = meta.get("low_text_pages", [])

    def select(self, requested):
        """Order body before aliases. Never open unrelated sheets to map prose."""
        if not re.fullmatch(PART, requested):
            raise ValueError("Invalid part name")
        prose = [p for p in PROSE if p in self.parts]
        if requested == "all":
            parts = prose + [p for p in self.parts if p not in prose]
        elif requested == "prose":
            parts = prose
        elif requested in self.parts:
            parts = [requested]
        else:
            return []
        # Single-part text files and numbered sheets can be streamed.
        need_map = len(prose) > 1 or self.fmt == "pdf"
        if need_map and not self.prose and any(p in prose for p in parts):
            for part in prose:
                self.prose[part] = list(self.lines(part))
            if self.fmt == "pdf":
                for n, line in enumerate(self.prose["body"], 1):
                    if re.fullmatch(r"\[\[page [0-9]+\]\]", line):
                        if line != f"[[page {len(self.markers) + 1}]]":
                            raise ValueError("Inconsistent PDF page markers")
                        self.markers.append(n)
                if (not self.markers or self.markers[0] != 1
                        or len(self.markers) != self.page_count):
                    raise ValueError("Missing PDF page markers")
            if len(prose) > 1:
                self.aliases = aliases(self.prose, set(self.markers))
        return parts

    def row_offset(self, part):
        """Translate a 1-based extract line to the original sheet/table row."""
        if not re.fullmatch(TABLE, part) or "rows" not in self.parts[part]:
            raise ValueError("Select a numbered table or sheet for rows")
        caption = self.fmt in ("jats", "html")
        return self.parts[part].get("first_row", 1) - 1 - int(caption)

    def lines(self, part):
        if part in self.prose:
            yield from self.prose[part]
            return
        entry = self.parts[part]
        source = _checked_lines(self.folder / entry["file"], entry)
        if not re.fullmatch(TABLE, part):
            yield from source
            return
        offset = self.row_offset(part)
        count = 0
        for n, line in enumerate(source, 1):
            if n > 1 or self.fmt not in ("jats", "html"):
                if not line.startswith(str(n + offset) + "\t"):
                    raise ValueError("Inconsistent sheet or table row numbering")
                count += 1
            yield line
        if count != entry["rows"]:
            raise ValueError("Inconsistent row count")

    def page_bounds(self, page):
        start = self.markers[page - 1]
        end = self.markers[page] - 1 if page < len(self.markers) else len(self.prose["body"])
        return start, end

    def record(self, part, n, line):
        ref = (part, n)
        result = {"at": f"{part}:{n}", "text": line}
        refs = self.aliases.get(ref, (ref,))
        if len(refs) > 1:
            result["also"] = [f"{p}:{i}" for p, i in refs if (p, i) != ref]
        if self.markers:
            for p, i in refs:
                if p == "body":
                    result["page"] = bisect_right(self.markers, i)
        if re.fullmatch(TABLE, part):
            if n == 1 and self.fmt in ("jats", "html"):
                result["caption"] = True
            else:
                result["row"] = n + self.row_offset(part)
        return result
