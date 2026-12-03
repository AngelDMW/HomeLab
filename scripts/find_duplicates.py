#!/usr/bin/env python3
"""Find duplicate files and photos in a storage volume (Nextcloud/media offload).

Scans a directory tree, groups entries by file size and then by SHA256 hash.
Duplicate groups (same size + same hash) are reported. This script is a dry-run:
it only lists candidates; it never deletes or modifies files.

Usage:
    python3 scripts/find_duplicates.py [/path/to/volume] [--output report.json]

Options:
    --output FILE  write JSON report to this file instead of stdout
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path


DEFAULT_ROOT = "/mnt/storage/homelab-offload"


def sha256_of(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.sha256(data).hexdigest()


def scan(root: str | Path) -> dict:
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        print(json.dumps({"error": f"{root_path} is not a directory"}), file=sys.stderr)
        sys.exit(1)

    # Pass 1: group by file size (stat only, no I/O on file contents)
    size_groups: dict[int, list[Path]] = {}
    for dirpath, _, filenames in os.walk(root_path):
        abs_dir = Path(dirpath).resolve()
        for fn in filenames:
            p = abs_dir / fn
            try:
                sz = p.stat().st_size
                size_groups.setdefault(sz, []).append(p)
            except OSError:
                continue

    # Pass 2: for each size bucket with >1 file, compute hash and group by hash
    hash_groups: dict[tuple[int, str], list[Path]] = {}
    for size, paths in size_groups.items():
        if len(paths) == 1:
            continue
        for p in paths:
            try:
                digest = sha256_of(p)
                key = (size, digest)
                hash_groups.setdefault(key, []).append(p)
            except OSError:
                continue

    total_scanned = sum(len(p) for p in size_groups.values())
    unique_file_groups = sum(1 for p in size_groups.values() if len(p) == 1)
    unique_file_groups += sum(1 for paths in hash_groups.values() if len(paths) == 1)

    return {
        "size_groups": size_groups,
        "hash_groups": hash_groups,
        "total_scanned": total_scanned,
        "unique_file_groups": unique_file_groups,
    }


def build_report(scan_result: dict, root: str) -> dict:
    hash_groups = scan_result["hash_groups"]
    duplicate_groups = []
    duplicate_group_count = 0

    for (size, digest), paths in hash_groups.items():
        if len(paths) < 2:
            continue
        total = 0
        max_sz = 0
        for p in paths:
            try:
                sz = p.stat().st_size
                total += sz
                if sz > max_sz:
                    max_sz = sz
            except OSError:
                continue
        recoverable = total - max_sz
        duplicate_group_count += 1
        duplicate_groups.append({
            "hash_sha256": digest,
            "size_bytes": size,
            "file_count": len(paths),
            "file_paths": sorted(str(p) for p in paths),
            "total_size_bytes": total,
            "unique_file_size_bytes": max_sz,
            "recoverable_space_bytes": recoverable,
        })

    duplicate_groups.sort(key=lambda g: g["total_size_bytes"], reverse=True)

    return {
        "scan_root": str(root),
        "mode": "dry-run",
        "summary": {
            "total_files_scanned": scan_result["total_scanned"],
            "unique_file_groups": scan_result["unique_file_groups"],
            "duplicate_groups_found": duplicate_group_count,
            "total_recoverable_space_bytes": sum(g["recoverable_space_bytes"] for g in duplicate_groups),
        },
        "duplicate_groups": duplicate_groups,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Find duplicate files and photos in storage volume"
    )
    parser.add_argument(
        "root",
        nargs="?",
        default=DEFAULT_ROOT,
        help=f"Root directory to scan (default: {DEFAULT_ROOT})",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=str,
        help="Write JSON report to this file instead of stdout",
    )
    args = parser.parse_args(argv)

    scan_result = scan(args.root)
    report = build_report(scan_result, args.root)

    output_json = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(output_json, encoding="utf-8")
        print(f"Report written to {args.output}", file=sys.stderr)
    else:
        print(output_json)
    return 0


if __name__ == "__main__":
    sys.exit(main())