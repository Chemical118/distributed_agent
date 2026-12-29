"""Inventory-based retention of recoverable public downloads."""

import base64
import csv
import gzip
import hashlib
import json
import os
import re
import stat
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote, urlsplit

# Automatic discovery is limited to public repository endpoints. Never send
# arbitrary URLs from a paper, a private receipt or a signed download to a probe.
REPOSITORIES = frozenset(
    [
        "bismap.hoffmanlab.org",
        "ddbj.nig.ac.jp",
        "download.gcc.rug.nl",
        "duffel.rail.bio",
        "ftp.1000genomes.ebi.ac.uk",
        "ftp.ebi.ac.uk",
        "ftp.ensembl.org",
        "ftp.ncbi.nlm.nih.gov",
        "ftp.pride.ebi.ac.uk",
        "ftp.sanger.ac.uk",
        "ftp.sra.ebi.ac.uk",
        "gygi.hms.harvard.edu",
        "hgdownload.soe.ucsc.edu",
        "hgdownload.cse.ucsc.edu",
        "huggingface.co",
        "linkedomics.org",
        "pmc-oa-opendata.s3.amazonaws.com",
        "recount-opendata.s3.amazonaws.com",
        "sg-nex-data.s3.ap-southeast-1.amazonaws.com",
        "static-content.springer.com",
        "storage.googleapis.com",
        "www.encodeproject.org",
        "www.proteinatlas.org",
        "zenodo.org",
        "raw.githubusercontent.com",
        "plus.figshare.com",
        "figshare.com",
        "www.ebi.ac.uk",
    ]
)
BLOCKED = re.compile(
    r"sealed|unopened|hold.?out|held.?out|restricted|protect|private|blind|validat|"
    r"alphagenome|(?:^|[/_.-])(?:ag2|atlas.?score|predict(?:ions?)?|inference|keys?|tokens?|"
    r"secrets?|controlled|dbgap|credential|models?|weights?|checkpoints?|results?|"
    r"reports?|outputs?|test|testset|eval|papers?|literature|protocols?|scripts?|code|"
    r"logs?|audit|backups?|manifests?|locked|gold|licenses?|embeddings?|auth)(?:[/_.-]|$)",
    re.IGNORECASE,
)
RECORD = re.compile(
    r"(?i)(?:^|[_.-])(?:readme|sources?|metadata|manifest|index|download|sample.?sheet|"
    r"annotation.?list|logs?|checksums?|hashes|sha256|md5|proof|accessions?|receipts?)(?:[_.-]|$)"
    r"|\.(?:pdf|html?|docx?|pptx?|xlsx?|md|bib|csl|rst|db|sqlite3?|"
    r"jsonl?|xml|yaml|toml|log|ps1|sh|js|ipynb|py|R|rds\.model|ckpt|pt|pth|safetensors|"
    r"onnx|tflite|pkl|joblib|lock|url|sha256|md5|code|fai|tbi|bai|csi)(?:\.gz)?\Z"
)
SHA = re.compile(r"[a-fA-F0-9]{64}\Z")
TEMP = (".part", ".partial", ".download", ".tmp", ".crdownload", ".incomplete")
MAX_SMALL = 8 * 1024**2


def excluded(rel):
    return bool(
        BLOCKED.search(rel)
        or RECORD.search(Path(rel).name)
        or any(x.startswith(".") for x in Path(rel).parts)
    )


def public_origin(url):
    u = urlsplit(url)
    return (
        u.scheme == "https"
        and u.hostname in REPOSITORIES
        and u.port in (None, 443)
        and not u.query
        and not u.fragment
        and "@" not in u.netloc
        and not re.search(r"[\s\\\x00-\x1f]", url)
        and not BLOCKED.search(unquote(u.path))
    )


def protect_path(store):
    if store.scope == "shared":
        return None
    base = store.project
    if store.scope == "ag_toy_dist_run":
        base = base / "checkpoints"
    return base / "downloads-protect.tsv"


