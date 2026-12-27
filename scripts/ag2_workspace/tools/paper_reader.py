#!/usr/bin/env python3
"""Local literature cache. Only index the paper and attachments authorized for this project."""

from __future__ import annotations

import argparse
import contextlib
import csv
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unicodedata
import zipfile
from pathlib import Path

from lxml import etree

VERSION = "v1"
DEFAULT = Path(__file__).resolve().parents[1] / ".codex" / "literature-cache"
FORMATS = {
    "pdf",
    "xml",
    "nxml",
    "jats",
    "html",
    "htm",
    "xlsx",
    "xlsm",
    "xls",
    "xlsb",
    "csv",
    "tsv",
    "txt",
    "md",
    "docx",
}
CONCLUDES = re.compile(
    r"^(?:general |summary and )?(?:conclusion|concluding|concluding remarks|perspective|outlook|future direction|summary\b|final remark)",
    re.IGNORECASE,
)
NEXT = re.compile(
    r"^(?:materials and methods|methods?|experimental procedures|online methods|results?|limitations?|introduction|references|bibliography|supplement(?:al|ary)?|acknowledg|data (?:and code |and materials )?(?:availabilit|access)|code availability|declarations|author contributions|funding|conflicts? of interest|competing (?:interests|financial)|extended data|additional information|notes|resource availability|ethics statement|availability of data)\b",
    re.IGNORECASE,
)
MAX_MEMBER = 1024 * 1024 * 1024


def sha(p):
    with Path(p).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def roots(root=None):
    d = (
        Path(root or os.environ.get("PAPER_READER_CACHE") or DEFAULT)
        .expanduser()
        .resolve()
        / VERSION
    )
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if d.stat().st_mode & 0o077:
        raise PermissionError("Choose a private cache directory.")
    return d


@contextlib.contextmanager
def exclusive(directory, name):
    p = directory / ".locks"
    p.mkdir(exist_ok=True, mode=0o700)
    with (p / (name + ".lock")).open("a") as fp:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        yield


def normalized(s):
    return " ".join(unicodedata.normalize("NFKC", s).split())


def base_title(s):
    return (
        re.sub(
            r"^(?:(?:[0-9]+(?:\.[0-9]+)*|[IVXLCDM]+)[.): -]*\s+)",
            "",
            normalized(s),
            flags=re.IGNORECASE,
        )
        .strip(" .:–—")
        .casefold()
    )


def heading(s):
    t = base_title(s)
    if (
        re.match(r"^abstract(?:\s*[:.—-]|\s+[A-Z])", normalized(s), re.IGNORECASE)
        and len(t) > 24
    ):
        return "abstract"
    if len(t) > 106 or len(t.split()) > 15:
        return None
    if re.fullmatch(
        r"(?:(?:general|overall|further|extended) )?(?:results?\s*(?:&|and|/)\s*)?discussions?(?: with conclusions?| and .+)?",
        t,
    ) or re.fullmatch(r"findings?\s*(?:&|and|/)\s*discussion", t):
        return "discussion"
    if re.fullmatch(
        r"(?:appendix|appendices|main|methods?|materials and methods|references|literature cited|endnotes?|supplementary materials?)(?: [a-z\d])?",
        t,
    ):
        return "other"
    if t in {"abstract", "structured abstract", "abstract summary"}:
        return "abstract"
    if CONCLUDES.match(t) and not t.startswith("summary of "):
        return "conclusion"
    if re.fullmatch(
        r"(?:[-•]\s*conclusions?(?: and perspectives?)?|.+:\s*(?:outlook|future directions))",
        t,
    ):
        return "conclusion"
    if NEXT.match(t) or t.startswith(
        ("acknowledg", "data availabilit", "supplement", "supplemental")
    ):
        return "other"
    return None


class Writer:
    def __init__(self, directory, meta):
        self.root = directory
        self.meta = meta
        self.parts = meta["parts"] = {}

    @contextlib.contextmanager
    def stream(self, key, name, **extra):
        if not re.fullmatch(r"[a-z]+(?:-[0-9]+)?", key) or key in self.parts:
            raise ValueError("Invalid or duplicate part")
        out = self.root / (key + ".txt")
        with out.open("x", encoding="utf-8", newline="") as fp:
            yield fp
        self.parts[key] = dict(
            name=name, file=out.name, bytes=out.stat().st_size, sha256=sha(out), **extra
        )

    def put(self, key, name, text, **extra):
        if not text.strip():
            return
        with self.stream(key, name, **extra) as fp:
            fp.write(text.rstrip() + "\n")


