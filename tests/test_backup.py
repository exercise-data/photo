"""Phase 6: 백업 (보관 → 백업 한 방향 복사) 테스트.

PLAN Phase 6 테스트 조건:
  - 백업 후 다시 실행하면 추가 복사 0건
  - 백업 드라이브 파일 덮어쓰기 0건, 보관 드라이브 변경 0건
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from app import backup as backup_mod
from app.backup import BackupAbort, backup_db_path, format_report, run_backup
from app.catalog import Catalog, connect, pc_catalog_path
from app.drives import rename_drive
from app.importer import start_import

NEW_COUNT = 18  # tests/test_importer.py 와 같은 가짜 샘플 기준


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file() and ".photoarchive" not in p.parts}


def library(root: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(root / ".photoarchive" / "library.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT rel_path, sha256 FROM files").fetchall()
    finally:
        conn.close()


@pytest.fixture
def archived(generated_samples, register):
    """가짜 샘플을 보관1에 가져오고, 빈 백업1을 등록한 상태."""
    src, _ = generated_samples
    s1 = register("보관1")
    start_import([src])
    b1 = register("백업1", role="backup")
    return s1, b1


def folder_of(s1, b1) -> Path:
    return b1.root / f"보관1_{s1.drive_id[:8]}"


def test_dry_run_writes_nothing(archived):
    s1, b1 = archived
    before = sorted(p.relative_to(b1.root).as_posix() for p in b1.root.rglob("*"))
    report = run_backup(dry_run=True)
    assert report.status == "preview"
    assert report.pending == NEW_COUNT
    assert report.copied == 0
    assert sorted(p.relative_to(b1.root).as_posix() for p in b1.root.rglob("*")) == before
    assert not backup_db_path(b1.root).exists()
    assert "새로 복사할 것 18개" in format_report(report)


def test_backup_copies_everything_once(archived):
    s1, b1 = archived
    storage_before = snapshot(s1.root)

    first = run_backup()
    assert first.status == "done"
    assert first.copied == NEW_COUNT
    assert not first.errors
    folder = folder_of(s1, b1)
    for row in library(s1.root):  # 같은 상대경로, 같은 내용
        assert sha(folder / row["rel_path"]) == row["sha256"]
    assert snapshot(s1.root) == storage_before  # 보관 드라이브는 그대로
    assert not list(b1.root.rglob("*.partial"))
    assert first.log_path and first.log_path.is_file()

    backup_before = snapshot(b1.root)
    second = run_backup()
    assert second.copied == 0  # 다시 실행하면 추가 복사 0건
    assert second.parts[0].backed_up == NEW_COUNT
    assert snapshot(b1.root) == backup_before

    cat = Catalog(pc_catalog_path())  # 통합 목록에도 백업 기록 + 마지막 백업 시각
    n = cat.conn.execute("SELECT COUNT(*) FROM backups WHERE backup_id=? AND kind='main'", (b1.drive_id,)).fetchone()[0]
    assert n == NEW_COUNT
    assert cat.last_backups().get(b1.drive_id)
    cat.close()


def test_never_overwrites_existing_backup_file(archived):
    s1, b1 = archived
    rel = library(s1.root)[0]["rel_path"]
    stranger = folder_of(s1, b1) / rel
    stranger.parent.mkdir(parents=True)
    stranger.write_bytes(b"someone else's file")  # 같은 이름, 다른 내용

    report = run_backup()
    assert report.copied == NEW_COUNT
    assert stranger.read_bytes() == b"someone else's file"  # 덮어쓰지 않음
    p = Path(rel)
    moved = stranger.with_name(f"{p.stem}_001{p.suffix}")
    assert moved.is_file()
    assert sha(moved) == sha(s1.root / rel)


def test_interrupt_and_resume(archived):
    s1, b1 = archived
    calls = {"n": 0}

    def stop_after_five():
        calls["n"] += 1
        return calls["n"] > 5

    first = run_backup(should_stop=stop_after_five)
    assert first.status == "interrupted"
    assert 0 < first.copied < NEW_COUNT
    second = run_backup()
    assert second.status == "done"
    assert first.copied + second.copied == NEW_COUNT
    assert not list(b1.root.rglob("*.partial"))


def test_copied_but_not_recorded_is_accepted(archived, monkeypatch):
    """복사·이름 바꾸기는 끝났는데 기록 전에 끊긴 경우: 다시 복사하지 않고 그대로 인정한다."""
    s1, b1 = archived
    real = backup_mod._record_copy
    state = {"n": 0}

    def crash_on_third(*args, **kwargs):
        state["n"] += 1
        if state["n"] == 3:
            raise KeyboardInterrupt  # 전원 차단 흉내
        return real(*args, **kwargs)

    monkeypatch.setattr(backup_mod, "_record_copy", crash_on_third)
    first = run_backup()
    assert first.status == "interrupted"
    monkeypatch.setattr(backup_mod, "_record_copy", real)
    second = run_backup()
    assert second.status == "done"
    # 같은 파일이 두 번(_001 등으로) 들어가지 않음: 백업 폴더의 파일 목록 = 보관 드라이브의 파일 목록
    assert set(snapshot(folder_of(s1, b1))) == set(snapshot(s1.root))


def test_renamed_storage_keeps_same_backup_folder(archived):
    s1, b1 = archived
    run_backup()
    rename_drive(s1.root, "가족사진")
    connect().catalog.close()  # 새 이름을 통합 목록에 반영
    report = run_backup()
    assert report.parts[0].label == "가족사진"
    assert report.parts[0].folder == f"보관1_{s1.drive_id[:8]}"
    assert report.copied == 0


def test_corrupted_storage_file_is_not_backed_up(archived):
    s1, b1 = archived
    rel = library(s1.root)[0]["rel_path"]
    target = s1.root / rel
    data = bytearray(target.read_bytes())
    data[-1] ^= 0xFF  # 비트 부패 흉내
    target.write_bytes(bytes(data))

    report = run_backup()
    assert report.copied == NEW_COUNT - 1
    assert any(r == rel and "손상 의심" in why for r, why in report.errors)
    assert not (folder_of(s1, b1) / rel).exists()
    assert not list(b1.root.rglob("*.partial"))


def test_file_gone_from_storage_stays_in_backup(archived):
    s1, b1 = archived
    run_backup()
    rel = library(s1.root)[0]["rel_path"]
    conn = sqlite3.connect(s1.root / ".photoarchive" / "library.db")  # 보관 드라이브에서 사라진 상황 흉내
    with conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM sidecars WHERE file_id=(SELECT id FROM files WHERE rel_path=?)", (rel,))
        conn.execute("DELETE FROM files WHERE rel_path=?", (rel,))
        conn.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='revision'")
    conn.close()

    report = run_backup()
    assert report.parts[0].only_in_backup == [rel]
    assert (folder_of(s1, b1) / rel).is_file()  # 백업에서는 지우지 않음
    assert "백업에만 있음 1개" in format_report(report)


def test_disconnected_storage_is_reported(archived):
    s1, b1 = archived
    s1.root.rename(s1.root.with_name("보관1_서랍속"))
    report = run_backup()
    part = report.parts[0]
    assert not part.connected
    assert part.pending_main == NEW_COUNT
    assert report.copied == 0
    assert "보관1 연결 시 백업 가능 18개" in format_report(report)


def test_no_space_stops_safely(archived, monkeypatch):
    s1, b1 = archived
    state = {"n": 0}
    real = backup_mod.copy_verified

    def counting(*args, **kwargs):
        state["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(backup_mod, "copy_verified", counting)
    monkeypatch.setattr(backup_mod, "free_space", lambda p: 0 if state["n"] >= 4 else 10**12)
    report = run_backup()
    assert report.status == "stopped_no_space"
    assert report.copied == 4
    assert not list(b1.root.rglob("*.partial"))


def test_no_backup_drive(generated_samples, register):
    register("보관1")
    with pytest.raises(BackupAbort, match="백업 드라이브"):
        run_backup()


def test_backup_records_restored_from_drive_copy(archived):
    """PC 통합 목록을 잃어도 드라이브의 사본으로 백업 기록이 되살아난다."""
    s1, b1 = archived
    run_backup()
    for f in pc_catalog_path().parent.glob("catalog.db*"):
        f.unlink()
    session = connect(extra_paths=[s1.root, b1.root])
    n = session.catalog.conn.execute("SELECT COUNT(*) FROM backups WHERE kind='main'").fetchone()[0]
    assert n == NEW_COUNT
    session.catalog.close()
    assert run_backup().copied == 0


# ── 타임라인 연결 (정보 패널의 백업 여부, '백업 안 된 것만' 필터) ──


def test_timeline_shows_backup_state(archived):
    from fastapi.testclient import TestClient

    from app import api

    s1, b1 = archived
    rows = library(s1.root)
    calls = {"n": 0}

    def stop_after_five():
        calls["n"] += 1
        return calls["n"] > 5

    run_backup(should_stop=stop_after_five)  # 5개만 백업된 상태
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        everything = c.get("/api/items", params={"limit": 1000}).json()["items"]
        unbacked = c.get("/api/items", params={"limit": 1000, "unbacked": "true"}).json()["items"]
        assert len(everything) == NEW_COUNT
        assert len(unbacked) == NEW_COUNT - 5
        assert c.get("/api/days", params={"unbacked": "true"}).json()["total"] == NEW_COUNT - 5
        backed = next(i for i in everything if i["id"] not in {u["id"] for u in unbacked})
        detail = c.get(f"/api/item/{backed['id']}").json()
        assert [b["label"] for b in detail["backups"]] == ["백업1"]
        assert c.get(f"/api/item/{unbacked[0]['id']}").json()["backups"] == []
    assert len(rows) == NEW_COUNT
