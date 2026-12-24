"""Private scheduler inputs. Only import_cached opens the previous study."""

from __future__ import annotations

import codecs
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from dotenv.parser import parse_stream

from .policy import PROJECT, SUBDIRS

_SERVICES = {
    "alphagenome": "ALPHAGENOME_API",
    "hf": "HF_TOKEN",
    "synapse": "SYNAPSE_TOKEN",
}
_OLD = "ag2_output_discovery"
_CACHE = ("literature", "cache")
_VERSION = "v1"
# paper_reader.kind normalizes extensions. Only these three extractors have
# versioned suffixes, and the manifest always stores the unsuffixed format.
_KEY = re.compile(
    r"([a-f0-9]{64})-(?:(pdf|html|jats)[23]?|(docx|xlsx|xlsm|xlsb|xls|txt|[ct]sv(?:\.gz)?|tgz|zip))"
)
_DERIVED = re.compile(r"page-[1-9][0-9]*-[1-9][0-9]*\.png|span1-(?:sheet|table)-[1-9][0-9]*\.json")


def _stat(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _dirs(stack: ExitStack, parent: int | None, *parts: str, create=False) -> int:
    """Walk one component at a time, pinning directories across checks and use."""
    for name in parts:
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        try:
            parent = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        except NotADirectoryError:
            raise ValueError("expected a directory without symlinks") from None
        stack.callback(os.close, parent)
    assert parent is not None
    return parent


@contextmanager
def _project(root: Path):
    # Enforce the project policy without resolving even a rejected link into
    # the previous study. Keep the workspace and both project parents pinned.
    path = root.absolute()
    if path.parts[-2:] != ("research", PROJECT) or ".." in path.parts or _OLD in path.parts:
        raise ValueError("invalid private project root")
    with ExitStack() as stack:
        workspace = _dirs(stack, None, *path.parents[1].parts)
        studies = _dirs(stack, workspace, "research")
        project = _dirs(stack, studies, PROJECT)
        for name in SUBDIRS:
            info = _stat(project, name)
            if info and not stat.S_ISDIR(info.st_mode):
                raise ValueError("unsafe project subdirectory")
        yield path, workspace, studies, project


def _cache_info(project: int) -> os.stat_result | None:
    with ExitStack() as stack:
        try:
            cache = _dirs(stack, project, *_CACHE)
        except FileNotFoundError:
            return None
        if _stat(cache, _VERSION):
            _dirs(stack, cache, _VERSION)
        return os.fstat(cache)


def _stamp(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _regular(parent: int, name: str, *, text=False, shared_part=False):
    info = _stat(parent, name)
    if not info or not stat.S_ISREG(info.st_mode) or (not shared_part and info.st_nlink != 1):
        raise ValueError("unsafe or missing input file")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "r" if text else "rb", encoding="utf-8-sig" if text else None) as stream:
        if _stamp(info) != _stamp(os.fstat(fd)):
            raise ValueError("input changed while opening")
        yield stream
        if _stamp(info) != _stamp(os.fstat(fd)):
            raise ValueError("input changed while reading")


def _env(workspace: int, wanted: str | None = None) -> dict:
    # python-dotenv's raw parser performs no interpolation, environment lookup
    # or logging. For status retain only key presence, even for empty values.
    found = {}
    try:
        with _regular(workspace, ".env", text=True) as stream:
            for binding in parse_stream(stream):
                if binding.error:
                    raise ValueError("invalid workspace environment file")
                if binding.key not in _SERVICES.values():
                    continue
                if wanted is None:
                    found[binding.key] = True
                elif binding.key == wanted:
                    if wanted in found:
                        raise ValueError("ambiguous service credential")
                    found[wanted] = binding.value
    except UnicodeError:
        raise ValueError("invalid workspace environment encoding") from None
    return found


def _permissions(info: os.stat_result | None) -> dict:
    mode = f"{stat.S_IMODE(info.st_mode):04o}" if info else None
    return {"exists": info is not None, "mode": mode}


def asset_status(root: Path) -> dict:
    """Report only local availability, octal permissions and allowlisted names."""
    with _project(root) as (_, workspace, _, project):
        cache = _cache_info(project)
        env = _stat(workspace, ".env")
        present = _env(workspace) if env else {}
        return {
            "root": _permissions(os.fstat(project)),
            "cache": _permissions(cache),
            "env": {
                **_permissions(env),
                "keys": {key: key in present for key in _SERVICES.values()},
            },
        }


def scoped_env(root: Path, service: str) -> dict[str, str]:
    """Return a sensitive mapping for a single service. Never log the result."""
    if service not in _SERVICES:
        raise ValueError("unknown credential scope")
    key = _SERVICES[service]
    with _project(root) as (path, workspace, _, project):
        _cache_info(project)
        value = _env(workspace, key).get(key)
        if not value or not value.strip() or any(c in value for c in "\0\r\n"):
            raise ValueError("missing or invalid service credential")
        return {key: value, "PAPER_READER_CACHE": str(path.joinpath(*_CACHE))}


def _source(stack: ExitStack, studies: int, root: Path, key: str) -> int:
    old = _dirs(stack, studies, _OLD)
    data = _stat(old, "data")
    if data and stat.S_ISLNK(data.st_mode):
        # This one link designates the user disk. Walk its literal target with
        # O_NOFOLLOW too, so neither chains nor links below it are accepted.
        target = Path(os.readlink("data", dir_fd=old))
        if Path(os.path.abspath(root.parent / _OLD / target)).is_relative_to(root):
            raise ValueError("old data link points into the private project")
        disk = _dirs(stack, old, *target.parts)
    else:
        disk = _dirs(stack, old, "data")
    return _dirs(stack, disk, "cache", "literature", _VERSION, key)


def _unique(pairs: list) -> dict:
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("duplicate cache metadata field")
    return obj


def _invalid_number(_):
    raise ValueError("invalid cache metadata number")


def _manifest(raw: bytes, match: re.Match) -> dict:
    try:
        meta = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_invalid_number,
            parse_float=_invalid_number,
        )
    except (ValueError, RecursionError):
        raise ValueError("invalid literature cache index") from None
    if (
        not isinstance(meta, dict)
        or meta.get("version") != _VERSION
        or meta.get("key") != match[0]
        or meta.get("source_sha256") != match[1]
        or meta.get("format") != (match[2] or match[3])
        or type(meta.get("source_size", 0)) is not int
        or meta.get("source_size", 0) < 0
        or not isinstance(meta.get("parts"), dict)
        or not meta["parts"]
    ):
        raise ValueError("invalid literature cache identity or parts")
    for part, record in meta["parts"].items():
        if (
            not re.fullmatch(r"[a-z]+(?:-[0-9]+)?", part)
            or not isinstance(record, dict)
            or record.get("file") != part + ".txt"
            or type(record.get("bytes")) is not int
            or record["bytes"] < 0
            or not isinstance(record.get("sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"])
        ):
            raise ValueError("invalid literature cache part")
    return meta["parts"]