def identity(path):
    if not path:
        return None
    s = path.lstat()
    if (
        not stat.S_ISREG(s.st_mode)
        or s.st_nlink != 1
        or path.resolve() != path
        or s.st_uid != os.getuid()
    ):
        raise ValueError("unsafe protection list")
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def protections(store):
    path = protect_path(store)
    if not path:
        return None, set()
    before = identity(path)
    protected = set()
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f, delimiter="\t", strict=True)
        if next(rows, None) != ["path", "reason"]:
            raise ValueError("protection list must start with path TAB reason")
        for line, fields in enumerate(rows, 2):
            if not fields:
                continue
            if len(fields) != 2 or not fields[1].strip():
                raise ValueError(f"invalid protection row {line}")
            name = fields[0].rstrip("/")
            if (
                not name
                or name != name.strip()
                or str(Path(name)) != name
                or Path(name).is_absolute()
                or ".." in Path(name).parts
                or name == "."
                or any(c in name for c in "*?[]\\\n\r\t")
                or name.startswith("data/")
            ):
                raise ValueError(f"unsafe protection path on line {line}")
            protected.add(name)
            resolved = (store.root / name).resolve()
            if resolved.is_relative_to(store.root):
                protected.add(resolved.relative_to(store.root).as_posix())
    if identity(path) != before:
        raise ValueError("protection list changed during inspection")
    return before, protected


def add_fixed_inputs(store, fixed):
    """A receipt used as input protects the receipt, not all names it mentions."""
    if store.scope == "shared":
        return {}
    snapshots = {}
    if store.scope == "ag_toy":
        manifests = store.project.glob("*/protocols/*.sha256")
    else:
        manifests = (
            f
            for sub in ("hypotheses", "checkpoints")
            for f in (store.project / sub).glob("*.sha256")
        )
    for path in manifests:
        if path.resolve() != path:
            raise ValueError("unexpected manifest link")
        snapshots[path] = path.stat().st_mtime_ns
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                fields = line.rstrip().split(maxsplit=1)
                if len(fields) != 2:
                    continue
                name = fields[1].removeprefix("*").removeprefix("./")
                if name.startswith("data/"):
                    fixed.add(name[5:])
                elif name.startswith(str(store.root) + "/"):
                    fixed.add(name[len(str(store.root)) + 1 :])
                elif name.startswith(str(store.project / "data") + "/"):
                    fixed.add(name[len(str(store.project / "data")) + 1 :])
    return snapshots


def covers(names, rel):
    if rel in names:
        return True
    while "/" in rel:
        rel = rel.rsplit("/", 1)[0]
        if rel in names:
            return True
    return False


def metadata_files(store):
    """Only local inventory tables. No scanning arbitrary article text for links."""
    p = store.project
    for base in (p / "sources", p / "source", *p.glob("*/sources")):
        if not base.is_dir() or base.resolve() != base:
            continue
        topic = base.parent.name if base.parent != p else ""
        for path in base.iterdir():
            if path.suffix.lower() in {".csv", ".tsv", ".json"}:
                yield topic, path
    for base in store.root.iterdir():
        if (
            base.name.startswith(".")
            or base == store.files
            or excluded(base.name)
            or base.is_symlink()
            or not base.is_dir()
        ):
            continue
        for path in base.iterdir():
            if re.fullmatch(
                r"(?i)(manifest|files|downloads|sources|receipts|inventory)\.(tsv|csv|json)",
                path.name,
            ):
                yield base.name, path
    for path in (store.root / "manifest.tsv", store.root / "downloads.tsv"):
        if path.is_file():
            yield "", path


def normal(s):
    return re.sub("[^a-z0-9]", "", s.lower())


