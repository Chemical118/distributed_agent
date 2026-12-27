"""Run mechanical prechecks on a frozen table without exporting cells."""
import argparse
import csv
import hashlib
import json
import math
from pathlib import Path


def check(path, *, key=(), numeric=(), rows=None, digest=None):
    if path.is_symlink() or not path.is_file() or path.suffix.lower() not in {".tsv", ".csv"}:
        raise ValueError("expected a local CSV or TSV file")
    before = path.stat()
    with path.open("rb") as raw:
        actual = hashlib.file_digest(raw, "sha256").hexdigest()
    if digest and actual != digest:
        raise ValueError("unexpected input checksum")
    count = 0
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, delimiter="\t" if path.suffix.lower()==".tsv" else ",", strict=True)
        header = next(reader, [])
        if (not header or any(not col.strip() for col in header)
                or len(set(header)) != len(header)
                or not set(key).union(numeric).issubset(header)):
            raise ValueError("invalid table header or absent check column")
        ids = [header.index(k) for k in key]
        values = [header.index(k) for k in numeric]
        for count, row in enumerate(reader, 1):
            if len(row) != len(header):
                raise ValueError(f"unexpected width in record {count}")
            if ids:
                label = tuple(row[i].strip() for i in ids)
                if not all(label) or label in seen:
                    raise ValueError(f"missing or repeated key in record {count}")
                seen.add(label)
            for i in values:
                try:
                    ok = math.isfinite(float(row[i]))
                except ValueError:
                    ok = False
                if not ok:
                    raise ValueError(f"invalid numeric value in record {count}")
    after = path.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError("input changed during review")
    if rows is not None and count != rows:
        raise ValueError(f"unexpected row count {count}")
    return dict(sha256=actual, rows=count, columns=len(header), key_columns=len(key),
                numeric_columns=len(numeric))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("table", type=Path)
    parser.add_argument("--key", action="append", default=[])
    parser.add_argument("--numeric", action="append", default=[])
    parser.add_argument("--rows", type=int)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    try:
        print(json.dumps(check(args.table, key=args.key, numeric=args.numeric,
                               rows=args.rows, digest=args.sha256)))
    except (ValueError, csv.Error) as exc:
        parser.error(str(exc))