def split_text(body, w):
    """Conservative heading detection for prose, with explicit limitations on PDFs."""
    lines = body.replace("\f", "\n").splitlines()
    entries = []
    for i, line in enumerate(lines):
        k = heading(line)
        if k:
            entries.append((i, k))
    for part in ("abstract", "discussion", "conclusion"):
        if part in w.parts:
            continue
        sections = []
        for j, (i, k) in enumerate(entries):
            if k != part:
                continue
            end = next((p for p, h in entries[j + 1 :] if h != part), len(lines))
            s = "\n".join(lines[i:end]).strip()
            label_chars = 8 if part == "abstract" else len(lines[i].strip())
            if len(s) > label_chars + 40 and (not sections or s not in sections[-1]):
                sections.append(s)
        w.put(
            part,
            part.title(),
            "\n\n".join(dict.fromkeys(sections)),
            method="heading heuristic",
        )


def plain(node):
    return normalized("".join(node.itertext()))


def paragraphs(sec):
    lines = []
    for e in sec.iter():
        if not isinstance(e.tag, str):
            continue
        if e.tag in {"title", "p", "h1", "h2", "h3", "h4", "h5", "h6", "disp-formula"}:
            if any(
                x.tag in {"table", "p", "disp-formula", "ref-list", "script", "style"}
                for x in e.iterancestors()
                if x is not sec
            ):
                continue
            s = plain(e)
            if s:
                lines.append(s)
    return "\n\n".join(lines) or plain(sec)


