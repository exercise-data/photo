"""Phase 6: 보관 상태 점검·되살리기 테스트 (PRD F10, 성공 기준 6).

일부러 손상·누락시킨 파일을 점검이 찾아내고, 백업의 정상본으로 되살린다. 손상본은 지우지 않고 격리한다.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from app.backup import run_backup
from app.catalog import Catalog, pc_catalog_path
from app.importer import start_import
from app.verify import VerifyAbort, format_report, last_report, restorable, run_restore, run_verify

from tests.test_backup import library, snapshot

NEW_COUNT = 18


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def corrupt(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF  # 비트 하나가 뒤집힌 것처럼
    path.write_bytes(bytes(data))


@pytest.fixture
def archived(generated_samples, register):
    src, _ = generated_samples
    s1 = register("보관1")
    start_import([src])
    return s1


def test_clean_drive_is_all_ok_and_read_only(archived):
    s1 = archived
    before = snapshot(s1.root)
    report = run_verify("보관1")
    assert report.status == "done"
    assert report.ok == report.total >= NEW_COUNT  # 사진·동영상 + 사이드카
    assert report.problems == [] and report.unregistered == []
    assert snapshot(s1.root) == before  # 사진 파일은 그대로
    cat = Catalog(pc_catalog_path())
    assert cat.last_verifications()[s1.drive_id]["summary"].startswith(f"정상 {report.ok}")
    cat.close()
    assert report.log_path.is_file()


def test_finds_corrupt_missing_and_unregistered(archived, tmp_path):
    s1 = archived
    rows = library(s1.root)
    bad, gone = rows[0]["rel_path"], rows[1]["rel_path"]
    corrupt(s1.root / bad)
    shutil.move(s1.root / gone, tmp_path / "moved_out")  # 누락 흉내 (테스트 폴더 안에서만)
    (s1.root / "2025" / "누가 넣은 파일.txt").write_text("x", encoding="utf-8")

    report = run_verify("보관1")
    assert {(p.path, p.status) for p in report.problems} == {(bad, "corrupt"), (gone, "missing")}
    assert report.unregistered == ["2025/누가 넣은 파일.txt"]
    assert all(not p.sources for p in report.problems)  # 백업이 없으면 정상본 없음
    text = format_report(report)
    assert "손상 1" in text and "누락 1" in text and "미등록 1" in text
    assert (s1.root / bad).is_file()  # 점검은 아무것도 옮기거나 지우지 않음


def test_interrupt_and_resume(archived):
    calls = {"n": 0}

    def stop_after_five():
        calls["n"] += 1
        return calls["n"] > 5

    first = run_verify("보관1", should_stop=stop_after_five)
    assert first.status == "interrupted"
    assert first.total == 5
    seen = []
    second = run_verify("보관1", progress=lambda done, total, *a: seen.append(total))
    assert second.status == "done"
    assert second.total == first.total + seen[0]  # 남은 것만 이어서
    assert second.ok == second.total


def test_restore_from_backup(archived, register):
    s1 = archived
    b1 = register("백업1", role="backup")
    run_backup()
    rows = library(s1.root)
    bad, gone = rows[0], rows[1]
    corrupt(s1.root / bad["rel_path"])
    (s1.root / gone["rel_path"]).unlink()  # 테스트용 임시 폴더 안의 사본

    report = run_verify("보관1")
    assert {p.path for p in restorable(report)} == {bad["rel_path"], gone["rel_path"]}
    assert all(p.sources == ["백업1"] for p in report.problems)

    result = run_restore("보관1")
    assert sorted(result.restored) == sorted([bad["rel_path"], gone["rel_path"]])
    assert not result.failed
    assert sha(s1.root / bad["rel_path"]) == bad["sha256"]
    assert sha(s1.root / gone["rel_path"]) == gone["sha256"]
    assert len(result.quarantined) == 1  # 손상본은 지우지 않고 격리
    q = s1.root / result.quarantined[0]
    assert q.is_file() and sha(q) != bad["sha256"]
    assert not list(s1.root.rglob("*.restoring")) and not list(s1.root.rglob("*.partial"))

    again = run_verify("보관1")
    assert again.problems == [] and again.ok == again.total
    assert again.unregistered == []  # 격리 폴더(.photoarchive)는 미등록으로 치지 않음
    assert b1.root.is_dir()


def test_restore_needs_connected_good_copy(archived, register):
    s1 = archived
    b1 = register("백업1", role="backup")
    run_backup()
    bad = library(s1.root)[0]["rel_path"]
    corrupt(s1.root / bad)
    b1.root.rename(b1.root.with_name("백업1_서랍속"))  # 백업 드라이브 분리

    report = run_verify("보관1")
    assert report.problems[0].sources == ["백업1"]  # 정상본이 어디 있는지는 통합 목록으로 안다
    result = run_restore("보관1")
    assert result.restored == []
    assert "연결되어 있지 않습니다" in result.failed[0][1]
    assert (s1.root / bad).is_file()  # 손상본도 그대로 (격리는 정상본을 준비한 뒤에만)
    assert not (s1.root / ".photoarchive" / "quarantine").exists()


def test_verify_backup_drive_and_restore_from_storage(archived, register):
    s1 = archived
    b1 = register("백업1", role="backup")
    run_backup()
    folder = b1.root / f"보관1_{s1.drive_id[:8]}"
    rel = library(s1.root)[0]["rel_path"]
    corrupt(folder / rel)
    storage_before = snapshot(s1.root)

    with pytest.raises(VerifyAbort, match="여러 개"):
        run_verify()  # 둘 다 연결되어 있으면 이름으로 골라야 함
    report = run_verify("백업1")
    assert [(p.path, p.status, p.sources) for p in report.problems] == [(f"{folder.name}/{rel}", "corrupt", ["보관1"])]

    result = run_restore("백업1")
    assert result.restored == [f"{folder.name}/{rel}"]
    assert sha(folder / rel) == sha(s1.root / rel)
    assert snapshot(s1.root) == storage_before  # 보관 드라이브는 읽기만


def test_last_report_without_rehashing(archived):
    s1 = archived
    bad = library(s1.root)[0]["rel_path"]
    corrupt(s1.root / bad)
    run_verify("보관1")
    r = last_report("보관1")
    assert [p.path for p in r.problems] == [bad]


def test_restore_requeues_failed_thumbnail(archived, register):
    """손상 때문에 썸네일을 못 만든 사진은 되살린 뒤 다시 만들도록 '대기'로 돌린다."""
    import sqlite3

    s1 = archived
    register("백업1", role="backup")
    run_backup()
    bad = library(s1.root)[0]["rel_path"]
    corrupt(s1.root / bad)
    lib = sqlite3.connect(s1.root / ".photoarchive" / "library.db")
    with lib:
        lib.execute("UPDATE files SET thumb_status='failed', thumb_error='깨짐' WHERE rel_path=?", (bad,))
    run_verify("보관1")
    assert run_restore("보관1").restored == [bad]
    assert lib.execute("SELECT thumb_status, thumb_error FROM files WHERE rel_path=?", (bad,)).fetchone() == ("pending", None)
    lib.close()
