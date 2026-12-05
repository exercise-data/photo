"""끊겼다가 이어할 때 직전 복사본 다시 확인.

드라이브 연결이 끊기는 순간 Windows가 마지막 몇 초 동안 쓴 내용을 잃을 수 있다 (2026-12 실제 기록: '쓰기 지연 실패').
- 가져오기 이어하기: 이 작업에서 마지막으로 복사한 파일 몇 개를 다시 읽고, 다르거나 없으면 원본에서 다시 복사한다.
  손상본은 지우지 않고 격리한다. 원본이 없으면 알리기만 하고 아무것도 옮기지 않는다.
- 이름까지 바꿨는데 기록 전에 끊긴 복사본('복사 중')이 내용을 잃었으면 격리하고 같은 이름으로 다시 복사한다.
- 백업: 지난번 백업이 끊긴 채 끝났으면 직전 사본을 확인하고, 다르면 격리한 뒤 이번 백업에서 다시 복사한다.

'잃은 내용'은 복사본의 바이트를 직접 바꾸거나 지워서 흉내 낸다.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path

import pytest

from app import backup as backup_mod
from app import importer as importer_mod
from app.backup import backup_db_path, format_report, run_backup
from app.config import app_data_dir
from app.db import open_jobs
from app.importer import format_report as import_report_text
from app.importer import resume_import, start_import

from tests.test_backup import library

NEW_COUNT = 18


@pytest.fixture
def own_src(generated_samples, tmp_path) -> Path:
    src, _ = generated_samples
    dest = tmp_path / "card"
    shutil.copytree(src, dest)
    return dest


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def damage(p: Path) -> None:
    """복사본 내용을 잃은 것처럼 (앞부분이 0으로)."""
    data = bytearray(p.read_bytes())
    data[:64] = bytes(64)
    p.write_bytes(bytes(data))


def copied_items(job_id: int) -> list[sqlite3.Row]:
    """마지막으로 복사한 것부터."""
    jobs = open_jobs(app_data_dir())
    try:
        return jobs.execute("SELECT * FROM import_items WHERE job_id=? AND status='copied' ORDER BY seq DESC",
                            (job_id,)).fetchall()
    finally:
        jobs.close()


def all_match_library(root: Path) -> bool:
    return all((root / r["rel_path"]).is_file() and sha(root / r["rel_path"]) == r["sha256"] for r in library(root))


def quarantined(root: Path) -> list[Path]:
    q = root / ".photoarchive" / "quarantine"
    return sorted(q.iterdir()) if q.is_dir() else []


def stop_storage_after(monkeypatch, root: Path, copies: int) -> dict:
    """복사를 copies번 마친 뒤 보관 드라이브가 빠진 것처럼. state['gone']=False 로 다시 연결."""
    real_copy, real_alive = importer_mod.copy_with_hash, importer_mod.drive_alive
    state = {"copies": 0, "gone": False, "armed": True}

    def copy_with_hash(src, dest):
        if state["gone"]:
            raise OSError(22, "Invalid argument")
        state["copies"] += 1
        if state["armed"] and state["copies"] > copies:
            state["gone"], state["armed"] = True, False  # 한 번만 빠짐
            raise OSError(22, "Invalid argument")
        return real_copy(src, dest)

    monkeypatch.setattr(importer_mod, "copy_with_hash", copy_with_hash)
    monkeypatch.setattr(importer_mod, "drive_alive",
                        lambda path: not (state["gone"] and Path(path) == root) and real_alive(path))
    return state


# ── 가져오기 ─────────────────────────────────────────────


def test_resume_repairs_lost_recent_copies(own_src, register, monkeypatch):
    s1 = register("보관1")
    state = stop_storage_after(monkeypatch, s1.root, 6)
    first = start_import([own_src])
    assert first.status == "storage_missing"
    last, before = copied_items(first.job_id)[:2]
    damage(s1.root / last["dest_rel"])  # 마지막 복사본은 내용을 잃고
    (s1.root / before["dest_rel"]).unlink()  # 그 앞 것은 이름째 사라짐

    state["gone"] = False
    second = resume_import()
    assert second.status == "done" and second.new == NEW_COUNT
    assert all_match_library(s1.root)  # 둘 다 원본에서 다시 복사됨 (같은 이름 그대로)
    assert len(library(s1.root)) == NEW_COUNT
    assert len(quarantined(s1.root)) == 1 and quarantined(s1.root)[0].name.endswith(Path(last["dest_rel"]).name)
    text = " / ".join(second.warnings)
    assert "기록과 달라 원본에서 다시 복사" in text and "없어 원본에서 다시 복사" in text
    assert "다시 복사" in import_report_text(second)
    assert not list(s1.root.rglob("*.restoring")) and not list(s1.root.rglob("*.partial"))


def test_resume_without_source_only_warns(own_src, register, monkeypatch):
    s1 = register("보관1")
    moved = own_src.with_name("card_빠짐")
    calls = {"n": 0}

    def unplug_after_four(phase, n, total, *rest, **kw):
        if phase == "copy" and n == 4 and calls["n"] == 0:
            calls["n"] = 1
            own_src.rename(moved)

    first = start_import([own_src], progress=unplug_after_four)
    assert first.status == "source_missing"
    last = copied_items(first.job_id)[0]
    target = s1.root / last["dest_rel"]
    damage(target)
    damaged = target.read_bytes()

    second = resume_import()  # 원본은 아직 빠진 채
    assert second.status == "source_missing"
    assert any("기록과 다릅니다" in w for w in second.warnings)
    assert target.read_bytes() == damaged and quarantined(s1.root) == []  # 원본이 없으면 아무것도 옮기지 않음

    moved.rename(own_src)
    third = resume_import()
    assert third.status == "done" and all_match_library(s1.root)
    assert len(quarantined(s1.root)) == 1


def test_renamed_but_unrecorded_copy_that_lost_content(own_src, register, monkeypatch):
    """이름은 바꿨는데 기록 전에 끊긴 복사본('복사 중')이 내용을 잃었으면 격리하고 같은 이름으로 다시 복사."""
    s1 = register("보관1")
    real_finish, real_alive = importer_mod._finish, importer_mod.drive_alive
    state = {"n": 0, "gone": False}

    def finish(*a, **kw):
        state["n"] += 1
        if state["n"] == 3:
            state["gone"] = True
            raise OSError(22, "Invalid argument")  # 복사·이름 바꾸기는 끝났고 기록하려는 순간 빠짐
        return real_finish(*a, **kw)

    monkeypatch.setattr(importer_mod, "_finish", finish)
    monkeypatch.setattr(importer_mod, "drive_alive",
                        lambda path: not (state["gone"] and Path(path) == s1.root) and real_alive(path))
    first = start_import([own_src])
    assert first.status == "storage_missing"
    jobs = open_jobs(app_data_dir())
    try:
        copying = jobs.execute("SELECT * FROM import_items WHERE status='copying'").fetchone()
    finally:
        jobs.close()
    target = s1.root / copying["dest_rel"]
    assert target.is_file()
    damage(target)

    state["gone"] = False
    second = resume_import()
    assert second.status == "done" and second.new == NEW_COUNT
    assert all_match_library(s1.root) and len(library(s1.root)) == NEW_COUNT
    assert copying["dest_rel"] in {r["rel_path"] for r in library(s1.root)}  # _001 없이 같은 이름
    assert len(quarantined(s1.root)) == 1


def test_new_import_does_not_recheck(own_src, register):
    register("보관1")
    phases = []
    report = start_import([own_src], progress=lambda phase, *a, **kw: phases.append(phase))
    assert report.status == "done" and "recheck" not in phases and report.warnings == []


def test_clean_resume_reports_nothing(own_src, register, monkeypatch):
    s1 = register("보관1")
    state = stop_storage_after(monkeypatch, s1.root, 5)
    assert start_import([own_src]).status == "storage_missing"
    state["gone"] = False
    phases = []
    second = resume_import(progress=lambda phase, *a, **kw: phases.append(phase))
    assert second.status == "done" and second.warnings == []
    assert "recheck" in phases and quarantined(s1.root) == []


# ── 백업 ─────────────────────────────────────────────────


def backup_meta(root: Path, key: str) -> str | None:
    conn = sqlite3.connect(backup_db_path(root))
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def last_backup_copies(root: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(backup_db_path(root))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM copies ORDER BY rowid DESC").fetchall()
    finally:
        conn.close()


def test_backup_rerun_rechecks_after_drive_loss(own_src, register, monkeypatch):
    register("보관1")
    start_import([own_src])
    b1 = register("백업1", role="backup")
    real_alive, real_copy = backup_mod.drive_alive, backup_mod.copy_verified
    state = {"copies": 0}

    def copy_verified(*a, **kw):
        state["copies"] += 1
        return real_copy(*a, **kw)

    monkeypatch.setattr(backup_mod, "copy_verified", copy_verified)
    monkeypatch.setattr(backup_mod, "drive_alive",
                        lambda path: not (Path(path) == b1.root and state["copies"] >= 4) and real_alive(path))
    first = run_backup()
    assert first.status == "backup_missing"
    assert backup_meta(b1.root, "copy_open") == "1"
    last = last_backup_copies(b1.root)[0]
    damage(b1.root / last["backup_rel"])

    monkeypatch.setattr(backup_mod, "drive_alive", real_alive)
    second = run_backup()
    assert second.status == "done"
    assert len(second.notes) == 1 and "기록과 달라" in second.notes[0]
    assert "직전 사본을 다시 확인" in format_report(second)
    rows = last_backup_copies(b1.root)
    assert all(sha(b1.root / r["backup_rel"]) == r["sha256"] for r in rows)
    assert last["backup_rel"] in {r["backup_rel"] for r in rows}  # 같은 자리에 다시 복사
    assert len(quarantined(b1.root)) == 1
    assert backup_meta(b1.root, "copy_open") == "0"

    called = []
    monkeypatch.setattr(backup_mod, "recheck_recent", lambda *a: called.append(1) or [])
    third = run_backup()  # 깨끗이 끝난 뒤에는 다시 확인하지 않음
    assert third.status == "done" and third.notes == [] and called == []