def parse_article(path, w, fmt):
    parser = (
        etree.HTMLParser(no_network=True, recover=True)
        if fmt == "html"
        else etree.XMLParser(
            resolve_entities=False,
            load_dtd=False,
            no_network=True,
            recover=False,
            huge_tree=False,
        )
    )
    doc = etree.parse(str(path), parser)
    for e in doc.iter():
        if isinstance(e.tag, str):
            e.tag = e.tag.rsplit("}", 1)[-1].lower()
    for e in doc.xpath("//script|//style|//nav|//noscript|//template"):
        e.getparent().remove(e)
    scope = (doc.xpath("//body") or [doc.getroot()])[0]
    if fmt == "html" and scope.xpath(".//article"):
        scope = scope.xpath(".//article")[0]
    resources = []
    for node in doc.xpath("//notes|//sec|//section|//custom-meta"):
        labels = node.xpath("./title|./h1|./h2|./h3|./meta-name")
        name = plain(labels[0]).casefold() if labels else ""
        purpose = " ".join(
            (node.get("sec-type", ""), node.get("notes-type", ""))
        ).casefold()
        if (
            (
                (
                    "data" in name
                    or "code" in name
                    or "software" in name
                    or "resource" in name
                )
                and any(
                    word in name
                    for word in ("availab", "access", "deposit", "shar", "source data")
                )
            )
            or "data-availability" in purpose
            or "code-availability" in purpose
        ):
            resources.append(paragraphs(node))
    w.put(
        "resources", "Data and code availability", "\n\n".join(dict.fromkeys(resources))
    )
    prior2 = w.root.parent / (w.meta["source_sha256"] + "-" + fmt + "2")
    if (prior2 / "index.json").exists():
        obj = info(prior2.name, w.root.parent.parent, verify=True)
        for k, v in obj["parts"].items():
            if k not in w.parts:
                os.link(prior2 / v["file"], w.root / v["file"])
                w.parts[k] = v
        w.meta["attachments"] = obj.get("attachments", [])
        return
    # Older article caches contain usable text, tables and captions. Only re-check section boundaries.
    prior = w.root.parent / (w.meta["source_sha256"] + "-" + fmt)
    upgrade = (prior / "index.json").exists()
    if upgrade:
        old = info(prior.name, w.root.parent.parent, verify=True)
        for k, v in old["parts"].items():
            if k not in {"abstract", "discussion", "conclusion", "resources"}:
                os.link(prior / v["file"], w.root / v["file"])
                w.parts[k] = v
        body = (
            (w.root / w.parts["body"]["file"]).read_text(encoding="utf-8")
            if "body" in w.parts
            else ""
        )
    else:
        body = paragraphs(scope)
        w.put("body", "Article body", body, method="structured paragraphs")
    dedicated = {"abstract": [], "discussion": [], "conclusion": []}
    if fmt == "jats":
        for e in doc.xpath("//article-meta/abstract"):
            dedicated["abstract"].append(paragraphs(e))
    nodes = scope.xpath(".//sec|.//section")
    for sec in nodes:
        heads = sec.xpath("./title|./h1|./h2|./h3|./h4|./h5")
        title = plain(heads[0]) if heads else ""
        kind = heading(title)
        # Some reviews use sec-type="discussion" for subsections inside Results.
        # The actual top-level Discussion (or explicit heading) takes precedence.
        top_level = not any(x.tag in {"sec", "section"} for x in sec.iterancestors())
        if top_level and sec.get("sec-type", "").lower() in (
            "discussion",
            "results-discussion",
            "results_and_discussion",
        ):
            kind = "discussion"
        if (
            top_level
            and sec.get("sec-type", "").lower() in ("conclusion", "conclusions")
            and kind is None
        ):
            kind = "conclusion"
        if kind in dedicated:
            value = paragraphs(sec)
            if len(value) > len(title) + 40 and not any(
                value in x for x in dedicated[kind]
            ):
                dedicated[kind].append(value)
    for k, lines in dedicated.items():
        w.put(
            k, k.title(), "\n\n".join(dict.fromkeys(lines)), method="structured section"
        )
    split_text(body, w)
    if upgrade:
        w.meta["attachments"] = old.get("attachments", [])
        return
    for i, e in enumerate(
        scope.xpath(".//table-wrap|.//table[not(ancestor::table-wrap)]"), 1
    ):
        name = " ".join(
            plain(t) for t in e.xpath("./label|./caption")
        ) or "Table " + str(i)
        tab = e.xpath(".//tr")
        with w.stream("table-" + str(i), name[:140], rows=len(tab)) as f:
            f.write(name + "\n")
            for j, tr in enumerate(tab, 1):
                f.write(
                    str(j)
                    + "\t"
                    + "\t".join(plain(c) for c in tr.xpath("./th|./td"))
                    + "\n"
                )
    figures = []
    for f in scope.xpath(".//fig|.//figure"):
        caption = " ".join(plain(n) for n in f.xpath("./label|./caption|./figcaption"))
        if caption:
            figures.append(caption)
    w.put("captions", "Figure captions only", "\n\n".join(figures))
    w.meta["attachments"] = []
    for e in doc.xpath("//supplementary-material|//supplement"):
        refs = e.xpath(".//@*[local-name()='href']") or e.xpath(
            "@*[local-name()='href']"
        )
        for ref in dict.fromkeys(refs):
            if re.fullmatch(r"[\w .()+,-]{1,205}", ref):
                w.meta["attachments"].append({"file": ref, "title": plain(e)[:190]})


def parse_pdf(path, w):
    # A new heading heuristic can reuse the already extracted PDF pages.
    for suffix in ("-pdf2", "-pdf"):
        legacy = w.root.parent / (w.meta["source_sha256"] + suffix)
        if not (legacy / "index.json").exists():
            continue
        old = info(legacy.name, w.root.parent.parent, verify=True)
        body = (legacy / old["parts"]["body"]["file"]).read_text(encoding="utf-8")
        w.put("body", "PDF with 1-based page markers", body)
        for key in ("low_text_pages", "page_count", "note"):
            w.meta[key] = old[key]
        split_text(re.sub(r"(?m)^\[\[page \d+\]\]$", "", body), w)
        return
    r = subprocess.run(
        ["pdftotext", "-enc", "UTF-8", "-eol", "unix", "-layout", str(path), "-"],
        capture_output=True,
        check=False,
        timeout=300,
    )
    if r.returncode:
        raise ValueError(
            "PDF extraction failed. Verify the file and its access rights."
        )
    raw = r.stdout.decode("utf-8", "replace")
    pages = raw.split("\f")
    if len(pages) > 1 and pages[-1] == "":
        pages.pop()
    w.meta["page_count"] = len(pages)
    w.meta["low_text_pages"] = [
        i for i, s in enumerate(pages, 1) if len(normalized(s)) < 60
    ]
    with w.stream("body", "PDF with 1-based page markers") as f:
        for j, page in enumerate(pages, 1):
            f.write(f"[[page {j}]]\n{page.rstrip()}\n")
    split_text(raw, w)
    w.meta["note"] = (
        "Layout extraction can scramble columns, tables and formulas. Inspect page images when it matters."
    )


