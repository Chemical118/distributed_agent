#!/usr/bin/env python3
"""Make read-only literature packets from a project's screened articles. Reuse the content cache for shared texts."""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import re
import tempfile
from pathlib import Path

from lxml import etree

if __package__:
    from . import paper_reader as reader
else:
    import paper_reader as reader


def table(p):
    with p.open(encoding="utf-8") as fp:
        return list(csv.DictReader(fp, delimiter="\t"))


def abstract_paths(papers, pmid, title):
    """Find a PubMed abstract by its screened source folder and legacy locations."""
    if not re.fullmatch("[0-9]+", pmid):
        raise ValueError("Invalid PMID")
    folder = title.get("folder") or ""
    if folder and not re.fullmatch("[A-Za-z0-9_-]+", folder):
        raise ValueError("Invalid abstract folder")
    for sub in dict.fromkeys(("", "reviews", folder)):
        p = papers / sub / (pmid + ".abstract.txt")
        if p.is_file() and p.resolve().is_relative_to(papers.resolve()):
            yield p


def put(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = text.encode("utf-8")
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(raw)
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            pass
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    if path.read_bytes() != raw:
        raise ValueError(
            "Existing packet differs. Preserve earlier readings with a new run label."
        )
    return hashlib.sha256(raw).hexdigest()


def choose_source(row, full, pmid):
    pmc = row.get("pmc", "")
    if re.fullmatch("PMC[0-9]+", pmc):
        matches = [
            p
            for p in full.parent.glob(pmc + ".*.xml")
            if p.name.split(".")[-2].isdigit()
        ]
        for p in sorted(
            matches, key=lambda p: int(p.name.split(".")[-2]), reverse=True
        ):
            if p.is_symlink():
                continue
            # Only use the exact screened article, including when a directory contains several articles.
            parser = etree.XMLParser(
                resolve_entities=False, no_network=True, load_dtd=False
            )
            tree = etree.parse(str(p), parser)
            ids = tree.xpath(
                "/*[local-name()='article']/*[local-name()='front']/*[local-name()='article-meta']/*[local-name()='article-id'][@pub-id-type='pmid']/text()"
            )
            if ids == [pmid]:
                return p
    return full


def field_text(meta, name, root):
    if not meta or name not in meta["parts"]:
        return ""
    return reader.part_path(meta["key"], name, root).read_text(encoding="utf-8").strip()


def make_packet(root, pmid, title, receipt, full, abstract):
    abstract = abstract.strip()
    source = (
        choose_source(title, full, pmid) if receipt["scope"] != "abstract" else None
    )
    meta = None
    if source:
        meta, _ = reader.index(source, root, verify=True)
    section = "discussion"
    s = field_text(meta, section, root)
    if not s:
        section = "conclusion"
        s = field_text(meta, section, root)
    if not s:
        section = "no_discussion_retrieved" if abstract else "citation_only"
    note = {
        "discussion": "Discussion (may include combined results)",
        "conclusion": "No separate Discussion retrieved. Conclusion or outlook only.",
        "no_discussion_retrieved": "No Discussion or conclusion retrieved. Abstract only.",
        "citation_only": "Citation only. Retrieve the source before attributing findings to this record.",
    }[section]
    h = (
        "PubMed "
        + pmid
        + " | "
        + title["year"]
        + " | "
        + title["journal"]
        + " | "
        + title["title"]
    )
    parts = [
        h,
        "Source scope: " + receipt["scope"],
        "Abstract\n" + abstract if abstract else "No abstract supplied.",
        note,
    ]
    if s:
        parts.append(s)
    return "\n\n".join(parts) + "\n", section, len(s), meta, source


def build(chapter, label="survey", root=None, overrides=None, max_chars=50000):
    """Return audit rows. Use an alternate label when additional papers become available."""
    if not re.fullmatch("[a-zA-Z0-9_]+", label) or max_chars <= 0:
        raise ValueError("Invalid packet label or length")
    chapter = Path(chapter).resolve()
    base = chapter.parent
    folders = base / "data" / "cache"
    src = chapter / "sources"
    papers = folders / chapter.name / "papers"
    scratch = folders / chapter.name / "briefs" / label
    titles = {r["pmid"]: r for r in table(src / "all_titles.tsv")}
    receipts = {r["pmid"]: r for r in table(src / "lit_bodies.tsv")}
    if overrides:
        for r in table(Path(overrides)):
            if r["pmid"] not in receipts:
                raise ValueError("Unscreened override")
            receipts[r["pmid"]] = r
    entries = table(src / "abstract_assignment.tsv")
    if len({x["pmid"] for x in entries}) != len(entries):
        raise ValueError("Input has duplicate article assignments")
    rows = []
    buckets = {}
    for a in entries:
        pmid = a["pmid"]
        if not pmid.isdigit() or not re.fullmatch("[a-zA-Z0-9_-]+", a["topic"]):
            raise ValueError("Malformed assignment")
        title = titles[pmid]
        r = receipts[pmid]
        candidates = abstract_paths(papers, pmid, title)
        ap = next(
            (k for k in candidates if reader.sha(k) == a["digest"]),
            None,
        )
        if ap is None:
            raise ValueError("Missing or mismatched abstract for " + pmid)
        full = base / r["path"]
        if (
            not full.resolve().is_relative_to(folders.resolve())
            or reader.sha(full) != r["sha"]
        ):
            raise ValueError("Unverified paper for " + pmid)
        packet, kind, n, meta, source = make_packet(
            root, pmid, title, r, full, ap.read_text(encoding="utf-8")
        )
        row = {
            "topic": a["topic"],
            "pmid": pmid,
            "access": r["scope"],
            "section": kind,
            "abstract_chars": len(ap.read_text(encoding="utf-8")),
            "section_chars": n,
            "artifact": meta["key"] if meta else "-",
            "source": str(source.relative_to(base)) if source else "-",
            "packet": "",
            "packet_sha": "",
        }
        rows.append(row)
        buckets.setdefault(a["topic"], []).append((row, packet))
    for task, articles in buckets.items():
        parts = [[]]
        count = 0
        for row, data in articles:
            if count + len(data) > max_chars and parts[-1]:
                count = 0
                parts.append([])
            parts[-1].append((row, data))
            count += len(data)
        for j, pairs in enumerate(parts, 1):
            p = scratch / (task + "_" + str(j).zfill(2) + ".txt")
            digest = put(p, "\n".join(v for _, v in pairs))
            for r, _ in pairs:
                r["packet"] = str(p.relative_to(base))
                r["packet_sha"] = digest
    return rows


def manifest(rows):
    from io import StringIO

    buf = StringIO()
    w = csv.DictWriter(
        buf, fieldnames=list(rows[0]), delimiter="\t", lineterminator="\n"
    )
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def main():
    from collections import Counter

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("chapter", type=Path)
    p.add_argument("--label", default="survey")
    p.add_argument("--cache")
    p.add_argument("--overrides", type=Path)
    p.add_argument("--max-chars", type=int, default=50000)
    args = p.parse_args()
    rows = build(args.chapter, args.label, args.cache, args.overrides, args.max_chars)
    out = args.chapter / "sources" / (args.label + "_packets.tsv")
    put(out, manifest(rows))
    print(out, len(rows), dict(Counter(v["section"] for v in rows)))


if __name__ == "__main__":
    os.umask(0o077)
    main()
