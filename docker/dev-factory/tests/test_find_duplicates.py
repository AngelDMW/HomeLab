import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import find_duplicates  # noqa: E402


def test_duplicate_detection(tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"photo")
    (tmp_path / "b.jpg").write_bytes(b"photo")
    (tmp_path / "c.txt").write_text("unique")
    groups = find_duplicates.scan(str(tmp_path))
    report = find_duplicates.build_report(groups, str(tmp_path))
    assert len(report["duplicate_groups"]) == 1
    group = report["duplicate_groups"][0]
    assert sorted(group["file_paths"]) == sorted([
        str(tmp_path / "a.jpg"),
        str(tmp_path / "b.jpg"),
    ])
    assert group["file_count"] == 2
    assert group["total_size_bytes"] == 2 * len(b"photo")
    assert group["unique_file_size_bytes"] == len(b"photo")
    assert group["recoverable_space_bytes"] == len(b"photo")


def test_unique_files(tmp_path):
    (tmp_path / "a.txt").write_text("one")
    (tmp_path / "b.txt").write_text("two")
    groups = find_duplicates.scan(str(tmp_path))
    report = find_duplicates.build_report(groups, str(tmp_path))
    assert report["duplicate_groups"] == []
    assert report["summary"]["total_files_scanned"] == 2
    assert report["summary"]["unique_file_groups"] == 2
    assert report["summary"]["duplicate_groups_found"] == 0
    assert report["summary"]["total_recoverable_space_bytes"] == 0


def test_multiple_copies_recoverable_space(tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"photo")
    (tmp_path / "b.jpg").write_bytes(b"photo")
    (tmp_path / "c.jpg").write_bytes(b"photo")
    groups = find_duplicates.scan(str(tmp_path))
    report = find_duplicates.build_report(groups, str(tmp_path))
    assert len(report["duplicate_groups"]) == 1
    group = report["duplicate_groups"][0]
    assert group["file_count"] == 3
    assert group["total_size_bytes"] == 3 * len(b"photo")
    assert group["recoverable_space_bytes"] == 2 * len(b"photo")
    assert report["summary"]["total_recoverable_space_bytes"] == 2 * len(b"photo")


def test_same_size_different_content_is_not_duplicate(tmp_path):
    (tmp_path / "a.txt").write_text("one")
    (tmp_path / "b.txt").write_text("two")
    scan_result = find_duplicates.scan(str(tmp_path))
    report = find_duplicates.build_report(scan_result, str(tmp_path))
    assert report["duplicate_groups"] == []
    assert report["summary"]["duplicate_groups_found"] == 0


def test_duplicate_across_subdirectories(tmp_path):
    sub = tmp_path / "photos" / "2026"
    sub.mkdir(parents=True)
    (sub / "1.jpg").write_bytes(b"photo")
    (tmp_path / "2.jpg").write_bytes(b"photo")
    (tmp_path / "3.txt").write_text("unique")
    groups = find_duplicates.scan(str(tmp_path))
    report = find_duplicates.build_report(groups, str(tmp_path))
    assert len(report["duplicate_groups"]) == 1
    paths = report["duplicate_groups"][0]["file_paths"]
    assert sorted(paths) == sorted([
        str(sub / "1.jpg"),
        str(tmp_path / "2.jpg"),
    ])


def test_scan_missing_directory_exits(tmp_path):
    import subprocess

    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "find_duplicates.py"), str(tmp_path / "nope")],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "is not a directory" in result.stderr


def test_main_writes_json_report(tmp_path, capsys):
    (tmp_path / "a.jpg").write_bytes(b"photo")
    (tmp_path / "b.jpg").write_bytes(b"photo")
    (tmp_path / "c.txt").write_text("unique")
    out_path = tmp_path / "report.json"
    exit_code = find_duplicates.main([str(tmp_path), "--output", str(out_path)])
    assert exit_code == 0
    assert out_path.is_file()
    report = json.loads(out_path.read_text(encoding="utf-8"))
    assert report["mode"] == "dry-run"
    assert report["summary"]["duplicate_groups_found"] == 1
    assert len(report["duplicate_groups"][0]["file_paths"]) == 2
    # Dry-run: files are not modified.
    assert (tmp_path / "a.jpg").read_bytes() == b"photo"
    assert (tmp_path / "b.jpg").read_bytes() == b"photo"
    # stdout has the human hint.
    assert "Report written" in capsys.readouterr().err


def test_main_stdout_json(tmp_path, capsys):
    (tmp_path / "a.jpg").write_bytes(b"photo")
    (tmp_path / "b.jpg").write_bytes(b"photo")
    find_duplicates.main([str(tmp_path)])
    payload = capsys.readouterr().out
    report = json.loads(payload)
    assert report["mode"] == "dry-run"
    assert report["summary"]["duplicate_groups_found"] == 1