def parse_docx(path, w):
    with zipfile.ZipFile(path) as z:
        x = z.getinfo("word/document.xml")
        if x.file_size > 128 * 1024**2:
            raise ValueError("Oversized document XML.")
        doc = etree.fromstring(
            z.read(x),
            etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True),
        )
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    body = "\n".join(
        "".join(p.xpath(".//w:t/text()", namespaces=ns))
        for p in doc.xpath("//w:p", namespaces=ns)
    )
    w.put("body", "Word document", body)
    split_text(body, w)
    for i, t in enumerate(doc.xpath("//w:tbl", namespaces=ns), 1):
        rows = t.xpath("./w:tr", namespaces=ns)
        with w.stream("table-" + str(i), "Word table " + str(i), rows=len(rows)) as f:
            for j, row in enumerate(rows, 1):
                f.write(
                    str(j)
                    + "\t"
                    + "\t".join(
                        normalized(" ".join(c.xpath(".//w:t/text()", namespaces=ns)))
                        for c in row.xpath("./w:tc", namespaces=ns)
                    )
                    + "\n"
                )


def field(value):
    if value is None:
        return ""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def write_rows(w, no, name, rows, start=1):
    key = "sheet-" + str(no)
    count = maxcols = 0
    with w.stream(
        key, str(name), row_number="1-based source row in the first field"
    ) as f:
        for i, row in enumerate(rows, start):
            count += 1
            maxcols = max(maxcols, len(row))
            f.write(str(i) + "\t" + "\t".join(field(c) for c in row) + "\n")
    w.parts[key].update(rows=count, max_columns=maxcols, first_row=start)


def workbook(path, w, fmt):
    if fmt in {"xlsx", "xlsm"}:
        import openpyxl

        book = openpyxl.load_workbook(
            path, read_only=True, data_only=True, keep_links=False
        )
        try:
            for i, s in enumerate(book.worksheets, 1):
                s.reset_dimensions()
                write_rows(w, i, s.title, s.iter_rows(values_only=True))
        finally:
            book.close()
    else:
        try:
            from python_calamine import CalamineWorkbook
        except ImportError as err:
            raise ValueError(
                "XLS and XLSB require python-calamine in the project environment"
            ) from err
        book = CalamineWorkbook.from_path(str(path))
        try:
            for i, name in enumerate(book.sheet_names, 1):
                sh = book.get_sheet_by_name(name)
                write_rows(w, i, name, sh.to_python(skip_empty_area=False))
        finally:
            if hasattr(book, "close"):
                book.close()
    w.meta["note"] = (
        "Only stored values are read. Formulas are not evaluated and can lack cached values. No macros or external links are run."
    )