def _new_file(directory: int, name: str):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    return os.fdopen(os.open(name, flags, 0o400, dir_fd=directory), "wb")


def _verify_text(source, output, record: dict) -> None:
    if os.fstat(source.fileno()).st_size != record["bytes"]:
        raise ValueError("cache part size mismatch")
    digest = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        while chunk := source.read(1024 * 1024):
            decoder.decode(chunk)
            digest.update(chunk)
            if output is not None:
                output.write(chunk)
        decoder.decode(b"", final=True)
    except UnicodeError:
        raise ValueError("invalid cache text encoding") from None
    if source.tell() != record["bytes"] or digest.hexdigest() != record["sha256"]:
        raise ValueError("cache part integrity check failed")


def _verify(directory: int, match: re.Match, *, legacy=False, stage: int | None = None) -> bytes:
    """Hash exactly the bytes streamed to staging, or verify an existing copy."""
    before = _stamp(os.fstat(directory))
    with _regular(directory, "index.json") as index:
        raw = index.read()
    parts = _manifest(raw, match)
    # render() and table_span() create local derivatives outside the manifest.
    # Never read or import them, even when rechecking a populated private copy.
    expected = {"index.json", *(p["file"] for p in parts.values())}
    for extra in set(os.listdir(directory)) - expected:
        info = _stat(directory, extra)
        if (
            not _DERIVED.fullmatch(extra)
            or not info
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
        ):
            raise ValueError("unverified cache file")
    for record in parts.values():
        name = record["file"]
        # paper_reader reuses old text via os.link across extractor versions.
        # Only legacy parts can have multiple links.
        with _regular(directory, name, shared_part=legacy) as source:
            target = _new_file(stage, name) if stage is not None else nullcontext()
            with target as output:
                _verify_text(source, output, record)
    if before != _stamp(os.fstat(directory)):
        raise ValueError("cache directory changed while reading")
    if stage is not None:
        with _new_file(stage, "index.json") as index:
            index.write(raw)
    return raw


def import_cached(root: Path, key: str) -> Path:
    """Publish verified read-only text in a private, writable v1 directory."""
    if not isinstance(key, str) or not (match := _KEY.fullmatch(key)):
        raise ValueError("invalid literature cache key")
    with _project(root) as (path, _, studies, project), ExitStack() as stack:
        source = _source(stack, studies, path, key)
        cache = _dirs(stack, project, *_CACHE, _VERSION, create=True)
        info = os.fstat(cache)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("expected a private literature cache")
        dest = path.joinpath(*_CACHE, _VERSION, key)
        # Serialize publishers on the private directory. Never lock or create
        # files in the previous study, including paper_reader's .locks.
        fcntl.flock(cache, fcntl.LOCK_EX)
        if _stat(cache, key):
            existing = _dirs(stack, cache, key)
            if _verify(existing, match) != _verify(source, match, legacy=True):
                raise ValueError("conflicting literature cache entry")
            return dest

        name = ".import-" + secrets.token_hex(16)
        os.mkdir(name, 0o700, dir_fd=cache)
        try:
            stage = _dirs(stack, cache, name)
            _verify(source, match, legacy=True, stage=stage)
            if _stat(cache, key):
                raise ValueError("cache entry appeared during import")
            os.rename(name, key, src_dir_fd=cache, dst_dir_fd=cache)
        except BaseException:
            shutil.rmtree(name, dir_fd=cache)
            raise
        return dest