def records(path):
    """Yield flat, complete rows. Never join a size in one row to a URL in another."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        if path.suffix.lower() == ".json":
            data = json.load(f)
            if isinstance(data, dict):
                data = next(
                    (
                        data[k]
                        for k in ("files", "downloads", "records")
                        if isinstance(data.get(k), list)
                    ),
                    [data],
                )
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        yield {
                            normal(k): str(v)
                            for k, v in item.items()
                            if isinstance(v, (str, int))
                        }
            return
        reader = csv.reader(
            f, delimiter="\t" if path.suffix.lower() == ".tsv" else ",", strict=True
        )
        headers = [normal(col) for col in next(reader, [])]
        if not set(headers).intersection(
            {
                "url",
                "fileurl",
                "source",
                "sourceurl",
                "downloadurl",
                "https",
                "origin",
                "remote",
                "publicurl",
                "address",
                "file",
                "link",
                "uri",
                "download",
                "originalurl",
                "href",
            }
        ) or len(headers) != len(set(headers)):
            return
        for values in reader:
            if len(headers) == len(values):
                yield dict(zip(headers, values))


def first(row, *names):
    return next((row[n] for n in names if row.get(n)), "")


def version(row):
    tag = first(row, "etag")
    if not tag and re.fullmatch(r"[a-f0-9]{32}-[0-9]+", row.get("hash", "")):
        tag = row["hash"]
    if (
        tag
        and not tag.startswith("W/")
        and tag.lower() not in {"none", "na", "null", "-"}
    ):
        return "etag:" + tag.strip('"')
    md5 = first(row, "md5", "md5sum").removeprefix("md5:")
    if re.fullmatch("[a-fA-F0-9]{32}", md5):
        return "md5:" + base64.b64encode(bytes.fromhex(md5)).decode()
    if re.fullmatch("[A-Za-z0-9+/]{22}==", md5):
        return "md5:" + md5
    return ""


def available(row, response):
    """True only for independent origin evidence, never for size alone."""
    tag = row["validator"] or ""
    head = response.headers
    etag = head.get("ETag", "")
    if tag.startswith("etag:"):
        return bool(etag and not etag.startswith("W/") and etag.strip('"') == tag[5:])
    if tag.startswith("md5:"):
        candidates = [head.get("Content-MD5", "")]
        candidates.extend(
            re.findall(r"(?:^|,)\s*md5=([^, ]+)", head.get("x-goog-hash", ""))
        )
        if re.fullmatch(r'"[a-fA-F0-9]{32}"', etag):
            candidates.append(base64.b64encode(bytes.fromhex(etag.strip('"'))).decode())
        return tag[4:] in candidates
    expected = base64.b64encode(bytes.fromhex(row["sha256"])).decode()
    return head.get("x-amz-checksum-sha256") == expected or any(
        v.strip() == "sha-256=" + expected for v in head.get("Digest", "").split(",")
    )


def hash_no_touch(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME
    with os.fdopen(os.open(path, flags), "rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def tally(output, decision, size):
    output[decision] += 1
    output[decision + "_bytes"] += size


class Review:
    """Build one snapshot per scope. The per-file final guard rechecks policy."""

    def __init__(self, store, fixed, snapshots=None):
        self.store = store
        self.stamp, self.keep = protections(store)
        self.fixed = fixed
        self.manifests = snapshots
        self.checked_at = 0
        self.links = set()
        self.totals = Counter()
        self.urls = {}
        self.conflicts = set()
        self.expanded = {}
        self.blocked = set()
        self.last_host = {}

    def guard(self, rel):
        return covers(self.keep, rel) or rel in self.links or covers(self.fixed, rel)

    def still_current(self, rel=None):
        if identity(protect_path(self.store)) != self.stamp:
            return False
        if not rel or self.store.scope == "shared":
            return True
        if self.store.scope == "ag_toy_dist_run":
            self.fixed.update(self.store.registered_inputs())
        # Catch replacement of a protocol or the addition of a new one
        # during a long inventory or local hash.
        if self.manifests is not None and time.monotonic() - self.checked_at > 1:
            project = self.store.project
            dirs = (
                project.glob("*/protocols")
                if self.store.scope == "ag_toy"
                else (project / "hypotheses", project / "checkpoints")
            )
            current = {
                f: f.stat().st_mtime_ns
                for directory in dirs
                for f in directory.glob("*.sha256")
            }
            if self.manifests != current:
                self.manifests = add_fixed_inputs(self.store, self.fixed)
            self.checked_at = time.monotonic()
        return not self.guard(rel)

    def _add(self, path, st, url, sha, tag, receipt):
        rel = path.relative_to(self.store.root).as_posix()
        if not SHA.fullmatch(sha) or not public_origin(url):
            return
        prior = self.urls.get(rel)
        if prior and (
            prior["sha256"] != sha.lower()
            or prior["url"] != url
            or tag
            and prior["validator"]
            and prior["validator"] != tag
        ):
            self.conflicts.add(rel)
            return
        if prior and not tag:
            return
        self.urls[rel] = {
            "rel": rel,
            "url": url,
            "sha256": sha.lower(),
            "validator": tag,
            "size": st.st_size,
            "used": max(st.st_atime, st.st_mtime, st.st_ctime),
            "receipt": receipt,
            "state": "discovered",
            "version": "source-" + sha.lower(),
            "key": hashlib.sha256(("local\n" + rel).encode()).hexdigest(),
            "identity": self.store.fingerprint(st),
        }

    def _sidecar(self, path, st):
        origin = Path(str(path) + ".url")
        proof = Path(str(path) + ".sha256")
        if (
            not origin.is_file()
            or not proof.is_file()
            or origin.stat().st_size > 4096
            or proof.stat().st_size > 2048
        ):
            return
        identity(origin)
        identity(proof)
        url = origin.read_text().strip()
        lines = proof.read_text().splitlines()
        if len(lines) == 1 and unquote(urlsplit(url).path).split("/")[-1] == path.name:
            parts = lines[0].split(maxsplit=1)
            if parts and (
                len(parts) == 1 or Path(parts[1].lstrip("*")).name == path.name
            ):
                self._add(
                    path,
                    st,
                    url,
                    parts[0],
                    "",
                    str(origin.relative_to(self.store.root)),
                )

    def match(self, topic, row, receipt, files):
        url = first(
            row,
            "url",
            "fileurl",
            "sourceurl",
            "downloadurl",
            "https",
            "origin",
            "remote",
            "publicurl",
            "address",
            "link",
            "uri",
            "download",
            "originalurl",
            "href",
            "source",
            "file",
        )
        if not url.startswith("https://") or len(url) > 4096:
            return
        size = first(
            row,
            "bytes",
            "size",
            "sizebytes",
            "filesize",
            "filebytes",
            "nbytes",
            "length",
            "contentlength",
            "downloadsize",
        )
        sha = next(
            (
                row[n]
                for n in (
                    "sha256",
                    "sha",
                    "hash",
                    "digest",
                    "filesha",
                    "filesha256",
                    "checksum",
                    "sha256sum",
                    "downloadsha",
                    "contentsha256",
                )
                if SHA.fullmatch(row.get(n, ""))
            ),
            None,
        )
        if not size.isdecimal() or not sha or not public_origin(url):
            return
        if any(
            row.get(col, "").strip().lower()
            not in {"", "0", "false", "no", "public", "open"}
            for col in (
                "protected",
                "sensitive",
                "controlled",
                "restricted",
                "private",
                "sealed",
                "holdout",
                "validation",
            )
        ) or any(
            re.search(
                r"privat|restrict|controlled|auth|login|credential|consent|deny|denied|불가|제한|승인",
                row.get(col, ""),
                re.IGNORECASE,
            )
            for col in ("access", "availability", "accesslevel")
        ):
            return
        name = unquote(urlsplit(url).path).split("/")[-1]
        matches = files.get((topic, name, int(size)), [])
        if not matches:
            return
        local = first(row, "local", "localpath", "filepath", "path", "filename")
        if local and "/" in local and not local.startswith("https://"):
            local = local.removeprefix("./").removeprefix("data/")
            matches = [
                (p, s)
                for p, s in matches
                if str(p).endswith("/" + local) or str(p) == local
            ]
        if len(matches) == 1:
            path, st = matches[0]
            self._add(path, st, url, sha, version(row), receipt)
            # Some download receipts describe both the compressed object and
            # its exact, cheap-to-regenerate output. No recipe code is executed.
            decoded = first(
                row, "decoded", "inflatedsha256", "uncompressedsha256", "content"
            )
            amount = first(row, "inflated", "uncompressedbytes")
            if path.suffix == ".gz" and SHA.fullmatch(decoded) and amount.isdecimal():
                self.expanded[path.relative_to(self.store.root).as_posix()] = (
                    decoded.lower(),
                    int(amount),
                )

    def discover(self, now, ttl):
        store = self.store
        root = store.root
        device = root.stat().st_dev
        files = defaultdict(list)
        with store.conn() as db:
            existing = {
                r[0]
                for r in db.execute(
                    "SELECT rel FROM objects WHERE state!='removed' AND state!='restored'"
                )
            }
            self.keep.update(
                r[0]
                for r in db.execute(
                    "SELECT rel FROM objects WHERE state='restored' AND used>?",
                    (now - ttl,),
                )
            )
            self.keep.update(
                r[0] + ".gz"
                for r in db.execute(
                    "SELECT rel FROM objects WHERE state='removed' AND version LIKE 'gzip-%'"
                )
            )
        other = {}

        # No following links or opening validation data. A file with an alias
        # is retained, including links pointing to an enclosing directory.
        def fail(error):
            raise error

        for base, dirs, names in os.walk(root, onerror=fail):
            folder = Path(base)
            if folder == root:
                dirs[:] = [s for s in dirs if folder / s != store.admin]
            sidecars = {n for n in names if n.endswith(".url")}
            for name in dirs + names:
                path = folder / name
                try:
                    st = path.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    try:
                        target = path.resolve()
                    except (OSError, RuntimeError):
                        continue
                    if target.is_relative_to(root):
                        val = target.relative_to(root).as_posix()
                        if target.is_dir():
                            self.keep.add(val)
                        else:
                            self.links.add(val)
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                rel = path.relative_to(root).as_posix()
                amount = st.st_size
                tally(self.totals, "examined", amount)
                if rel in existing or path.is_relative_to(store.files):
                    continue
                if not amount or now - max(st.st_atime, st.st_ctime, st.st_mtime) < ttl:
                    tally(self.totals, "recent", amount)
                elif (
                    st.st_nlink != 1
                    or st.st_uid != os.getuid()
                    or excluded(rel)
                    or self.guard(rel)
                    or st.st_dev != device
                ):
                    tally(self.totals, "protected", amount)
                elif name.lower().endswith(TEMP):
                    # Only a stale, byte-identical or prefix copy of a completed
                    # verified public file can be recognized as a failed transfer.
                    other[rel] = st
                else:
                    parts = rel.split("/")
                    topic = (
                        parts[1]
                        if len(parts) > 2 and parts[0] == "cache"
                        else parts[0]
                        if len(parts) > 1
                        else ""
                    )
                    files[topic, name, amount].append((path, st))
                    if name + ".url" in sidecars:
                        try:
                            self._sidecar(path, st)
                        except (OSError, ValueError):
                            self.totals["bad_sidecar"] += 1
        for topic, src in metadata_files(store):
            try:
                if src.is_relative_to(root) and self.guard(
                    src.relative_to(root).as_posix()
                ):
                    continue
                if (
                    src.resolve() != src
                    or not src.is_file()
                    or src.stat().st_size > 50 * 1024**2
                    or BLOCKED.search(
                        str(
                            src.relative_to(store.project)
                            if src.is_relative_to(store.project)
                            else src.relative_to(root)
                        )
                    )
                    or src.name.startswith(".")
                ):
                    continue
                locator = (
                    src.relative_to(store.project).as_posix()
                    if src.is_relative_to(store.project)
                    else "data/" + src.relative_to(root).as_posix()
                )
                for n, row in enumerate(records(src), 2):
                    self.match(topic, row, locator + "#" + str(n), files)
            except (UnicodeError, csv.Error, ValueError, FileNotFoundError):
                self.totals["skipped_manifest"] += 1
        pending = []
        parents = set()
        for source, (sha, size) in self.expanded.items():
            output = source[:-3]
            if (
                source not in self.urls
                or source in self.conflicts
                or self.guard(source)
                or self.guard(output)
                or output in existing
                or output in self.urls
                or excluded(output)
                or size <= self.urls[source]["size"]
            ):
                continue
            dest = root / output
            try:
                if identity(dest) is None:
                    continue
                st = dest.stat()
            except (OSError, ValueError):
                continue
            if (
                st.st_size != size
                or now - max(st.st_atime, st.st_ctime, st.st_mtime) < ttl
            ):
                continue
            row = self.urls[source]
            pending.append(
                dict(
                    row,
                    rel=output,
                    original=source,
                    state="expanded",
                    source_sha256=row["sha256"],
                    source_identity=row["identity"],
                    version="gzip-" + row["sha256"],
                    sha256=sha,
                    size=size,
                    key=hashlib.sha256(("local\n" + output).encode()).hexdigest(),
                    used=max(st.st_atime, st.st_ctime, st.st_mtime),
                    identity=store.fingerprint(st),
                )
            )
            parents.add(source)
        for rel, row in self.urls.items():
            if rel in self.conflicts or self.guard(rel) or rel in parents:
                tally(self.totals, "conflict_or_link", row["size"])
                continue
            pending.append(row)
        for rel, st in other.items():
            dest = rel.rsplit(".", 1)[0]
            if dest in self.urls and dest not in self.conflicts and not self.guard(rel):
                source = self.urls[dest]
                if st.st_size <= source["size"] and not self.guard(dest):
                    pending.append(
                        dict(
                            source,
                            rel=rel,
                            state="redundant_part",
                            original=dest,
                            key=hashlib.sha256(("local\n" + rel).encode()).hexdigest(),
                            identity=store.fingerprint(st),
                            size=st.st_size,
                            used=max(st.st_atime, st.st_ctime, st.st_mtime),
                        )
                    )
        for row in pending:
            tally(self.totals, "candidate", row["size"])
        return sorted(
            pending, key=lambda r: (r["state"] != "redundant_part", -r["size"])
        )

    def probe(self, row, path, get, *, quick=False):
        """Prove a remote version before hashing potentially multi-GB local data."""
        if row["state"] == "expanded":
            if quick:
                return "needs_local_verification"
            if hash_no_touch(path) != row["sha256"]:
                return "different_content"
            try:
                inflate(self.store.root / row["original"], row)
            except (ValueError, EOFError, gzip.BadGzipFile):
                return "different_content"
            return None
        if row["state"] == "redundant_part":
            if quick:
                return "needs_local_verification"
            src = self.store.root / row["original"]
            if not same_prefix(src, path, self.urls[row["original"]], self.store):
                return "different_content"
            return None
        host = urlsplit(row["url"]).hostname
        if host in self.blocked:
            return "source_deferred"
        wait = self.last_host.get(host, 0) + 0.6 - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last_host[host] = time.monotonic()
        small = row["size"] <= MAX_SMALL and not row["validator"] and not quick
        try:
            with get(row["url"], {} if small else {"Range": "bytes=0-4095"}) as r:
                if self.store.length(r) != row["size"]:
                    return "different_size"
                if small:
                    content = r.raw.read(row["size"] + 1)
                    if hashlib.sha256(content).hexdigest() != row["sha256"]:
                        return "different_content"
                elif not available(row, r):
                    return "unconfirmed_version"
                elif not r.raw.read(1):
                    return "source_unverified"
        except (OSError, ValueError):
            self.blocked.add(host)
            raise
        if quick:
            return "remote_match"
        if hash_no_touch(path) != row["sha256"]:
            return "different_content"
        return None


def inflate(path, row, output=None):
    """Verify the exact compressed input and bounded decompression digest."""
    if hash_no_touch(path) != row["version"][5:]:
        raise ValueError("compressed source changed")
    sha = hashlib.sha256()
    n = 0
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NOATIME)
    with os.fdopen(fd, "rb") as raw, gzip.GzipFile(fileobj=raw) as src:
        while chunk := src.read(2**20):
            n += len(chunk)
            if n > row["size"]:
                raise ValueError("expanded size changed")
            sha.update(chunk)
            if output is not None:
                output.write(chunk)
    if n != row["size"] or sha.hexdigest() != row["sha256"]:
        raise ValueError("expanded image changed")


def same_prefix(full, part, source, store):
    """Do not delete a partial unless the complete local download also exists."""
    if (
        identity(full) is None
        or store.fingerprint(full.stat()) != source["identity"]
        or hash_no_touch(full) != source["sha256"]
    ):
        return False

    def opened(path):
        return os.fdopen(
            os.open(path, os.O_RDONLY | os.O_NOATIME | os.O_NOFOLLOW), "rb"
        )

    with opened(full) as a, opened(part) as b:
        while chunk := b.read(1024**2):
            if chunk != a.read(len(chunk)):
                return False
    return store.fingerprint(full.stat()) == source["identity"]