def parse(path, w, fmt):
    if fmt == "pdf":
        parse_pdf(path, w)
    elif fmt in {"jats", "html"}:
        parse_article(path, w, fmt)
    elif fmt == "docx":
        parse_docx(path, w)
    elif fmt in {"xlsx", "xlsm", "xls", "xlsb"}:
        workbook(path, w, fmt)
    elif fmt.removesuffix(".gz") in {"csv", "tsv"}:
        opener = gzip.open if fmt.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8-sig", newline="") as f:
            csv.field_size_limit(max(csv.field_size_limit(), 4 * 1024 * 1024))
            write_rows(
                w,
                1,
                "Delimited text",
                csv.reader(f, delimiter="," if fmt.startswith("csv") else "\t"),
            )
    elif fmt == "tgz":
        with tarfile.open(path, "r:gz") as archive:
            members = [{"name": f.name, "bytes": f.size} for f in archive if f.isfile()]
        w.meta["members"] = members
        w.put(
            "members",
            "Archive directory",
            "\n".join(f"{v['bytes']}\t{field(v['name'])}" for v in members),
        )
    elif fmt == "zip":
        with zipfile.ZipFile(path) as z:
            entries = [f for f in z.infolist() if not f.is_dir()]
            w.meta["members"] = [
                {"name": f.filename, "bytes": f.file_size} for f in entries
            ]
            w.put(
                "members",
                "Archive directory",
                "\n".join(f"{x.file_size}\t{field(x.filename)}" for x in entries),
            )
    else:
        s = path.read_text(encoding="utf-8-sig")
        w.put("body", "Source text", s)
        split_text(s, w)
    if not w.parts:
        raise ValueError("No readable parts from this input.")


def kind(path):
    name = path.name.lower()
    if name.endswith((".tar.gz", ".tgz")):
        return "tgz"
    if name.endswith((".csv.gz", ".tsv.gz")):
        return name[-6:]
    ext = path.suffix.lower().lstrip(".")
    if ext in {"nxml", "xml", "jats"}:
        return "jats"
    if ext == "htm":
        return "html"
    if ext == "md":
        return "txt"
    if ext not in FORMATS | {"zip"}:
        raise ValueError(
            "Unsupported format. For a scan, use a PDF page or the existing image."
        )
    return ext


def check_key(key):
    if not re.fullmatch(r"[a-f0-9]{64}-[a-z]+[0-9]*(?:\.gz)?", key):
        raise ValueError("Expected a literature cache key.")


def info(key, root=None, verify=False):
    check_key(key)
    folder = roots(root) / key
    manifest = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    if manifest["key"] != key or manifest["version"] != VERSION:
        raise ValueError("Cache identity mismatch")
    for name, entry in manifest["parts"].items():
        file = folder / entry["file"]
        if (
            not file.is_file()
            or file.parent != folder
            or file.is_symlink()
            or file.stat().st_size != entry["bytes"]
        ):
            raise ValueError("Missing or incomplete text for " + name)
        if verify and sha(file) != entry["sha256"]:
            raise ValueError("Digest mismatch for " + name)
    return manifest


def table_span(key, part, root=None, verify=False):
    """Report populated source rows, including headers, without echoing cell data."""
    obj = info(key, root, verify)
    if not re.fullmatch(r"(?:sheet|table)-[1-9][0-9]*", part):
        raise ValueError("Choose a numbered table or sheet.")
    entry = obj["parts"].get(part)
    if entry is None or "rows" not in entry:
        raise ValueError("No such table or sheet.")
    folder = roots(root)
    source = folder / key / entry["file"]
    cache = folder / key / ("span1-" + part + ".json")
    with exclusive(folder, key + "-" + part):
        stamp = source.stat()
        tag = [key, part, entry["sha256"], entry["rows"], stamp.st_mtime_ns]
        if cache.is_symlink():
            raise ValueError("Unexpected link for table profile.")
        if cache.is_file():
            saved = json.loads(cache.read_text(encoding="utf-8"))
            if saved.get("tag") == tag:
                return saved["span"]
        first = last = None
        seen = filled = 0
        start = entry.get("first_row", 1)
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            # JATS/HTML table output starts with an unnumbered caption.
            if obj["format"] in ("jats", "html"):
                digest.update(stream.readline())
            for line in stream:
                digest.update(line)
                num, sep, cells = line.partition(b"\t")
                if not sep or num != str(seen + start).encode():
                    raise ValueError("Unexpected row numbering in cached table.")
                seen += 1
                if cells.decode("utf-8").strip():
                    if first is None:
                        first = int(num)
                    last = int(num)
                    filled += 1
        if seen != entry["rows"] or digest.hexdigest() != entry["sha256"]:
            raise ValueError("Table contents do not match the index.")
        span = dict(
            rows=seen,
            nonempty=filled,
            blank=seen - filled,
            first_nonempty=first,
            last_nonempty=last,
            trailing_empty=seen if last is None else seen + start - 1 - last,
        )
        with tempfile.NamedTemporaryFile(
            dir=cache.parent, mode="w", delete=False, encoding="utf-8"
        ) as tmp:
            json.dump({"tag": tag, "span": span}, tmp)
        try:
            os.replace(tmp.name, cache)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        return span


