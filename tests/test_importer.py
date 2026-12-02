"""Phase 2: 가져오기 (복사·검증·정리·중복·이어하기·여러 드라이브) 테스트.

PLAN Phase 2 완료 조건:
  1. 샘플 폴더를 테스트용 보관 드라이브로 가져와 구조가 규칙과 일치
  2. 같은 폴더를 두 번 가져오면 두 번째는 전부 "중복"
  3. 가져오기 도중 중단 후 재실행 시 남은 파일만 처리, 깨진 파일 없음
  4. 보관1을 분리한 상태에서 보관2로 가져오면 전부 "중복(보관1에 있음)"
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from app import importer
from app.catalog import Catalog, connect, pc_catalog_path
from app.config import app_data_dir
from app.db import open_jobs, pending_items, update_item
from app.importer import ImportAbort, resume_import, start_import, target_parts

NEW_COUNT = 18  # 가짜 샘플 중 새로 들어갈 파일 수 (중복 1, 0바이트 1 제외)

EXPECTED_PATHS = {
    "camera/DCIM/100MSDCF/DSC00001.JPG": "2025/2025-05/2025-05-05_102030.jpg",
    "camera/DCIM/100MSDCF/BURST_B.JPG": "2025/2025-05/2025-05-05_110000.jpg",  # 서브초 0.10 → 먼저
    "camera/DCIM/100MSDCF/BURST_A.JPG": "2025/2025-05/2025-05-05_110000_001.jpg",  # 서브초 0.55
    "camera/DCIM/100MSDCF/DSC00011.JPG": "2025/2025-05/2025-05-05_120000.jpg",  # 서브초 없음 → 파일명 순
    "camera/DCIM/100MSDCF/DSC00012.JPG": "2025/2025-05/2025-05-05_120000_001.jpg",
    "camera/DCIM/100MSDCF/DSC00020.JPG": "2025/2025-05/2025-05-07_080000.jpg",
    "camera/DCIM/100MSDCF/DSC00040.JPG": "_미확인날짜/DSC00040.jpg",
    "phone/DCIM/Camera/PXL_20250612_101112345.jpg": "2025/2025-06/2025-06-12_191112.jpg",
    "phone/Pictures/Screenshots/Screenshot_20250613-201000.png": "2025/2025-06/2025-06-13_201000.png",
    "phone/DCIM/Camera/VID_20250701_103000.mp4": "2025/2025-07/2025-07-01_103000.mp4",
    "sony_card/PRIVATE/AVCHD/BDMV/STREAM/00000.MTS": "2025/2025-11/2025-11-30_120000.mts",
    "가족 여행/바닷가 사진.jpg": "2025/2025-08/2025-08-15_153000.jpg",
}


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def media_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file() and ".photoarchive" not in p.parts)


def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


def library_rows(root: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(root / ".photoarchive" / "library.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM files").fetchall()
    finally:
        conn.close()


# ── 완료 조건 1·2 ────────────────────────────────────────


def test_import_follows_naming_rules(generated_samples, register):
    src, _ = generated_samples
    s1 = register("보관1")
    report = start_import([src], "가짜샘플")

    assert report.status == "done"
    assert (report.new, report.duplicate_total, report.unknown_date) == (NEW_COUNT, 1, 1)
    assert [Path(p).name for p, _ in report.errors] == ["empty.jpg"]
    assert [Path(p).name for p in report.orphan_sidecars] == ["DSC00099.XMP"]

    rows = {Path(r["original_path"]).relative_to(src).as_posix(): r for r in library_rows(s1.root)}
    assert len(rows) == NEW_COUNT
    for original, expected in EXPECTED_PATHS.items():
        assert rows[original]["rel_path"] == expected, original
        dest = s1.root / expected
        assert sha(dest) == sha(src / original) == rows[original]["sha256"]  # 한 바이트도 다르지 않음
        assert int(dest.stat().st_mtime) == int((src / original).stat().st_mtime)  # 수정일 보존
    # 사이드카: 본 파일 새 이름에 확장자만 바꿔서
    assert (s1.root / "2025/2025-05/2025-05-07_080000.xmp").read_text(encoding="utf-8").startswith("<x:xmpmeta")
    # 깨진 임시 파일 없음, 통합 목록에도 같은 수
    assert not list(s1.root.rglob("*.partial"))
    assert len(media_files(s1.root)) == NEW_COUNT + 1  # + 사이드카
    cat = Catalog(pc_catalog_path())
    assert cat.count_files(s1.drive_id) == NEW_COUNT
    cat.close()
    assert report.log_path and report.log_path.is_file()


def test_second_import_is_all_duplicates(generated_samples, register):
    src, _ = generated_samples
    s1 = register("보관1")
    start_import([src])
    before = snapshot(s1.root)
    report = start_import([src])
    assert (report.new, report.duplicate_total) == (0, NEW_COUNT + 1)
    after = snapshot(s1.root)
    # 사진 파일은 하나도 늘거나 바뀌지 않음 (프로그램 폴더의 DB·로그만 갱신)
    assert {k: v for k, v in after.items() if not k.startswith(".photoarchive")} == {
        k: v for k, v in before.items() if not k.startswith(".photoarchive")
    }


def test_originals_never_change(generated_samples, register):
    src, _ = generated_samples
    register("보관1")
    before = snapshot(src)
    start_import([src])
    assert snapshot(src) == before


# ── 미리보기·시작 조건 ───────────────────────────────────


def test_dry_run_writes_nothing_to_drive(generated_samples, register):
    src, _ = generated_samples
    s1 = register("보관1")
    before = snapshot(s1.root)
    report = start_import([src], dry_run=True)
    assert report.status == "preview"
    assert (report.new, report.duplicate_total, report.unknown_date) == (NEW_COUNT, 1, 1)
    assert ("camera/DCIM/100MSDCF/BURST_A.JPG", "2025/2025-05/2025-05-05_110000_001.jpg") in report.samples
    assert snapshot(s1.root) == before  # 보조 파일(-wal, -shm)조차 생기지 않음


def test_no_storage_registered(generated_samples, tmp_path):
    src, _ = generated_samples
    with pytest.raises(ImportAbort, match="등록된 보관 드라이브가 없습니다"):
        start_import([src])
    report = start_import([src], dry_run=True)  # 미리보기는 가능 (경고와 함께)
    assert report.new == NEW_COUNT and report.warnings


def test_disconnected_storage_and_sd_card_untouched(generated_samples, register, tmp_path):
    """보관 드라이브가 빠진 상태에서 SD카드만 있으면, SD카드를 보관 드라이브로 착각하지 않는다 (PRD S9)."""
    src, _ = generated_samples
    s1 = register("보관1")
    s1.root.rename(s1.root.with_name("보관1_분리됨"))
    card = tmp_path / "sdcard"
    shutil.copytree(src / "camera", card)
    before = snapshot(card)
    with pytest.raises(ImportAbort, match="보관1"):
        start_import([card])
    assert snapshot(card) == before
    assert not (card / ".photoarchive").exists()


def test_source_inside_storage_refused(register):
    s1 = register("보관1")
    (s1.root / "inbox").mkdir()
    with pytest.raises(ImportAbort, match="겹칩니다"):
        start_import([s1.root / "inbox"])


# ── 완료 조건 3: 중단·이어하기 ────────────────────────────


def test_interrupt_and_resume(generated_samples, register):
    src, _ = generated_samples
    s1 = register("보관1")
    calls = {"n": 0}

    def stop_after_five():
        calls["n"] += 1
        return calls["n"] > 5

    first = start_import([src], should_stop=stop_after_five)
    assert first.status == "interrupted"
    assert first.new + first.duplicate_total == 5 and first.remaining > 0  # 5개 처리 후 멈춤

    second = resume_import()
    assert second.status == "done" and second.job_id == first.job_id
    assert second.new == NEW_COUNT and second.remaining == 0
    assert len(library_rows(s1.root)) == NEW_COUNT
    assert len(media_files(s1.root)) == NEW_COUNT + 1
    assert not list(s1.root.rglob("*.partial"))


def test_recovers_after_power_cut(generated_samples, register):
    """전원 차단 흉내: (A) 쓰다 만 임시 파일, (B) 이름은 바뀌었지만 DB 기록 전 — 두 경우 모두 이어하기로 복구."""
    src, _ = generated_samples
    s1 = register("보관1")
    calls = {"n": 0}
    first = start_import([src], should_stop=lambda: (calls.__setitem__("n", calls["n"] + 1) or calls["n"] > 3))
    assert first.status == "interrupted"

    jobs = open_jobs(app_data_dir())
    a, b = pending_items(jobs, first.job_id)[:2]
    for item in (a, b):
        plan = json.loads(item["plan"])
        folder, base = target_parts(plan)
        rel = f"{folder}/{base}{Path(plan['name']).suffix.lower()}"
        update_item(jobs, item["id"], status="copying", drive_id=s1.drive_id, dest_rel=rel)
        dest = s1.root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if item is a:
            dest.with_name(dest.name + ".partial").write_bytes(b"half-written")  # (A)
        else:
            shutil.copyfile(item["source_path"], dest)  # (B) 완성본은 있으나 기록 없음
            b_rel = rel
    jobs.close()

    report = resume_import()
    assert report.status == "done" and report.new == NEW_COUNT
    assert not list(s1.root.rglob("*.partial"))
    rows = library_rows(s1.root)
    assert len(rows) == NEW_COUNT and len(media_files(s1.root)) == NEW_COUNT + 1  # 중복 사본 없음
    assert sum(1 for r in rows if r["rel_path"] == b_rel) == 1  # (B)는 그대로 인정되어 1번만 기록


# ── 완료 조건 4: 여러 보관 드라이브 ───────────────────────


def test_duplicates_detected_on_disconnected_drive(generated_samples, register):
    src, _ = generated_samples
    s1 = register("보관1")
    start_import([src])
    s1.root.rename(s1.root.with_name("보관1_서랍속"))  # 보관1 분리
    s2 = register("보관2", activate=True)

    report = start_import([src])
    assert report.storage_label == "보관2"
    assert report.new == 0
    assert report.duplicates == {"보관1": NEW_COUNT + 1}
    assert media_files(s2.root) == []


def test_no_space_stops_safely_then_continues_on_new_drive(generated_samples, register, monkeypatch):
    src, _ = generated_samples
    s1 = register("보관1")
    state = {"copies": 0}
    real_copy = importer.copy_verified

    def counting_copy(*args, **kwargs):
        state["copies"] += 1
        return real_copy(*args, **kwargs)

    monkeypatch.setattr(importer, "copy_verified", counting_copy)
    # 보관1은 6개 복사한 뒤 '가득 참', 다른 드라이브는 넉넉함
    monkeypatch.setattr(importer, "free_space", lambda p: 0 if Path(p) == s1.root and state["copies"] >= 6 else 10**12)

    first = start_import([src])
    assert first.status == "stopped_no_space"
    assert not list(s1.root.rglob("*.partial"))
    n1 = len(library_rows(s1.root))
    assert 0 < n1 < NEW_COUNT

    s2 = register("보관2", activate=True)
    second = resume_import()
    assert second.status == "done"
    assert n1 + len(library_rows(s2.root)) == NEW_COUNT
    cat = Catalog(pc_catalog_path())
    assert cat.count_files() == NEW_COUNT
    cat.close()


# ── 그 밖의 안전장치 ─────────────────────────────────────


def test_fat32_skips_files_over_limit(generated_samples, register, monkeypatch):
    src, _ = generated_samples
    s1 = register("보관1")
    monkeypatch.setattr(importer, "get_filesystem", lambda p: "FAT32")
    monkeypatch.setattr(importer, "FAT32_MAX_FILE", 2000)  # 4GB 대신 2KB로 줄여서 흉내
    report = start_import([src])
    big = [p for p, why in report.errors if "FAT32" in why]
    assert big
    copied = {r["original_name"] for r in library_rows(s1.root)}
    assert not any(Path(p).name in copied for p in big)


def test_verification_failure_is_quarantined(generated_samples, register, monkeypatch):
    src, _ = generated_samples
    s1 = register("보관1")
    real = importer.sha256_file
    monkeypatch.setattr(importer, "sha256_file", lambda p: "0" * 64 if str(p).endswith(".partial") else real(p))
    report = start_import([src])
    assert report.new == 0
    assert any("검증 실패" in why for _, why in report.errors)
    assert media_files(s1.root) == []  # 정상 위치에는 아무것도 없음
    assert list((s1.root / ".photoarchive" / "quarantine").iterdir())  # 격리됨
    assert not list(s1.root.rglob("*.partial"))


def test_cli_dry_run_and_import(generated_samples, register, capsys):
    src, _ = generated_samples
    register("보관1")
    assert importer.main(["--src", str(src), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "미리보기" in out and f"신규 {NEW_COUNT}개" in out
    assert importer.main(["--src", str(src), "--label", "샘플"]) == 0
    assert "[완료]" in capsys.readouterr().out
