#!/usr/bin/env python3
"""Validate and atomically publish a consumer export. Remote invocation is preview-only."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
import tempfile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.export_consumers import MAX_BYTES, PAPER_STATE, SPECS, ro_uri, yyyymmdd  # noqa: E402
from scripts.runtime_paths import ROOT, board_db_path, data_path, stock_db_path  # noqa: E402

PUBLISH_ROOT = ROOT / "reports/consumer-export"
RECEIPT = "user.sa_export"
CHUNK = 1024 * 1024
ANCHORS = {
    "site": (("daily_basic", "trade_date"),),
    "valuation": (("daily_basic", "trade_date"),),
    "lhb": (("top_list", "trade_date"), ("top_inst", "trade_date")),
    "strength": (("board_strength", "date"),),
    "macro": (("shibor", "date"),),
    "paper": (("daily", "trade_date"), ("daily_snapshot", "trade_date"), ("manual_snapshot", "trade_date")),
}


def ssh_command(host, consumer, day):
    """Use an SSH-config alias and the existing fixed-command gate syntax."""
    if not host or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", host):
        raise ValueError("provide a valid SSH config alias")
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2", host, f"export_{consumer} {day}"]


def check_manifest(manifest, consumer, day, generation):
    if (not isinstance(manifest, dict) or type(manifest.get("version")) is not int
            or manifest["version"] != 1 or manifest.get("consumer") != consumer
            or manifest.get("day") != day or manifest.get("generation") != generation):
        raise ValueError("manifest version, consumer, target day or source generation mismatch")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", generation):
        raise ValueError("invalid source generation")
    if type(manifest.get("bytes")) is not int or not 0 < manifest["bytes"] <= MAX_BYTES:
        raise ValueError("manifest length outside export limit")
    digest = manifest.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid SHA-256 in manifest")


def check_database(path, consumer, day):
    expected = dict(SPECS[consumer])
    if consumer == "paper":
        expected.update(PAPER_STATE)
    with closing(sqlite3.connect(ro_uri(path), uri=True)) as con:
        con.execute("PRAGMA trusted_schema=OFF")
        if con.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite quick_check failed")
        schema = set(con.execute(
            "SELECT type, name FROM sqlite_schema WHERE type != 'index'"
        ))
        if schema != {("table", table) for table in expected}:
            raise ValueError("SQLite table list mismatch")
        for table, (columns, _, _) in expected.items():
            if {row[1] for row in con.execute(f'PRAGMA table_info("{table}")')} != set(columns.split()):
                raise ValueError(f"SQLite column list mismatch for {table}")
        for table, column in ANCHORS[consumer]:
            actual = con.execute(f'SELECT MAX("{column}") FROM "{table}"').fetchone()[0]
            if not isinstance(actual, str) or actual.replace("-", "") != day:
                raise ValueError(f"target day {day} does not match {table}.{column}: {actual}")


def verify_bytes(source, manifest, destination=None):
    size = 0
    digest = hashlib.sha256()
    while chunk := source.read(CHUNK):
        size += len(chunk)
        if size > manifest["bytes"]:
            raise ValueError("received more bytes than declared")
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
    if size != manifest["bytes"] or digest.hexdigest() != manifest["sha256"]:
        raise ValueError("received length or SHA-256 mismatch")


def has_sidecars(path):
    return any(Path(f"{path}{suffix}").exists() for suffix in ("-journal", "-wal", "-shm"))


def resolve_export_db(consumer, original):
    """Honor an explicit path only when it still matches a validated publication."""
    configured = os.environ.get(f"SA_EXPORT_DB_{consumer.upper()}")
    if not configured:
        return original
    try:
        candidate = Path(configured).resolve(strict=True)
        if has_sidecars(candidate):
            return original
        with candidate.open("rb") as handle:
            manifest = json.loads(os.getxattr(handle.fileno(), RECEIPT))
            day = yyyymmdd(os.environ.get("SA_EXPORT_DAY") or manifest["day"])
            generation = os.environ.get("SA_EXPORT_GENERATION") or manifest["generation"]
            check_manifest(manifest, consumer, day, generation)
            verify_bytes(handle, manifest)
        return str(candidate)
    except (OSError, ValueError, TypeError, KeyError, argparse.ArgumentTypeError):
        return original


def publish(source, manifest, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if has_sidecars(target):
        raise ValueError("publish destination has SQLite sidecar files")
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as output:
            verify_bytes(source, manifest, output)
            output.flush()
            check_database(staged, manifest["consumer"], manifest["day"])
            receipt = {key: manifest[key] for key in ("version", "consumer", "day", "generation", "bytes", "sha256")}
            os.setxattr(output.fileno(), RECEIPT, json.dumps(receipt, sort_keys=True).encode())
            os.fsync(output.fileno())
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("consumer", choices=SPECS)
    parser.add_argument("day", type=yyyymmdd)
    parser.add_argument("--generation", help="expected source generation from deployment configuration")
    parser.add_argument("--from-file", type=Path)
    parser.add_argument("--manifest", type=Path, help="independently supplied expected export metadata")
    parser.add_argument("--publish-dir", type=Path, default=PUBLISH_ROOT)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ssh-host", help="SSH config alias")
    args = parser.parse_args()
    try:
        if args.dry_run:
            if args.from_file or args.manifest:
                parser.error("--dry-run previews SSH and takes no local input")
            print(shlex.join(ssh_command(args.ssh_host, args.consumer, args.day)))
            return
        if not all((args.from_file, args.manifest, args.generation)):
            parser.error("offline mode requires --from-file, --manifest and --generation")
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        check_manifest(manifest, args.consumer, args.day, args.generation)
        publish_dir = args.publish_dir.resolve()
        if publish_dir.is_relative_to(data_path().resolve()):
            raise ValueError("publish directory overlaps repository data")
        target = publish_dir / f"{args.consumer}.db"
        if target.resolve() in {stock_db_path().resolve(), board_db_path().resolve()}:
            raise ValueError("publish target overlaps a runtime database")
        if target == args.from_file.resolve():
            raise ValueError("publish target overlaps input")
        with args.from_file.open("rb") as source:
            publish(source, manifest, target)
        print(json.dumps({"published": str(target), "consumer": args.consumer, "day": args.day,
                          "generation": args.generation, "bytes": manifest["bytes"],
                          "sha256": manifest["sha256"]}, ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"publish failed: {exc}\n")


if __name__ == "__main__":
    main()
