"""드라이브 연결이 끊기거나 파일 하나를 읽지 못할 때 (2026-12 실제로 겪은 일: 외장하드 세 개가 한꺼번에 빠짐).

원칙:
- 파일 하나만 읽지 못하면 그 파일만 '오류'로 적고 나머지는 계속한다.
- 원본·보관·백업 드라이브 자체가 사라지면 그 자리에서 멈춘다. 남은 파일을 '오류'·'누락'으로 잘못 적지 않고,
  다시 연결한 뒤 이어하기(다시 실행)로 마저 끝낼 수 있어야 한다.

드라이브가 '빠진' 상태는 두 가지로 흉내 낸다.
- 원본: 임시 폴더 이름을 실제로 바꾼다 (열린 파일이 없어 Windows에서도 가능).
- 보관·백업: 그 안의 DB가 열려 있어 폴더 이름을 바꿀 수 없으므로, '드라이브가 보이는지' 검사와 읽기·쓰기를
  일부러 실패하게 바꾼다.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path

import pytest

from app import backup as backup_mod
from app import importer as importer_mod
from app import verify as verify_mod
from app.backup import run_backup
from app.config import app_data_dir
from app.db import open_jobs, unfinished_jobs
from app.importer import ImportAbort, resume_import, start_import
from app.verify import run_verify

from tests.test_backup import library

NEW_COUNT = 18  # tests/test_importer.py 와 같은 가짜 샘플 기준 (중복 1, 0바이트 1 제외)


def item_errors(report) -> list:
    """파일별 오류 (가짜 샘플의 '0바이트 파일' 안내처럼 탐색 단계의 알림은 빼고)."""
    return [e for e in report.errors if "0바이트" not in e[1]]


def media_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() and ".photoarchive" not in p.parts]


def duplicate_pair(src: Path) -> tuple[Path, Path]:
    """가짜 샘플 안의 내용이 같은 두 파일."""
    seen: dict[str, Path] = {}
    for p in sorted(src.rglob("*")):
        if p.is_file() and p.stat().st_size:
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            if h in seen:
                return seen[h], p
            seen[h] = p
    raise AssertionError("가짜 샘플에 중복 파일이 없습니다")


@pytest.fixture
def own_src(generated_samples, tmp_path) -> Path:
    """이름을 바꿔도 되는 이 테스트 전용 원본 사본."""
    src, _ = generated_samples
    dest = tmp_path / "card"
    shutil.copytree(src, dest)
    return dest


def fail_reading(monkeypatch, bad: set[Path]) -> None:
    """이 파일들만 읽기 오류 (나쁜 섹터 흉내). 해시 계산·복사 모두."""
    real_hash, real_copy = importer_mod.sha256_file, importer_mod.copy_with_hash

    def sha256_file(path):
        if Path(path) in bad:
            raise OSError(22, "Invalid argument")
        return real_hash(path)

    def copy_with_hash(src, dest):
        if Path(src) in bad:
            raise OSError(22, "Invalid argument")
        return real_copy(src, dest)

    monkeypatch.setattr(importer_mod, "sha256_file", sha256_file)
    monkeypatch.setattr(importer_mod, "copy_with_hash", copy_with_hash)


# ── 미리보기 ─────────────────────────────────────────────


def test_preview_skips_unreadable_file_and_keeps_counts(own_src, register, monkeypatch):
    register("보관1")
    first, second = duplicate_pair(own_src)
    fail_reading(monkeypatch, {first})  # 먼저 '신규'로 센 뒤 짝이 나타날 때 읽기 실패가 드러나는 쪽

    report = start_import([own_src], dry_run=True)
    assert report.status == "preview"
    assert [why for rel, why in report.errors if why.startswith("읽을 수 없음")] != []
    assert any(Path(rel).name == first.name for rel, why in report.errors)
    # 읽지 못한 쪽은 빠지고 짝이 대신 신규가 된다: 신규 수는 그대로, 중복 1개가 줄어든다
    assert (report.new, report.duplicate_total) == (NEW_COUNT, 0)


def test_preview_stops_when_source_drive_disappears(own_src, register, monkeypatch):
    register("보관1")
    first, _ = duplicate_pair(own_src)
    fail_reading(monkeypatch, {first})
    monkeypatch.setattr(importer_mod, "drive_alive", lambda path: Path(path) != own_src)
    with pytest.raises(ImportAbort, match="연결이 끊겼습니다"):
        start_import([own_src], dry_run=True)


# ── 가져오기 ─────────────────────────────────────────────


def test_import_continues_past_unreadable_file(own_src, register, monkeypatch):
    s1 = register("보관1")
    first, second = duplicate_pair(own_src)
    fail_reading(monkeypatch, {first})

    report = start_import([own_src])
    assert report.status == "done"
    assert [Path(rel).name for rel, why in report.errors if "읽기·쓰기 오류" in why] == [first.name]
    assert report.new == NEW_COUNT  # 짝(second)이 대신 들어감
    assert len(library(s1.root)) == NEW_COUNT
    assert not list(s1.root.rglob("*.partial"))


def test_source_unplugged_mid_import_then_resume(own_src, register):
    s1 = register("보관1")
    moved = own_src.with_name("card_빠짐")
    state = {"n": 0}

    def unplug_after_three(phase, n, total, *rest, **kw):
        if phase == "copy" and n == 3 and state["n"] == 0:
            state["n"] = 1
            own_src.rename(moved)  # SD카드를 뽑은 것처럼

    first = start_import([own_src], progress=unplug_after_three)
    assert first.status == "source_missing"
    assert item_errors(first) == [] and first.remaining > 0  # 남은 파일을 '오류'로 적지 않음

    moved.rename(own_src)  # 다시 꽂음
    second = resume_import()
    assert second.status == "done" and second.job_id == first.job_id
    assert second.new == NEW_COUNT and item_errors(second) == []
    assert len(library(s1.root)) == NEW_COUNT


def test_storage_unplugged_mid_copy_then_resume(own_src, register, monkeypatch):
    s1 = register("보관1")
    real_copy, real_alive = importer_mod.copy_with_hash, importer_mod.drive_alive
    state = {"copies": 0, "gone": False}

    def copy_with_hash(src, dest):
        state["copies"] += 1
        if state["copies"] == 4:
            state["gone"] = True  # 네 번째 복사 도중 보관 드라이브가 빠짐
        if state["gone"]:
            raise OSError(22, "Invalid argument")
        return real_copy(src, dest)

    monkeypatch.setattr(importer_mod, "copy_with_hash", copy_with_hash)
    monkeypatch.setattr(importer_mod, "drive_alive",
                        lambda path: not (state["gone"] and Path(path) == s1.root) and real_alive(path))
    first = start_import([own_src])
    assert first.status == "storage_missing"
    assert item_errors(first) == [] and first.remaining > 0
    assert first.log_path is not None and first.log_path.is_relative_to(app_data_dir())  # 기록은 PC 쪽에

    state["gone"] = False  # 다시 연결
    second = resume_import()
    assert second.status == "done" and second.new == NEW_COUNT and item_errors(second) == []
    assert len(library(s1.root)) == NEW_COUNT
    assert len(media_files(s1.root)) == NEW_COUNT + 1  # 사이드카 1 — 중복 사본 없음
    assert not list(s1.root.rglob("*.partial"))


def test_unexpected_error_leaves_job_resumable(own_src, register, monkeypatch):
    s1 = register("보관1")
    real_one = importer_mod._import_one
    state = {"n": 0}

    def flaky(*args, **kw):
        state["n"] += 1
        if state["n"] == 2:
            raise RuntimeError("예상 못 한 오류")
        return real_one(*args, **kw)

    monkeypatch.setattr(importer_mod, "_import_one", flaky)
    with pytest.raises(RuntimeError):
        start_import([own_src])
    jobs = open_jobs(app_data_dir())
    try:
        assert [j["status"] for j in unfinished_jobs(jobs)] == ["interrupted"]  # '완료'로 적히면 이어하기가 안 됨
    finally:
        jobs.close()
    monkeypatch.setattr(importer_mod, "_import_one", real_one)
    assert resume_import().status == "done"
    assert len(library(s1.root)) == NEW_COUNT


# ── 점검 ─────────────────────────────────────────────────


def verify_statuses(root: Path) -> list[str | None]:
    conn = sqlite3.connect(root / ".photoarchive" / "library.db")
    try:
        return [r[0] for r in conn.execute("SELECT verify_status FROM files UNION ALL SELECT verify_status FROM sidecars")]
    finally:
        conn.close()


def test_verify_stops_without_marking_missing_when_drive_unplugged(own_src, register, monkeypatch):
    s1 = register("보관1")
    start_import([own_src])
    real_alive = verify_mod.drive_alive
    state = {"checks": 0}

    def alive(path):
        if Path(path) == s1.root:
            state["checks"] += 1
            return state["checks"] <= 3  # 세 파일을 점검한 뒤 빠짐
        return real_alive(path)

    monkeypatch.setattr(verify_mod, "drive_alive", alive)
    first = run_verify("보관1")
    assert first.status == "drive_missing" and first.problems == []
    assert set(verify_statuses(s1.root)) <= {None, "ok"}  # '누락'·'손상'으로 잘못 적지 않음

    monkeypatch.setattr(verify_mod, "drive_alive", real_alive)
    second = run_verify("보관1")
    assert second.status == "done" and second.problems == []
    assert second.ok == second.total >= NEW_COUNT


def test_verify_marks_unreadable_file_as_corrupt(own_src, register, monkeypatch):
    s1 = register("보관1")
    start_import([own_src])
    bad = s1.root / library(s1.root)[0]["rel_path"]
    real_hash = verify_mod.sha256_file
    monkeypatch.setattr(verify_mod, "sha256_file",
                        lambda p: (_ for _ in ()).throw(OSError(22, "Invalid argument")) if Path(p) == bad else real_hash(p))
    report = run_verify("보관1")
    assert report.status == "done"
    assert [(p.path, p.status) for p in report.problems] == [(bad.relative_to(s1.root).as_posix(), "corrupt")]


# ── 백업 ─────────────────────────────────────────────────


def test_backup_drive_unplugged_then_rerun(own_src, register, monkeypatch):
    register("보관1")
    start_import([own_src])
    b1 = register("백업1", role="backup")
    real_alive = backup_mod.drive_alive
    state = {"copies": 0}
    real_copy = backup_mod.copy_verified

    def copy_verified(*a, **kw):
        state["copies"] += 1
        return real_copy(*a, **kw)

    monkeypatch.setattr(backup_mod, "copy_verified", copy_verified)
    monkeypatch.setattr(backup_mod, "drive_alive",
                        lambda path: not (Path(path) == b1.root and state["copies"] >= 3) and real_alive(path))
    first = run_backup()
    assert first.status == "backup_missing"
    assert sum(len(p.errors) for p in first.parts) == 0  # 남은 파일을 '실패'로 적지 않음
    assert first.log_path is not None and first.log_path.is_relative_to(app_data_dir())

    monkeypatch.setattr(backup_mod, "drive_alive", real_alive)
    second = run_backup()
    assert second.status == "done"
    assert sum(len(p.errors) for p in second.parts) == 0
    assert sum(p.copied for p in first.parts) + sum(p.copied for p in second.parts) == NEW_COUNT
    third = run_backup()
    assert sum(p.copied for p in third.parts) == 0  # 이어서 끝났으면 더 복사할 것 없음