def index(source, root=None, member=None, verify=False):
    path = Path(source).resolve(strict=True)
    if not path.is_file():
        raise ValueError("Supply a local paper or supplement file")
    folder = roots(root)
    fmt = kind(path)
    if member is not None and fmt == "tgz":
        name = Path(member)
        if (
            name.is_absolute()
            or "\\" in member
            or ".." in name.parts
            or kind(name) in {"zip", "tgz"}
        ):
            raise ValueError("Invalid archive member")
        with tarfile.open(path, "r:gz") as archive:
            chosen = [k for k in archive if k.name == member]
            if (
                len(chosen) != 1
                or not chosen[0].isfile()
                or chosen[0].size > MAX_MEMBER
            ):
                raise ValueError("Expected one regular file of at most 1 GiB.")
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                p = Path(tmp) / name.name
                with archive.extractfile(chosen[0]) as src, p.open("xb") as dest:
                    shutil.copyfileobj(src, dest, 1024 * 1024)
                return index(p, root, verify=verify)
    if member is not None:
        if fmt != "zip":
            raise ValueError("A member requires a ZIP or TGZ input.")
        with zipfile.ZipFile(path) as z:
            entries = [x for x in z.infolist() if x.filename == member]
            if len(entries) != 1 or entries[0].is_dir():
                raise ValueError("Missing or ambiguous ZIP member")
            name = Path(member)
            if (
                name.is_absolute()
                or "\\" in member
                or ".." in name.parts
                or kind(name) in {"zip", "tgz"}
            ):
                raise ValueError("Invalid archive member")
            if entries[0].file_size > MAX_MEMBER:
                raise ValueError("Inspect large ZIP members separately.")
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                p = Path(tmp) / name.name
                with z.open(entries[0]) as src, p.open("xb") as dest:
                    shutil.copyfileobj(src, dest, 1024 * 1024)
                return index(p, root, verify=verify)
    initial = path.stat()
    digest = sha(path)
    key = digest + "-" + {"pdf": "pdf3", "jats": "jats3", "html": "html3"}.get(fmt, fmt)
    dest = folder / key
    with exclusive(folder, key):
        if (dest / "index.json").is_file():
            return info(key, root, verify), True
        if dest.exists():
            raise ValueError("Unfinished cache directory. Inspect before reusing.")
        meta = {
            "key": key,
            "version": VERSION,
            "source_sha256": digest,
            "format": fmt,
            "source_size": initial.st_size,
        }
        stage = Path(tempfile.mkdtemp(prefix=".build-", dir=folder))
        try:
            parse(path, Writer(stage, meta), fmt)
            final = path.stat()
            if (initial.st_size, initial.st_mtime_ns, initial.st_ino) != (
                final.st_size,
                final.st_mtime_ns,
                final.st_ino,
            ):
                raise ValueError("The source changed during extraction.")
            (stage / "index.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            stage.rename(dest)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    return info(key, root, verify), False


def part_path(key, part, root=None):
    obj = info(key, root)
    if part not in obj["parts"]:
        raise KeyError(
            "No " + part + " section. Parts: " + ", ".join(obj["parts"].keys())
        )
    return roots(root) / key / obj["parts"][part]["file"]


def render(source, page, root=None, width=1750):
    if width < 350 or width > 4400:
        raise ValueError("Use a width between 350 and 4400 pixels.")
    path = Path(source).resolve(strict=True)
    meta, _ = index(path, root)
    if meta["format"] != "pdf" or page < 1 or page > meta["page_count"]:
        raise ValueError("Requested page is outside the PDF.")
    folder = roots(root)
    key = meta["key"]
    img = folder / key / f"page-{page}-{width}.png"
    with exclusive(folder, key):
        if not img.exists():
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                stem = Path(tmp) / "page"
                cp = subprocess.run(
                    [
                        "pdftoppm",
                        "-png",
                        "-f",
                        str(page),
                        "-l",
                        str(page),
                        "-singlefile",
                        "-scale-to",
                        str(width),
                        str(path),
                        str(stem),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=120,
                )
                if cp.returncode or sha(path) != meta["source_sha256"]:
                    raise ValueError("Could not render the selected page.")
                stem.with_suffix(".png").rename(img)
    return img


def lines(key, part, root=None, start=1, end=None, term=None, limit=None):
    if (
        start < 1
        or (end is not None and end < start)
        or (limit is not None and limit < 1)
    ):
        raise ValueError("Use positive line numbers and a positive limit.")
    obj = info(key, root)
    todo = list(obj["parts"]) if part == "all" else [part]
    hits = 0
    folded = term.casefold() if term else None
    for k in todo:
        if k not in obj["parts"]:
            raise KeyError("No " + k + " section. Parts: " + ", ".join(obj["parts"]))
        with (roots(root) / key / obj["parts"][k]["file"]).open(
            encoding="utf-8"
        ) as file:
            for i, line in enumerate(file, 1):
                if i < start:
                    continue
                if end is not None and i > end:
                    break
                if folded and folded not in line.casefold():
                    continue
                yield k, i, line.rstrip("\n")
                hits += 1
                if limit and hits >= limit:
                    return


def pages(key, first, last=None, root=None):
    """Stream cached page text with its page numbers. Both bounds are inclusive."""
    meta = info(key, root)
    last = first if last is None else last
    if meta["format"] != "pdf" or not 1 <= first <= last <= meta["page_count"]:
        raise ValueError("Page range outside the PDF.")
    page = 0
    with (roots(root) / key / meta["parts"]["body"]["file"]).open(
        encoding="utf-8"
    ) as file:
        for line in file:
            if line.rstrip("\n") == f"[[page {page + 1}]]":
                page += 1
                if page > last:
                    break
            if first <= page <= last:
                yield line


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", help="Root for private extracted data")
    subs = parser.add_subparsers(dest="cmd", required=True)
    for name in ("index", "info", "show", "find", "page", "pages", "span"):
        cmd = subs.add_parser(name)
        if name in ("index", "page"):
            cmd.add_argument("source", type=Path)
        else:
            cmd.add_argument("key")
        if name in ("index", "info", "span"):
            cmd.add_argument("--verify", action="store_true")
        if name == "span":
            cmd.add_argument("part", help="Numbered sheet or table, e.g. sheet-1")
        if name == "index":
            cmd.add_argument("--member")
        if name == "page":
            cmd.add_argument("number", type=int)
            cmd.add_argument("--width", type=int, default=1750)
        if name == "pages":
            cmd.add_argument("first", type=int)
            cmd.add_argument("last", type=int, nargs="?")
        if name in ("show", "find"):
            if name == "find":
                cmd.add_argument("term")
            cmd.add_argument("--part", default="all" if name == "find" else "body")
            cmd.add_argument("--start", type=int, default=1)
            cmd.add_argument("--end", type=int)
            cmd.add_argument(
                "--limit", type=int, default=None if name == "show" else 30
            )
    args = parser.parse_args(argv)
    if args.cmd in ("index", "info"):
        if args.cmd == "index":
            meta, cached = index(args.source, args.cache, args.member, args.verify)
        else:
            meta, cached = info(args.key, args.cache, args.verify), True
        print(
            json.dumps(
                dict(
                    meta,
                    cache_hit=cached,
                    directory=str(roots(args.cache) / meta["key"]),
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.cmd == "span":
        print(json.dumps(table_span(args.key, args.part, args.cache, args.verify)))
    elif args.cmd == "page":
        print(render(args.source, args.number, args.cache, args.width))
    elif args.cmd == "pages":
        for line in pages(args.key, args.first, args.last, args.cache):
            print(line, end="")
    else:
        for k, i, s in lines(
            args.key,
            args.part,
            args.cache,
            args.start,
            args.end,
            getattr(args, "term", None),
            args.limit,
        ):
            print(f"{k}\t{i}\t{s}")


if __name__ == "__main__":
    os.umask(0o077)
    main()
