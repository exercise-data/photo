"""백업 대상 보관 드라이브 지정 (PRD F9.1) 과 드라이브 화면의 마지막 백업·점검 표시 (PRD F8.4).

- 기본은 '전체' (나중에 등록하는 보관 드라이브도 포함).
- 대상에서 뺀 보관 드라이브는 그 백업 드라이브에 새로 복사하지 않는다. 이미 복사해 둔 사본은 지우지 않는다.
- 설정의 기준은 백업 드라이브의 backup.db, 통합 목록에 사본 (PC 목록을 잃어도 되살아남).
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import api
from app.backup import BackupAbort, backup_db_path, format_report, main as backup_main, run_backup, set_targets
from app.catalog import Catalog, connect, pc_catalog_path
from app.importer import start_import
from app.verify import run_verify

H = {"X-PhotoArchive": "1"}
NEW_COUNT = 18  # 가짜 샘플 기준 (tests/test_importer.py)
EXTRA = 3


def media_jpgs(src: Path) -> list[Path]:
    """카메라 폴더의 사진 (가짜 샘플은 1KB 안팎, 확장자는 대문자)."""
    return sorted(p for p in (src / "camera").rglob("*") if p.suffix.lower() == ".jpg")


@pytest.fixture
def two_storages(generated_samples, register, tmp_path):
    """보관1(가짜 샘플 18개) + 보관2(내용이 다른 사진 3개) + 빈 백업1."""
    src, _ = generated_samples
    s1 = register("보관1")
    start_import([src])
    card2 = tmp_path / "card2"
    card2.mkdir()
    for i, p in enumerate(media_jpgs(src)[:EXTRA]):
        data = p.read_bytes() + f"extra-{i}".encode()  # JPEG 뒤에 붙은 바이트는 무시됨 → 내용만 다른 사진
        (card2 / f"other_{i}.jpg").write_bytes(data)
    s2 = register("보관2", activate=True)
    report = start_import([card2])
    assert report.new == EXTRA
    b1 = register("백업1", role="backup")
    return s1, s2, b1


def copied_by_storage(report) -> dict[str, int]:
    return {p.label: p.copied for p in report.parts}


def test_default_is_all_storages(two_storages):
    report = run_backup()
    assert copied_by_storage(report) == {"보관1": NEW_COUNT, "보관2": EXTRA}
    assert report.excluded == []


def test_excluded_storage_is_not_copied_then_included_again(two_storages):
    s1, s2, b1 = two_storages
    assert set_targets("백업1", [s1.drive_id]) == [s1.drive_id]
    report = run_backup()
    assert copied_by_storage(report) == {"보관1": NEW_COUNT}
    assert report.excluded == ["보관2"]
    assert "백업 대상 아님" in format_report(report) and "보관2" in format_report(report)
    assert not (b1.root / f"보관2_{s2.drive_id[:8]}").exists()

    preview = run_backup(dry_run=True)  # 미리보기도 같은 대상
    assert preview.pending == 0 and preview.excluded == ["보관2"]

    assert set_targets("백업1", None) is None  # 다시 전체로
    report = run_backup()
    assert copied_by_storage(report) == {"보관1": 0, "보관2": EXTRA}


def test_excluding_keeps_existing_copies(two_storages):
    s1, s2, b1 = two_storages
    run_backup()
    folder2 = b1.root / f"보관2_{s2.drive_id[:8]}"
    before = sorted(p.name for p in folder2.rglob("*") if p.is_file())
    set_targets("백업1", [s1.drive_id])
    run_backup()
    assert sorted(p.name for p in folder2.rglob("*") if p.is_file()) == before  # 지우지 않음


def test_invalid_targets_rejected(two_storages):
    s1, s2, b1 = two_storages
    with pytest.raises(BackupAbort, match="하나 이상"):
        set_targets("백업1", [])
    with pytest.raises(BackupAbort, match="보관 드라이브가 아닙니다"):
        set_targets("백업1", [b1.drive_id])


def test_targets_live_on_backup_drive_and_survive_pc_catalog_loss(two_storages):
    s1, s2, b1 = two_storages
    set_targets("백업1", [s2.drive_id])
    assert backup_db_path(b1.root).is_file()
    for f in pc_catalog_path().parent.glob("catalog.db*"):
        f.unlink()
    session = connect(extra_paths=[s1.root, s2.root, b1.root])
    assert session.catalog.backup_targets() == {b1.drive_id: [s2.drive_id]}
    session.catalog.close()
    assert copied_by_storage(run_backup()) == {"보관2": EXTRA}


def test_targets_shown_when_backup_drive_unplugged(two_storages):
    s1, s2, b1 = two_storages
    set_targets("백업1", [s1.drive_id])
    b1.root.rename(b1.root.with_name("백업1_서랍속"))
    session = connect(extra_paths=[s1.root, s2.root])
    assert session.catalog.backup_targets()[b1.drive_id] == [s1.drive_id]  # 통합 목록 사본으로
    session.catalog.close()


def test_quick_successive_changes_keep_the_last(two_storages):
    s1, s2, b1 = two_storages
    set_targets("백업1", [s1.drive_id])
    set_targets("백업1", None)  # 1초 안에 다시 바꿔도
    cat = Catalog(pc_catalog_path())
    assert cat.backup_targets()[b1.drive_id] is None
    cat.close()


def test_storage_registered_later_is_included_when_all(two_storages, register):
    set_targets("백업1", None)
    s3 = register("보관3")
    assert [p.label for p in run_backup(dry_run=True).parts] == ["보관1", "보관2", "보관3"]


def test_storage_registered_later_is_not_added_to_a_picked_list(two_storages, register):
    s1, s2, b1 = two_storages
    set_targets("백업1", [s1.drive_id])
    register("보관3")
    report = run_backup(dry_run=True)
    assert [p.label for p in report.parts] == ["보관1"] and report.excluded == ["보관2", "보관3"]


def test_command_line_targets(two_storages, capsys):
    s1, s2, b1 = two_storages
    assert backup_main(["--targets", "보관2"]) == 0
    assert "보관2" in capsys.readouterr().out
    assert copied_by_storage(run_backup()) == {"보관2": EXTRA}
    assert backup_main(["--targets", "all"]) == 0
    assert backup_main(["--targets", "없는이름"]) == 2


# ── 화면 API ─────────────────────────────────────────────


def wait_task(c) -> dict:
    for _ in range(300):
        t = c.get("/api/task").json()["task"]
        if t["status"] not in ("running", "paused"):
            return t
        time.sleep(0.05)
    raise AssertionError("작업이 끝나지 않음")


@pytest.fixture
def client(two_storages):
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        yield (c, *two_storages)


def test_api_targets_and_overview(client):
    c, s1, s2, b1 = client
    b = c.get("/api/backup/overview").json()["backups"][0]
    assert b["targets_all"] is True and all(p["target"] for p in b["parts"])
    assert b["pending"] == NEW_COUNT + EXTRA

    r = c.post(f"/api/backup/{b1.drive_id}/targets", json={"all": False, "storage_ids": [s2.drive_id]}, headers=H)
    assert r.status_code == 200, r.text
    b = c.get("/api/backup/overview").json()["backups"][0]
    assert b["targets_all"] is False
    assert {p["label"]: p["target"] for p in b["parts"]} == {"보관1": False, "보관2": True}
    assert b["pending"] == EXTRA  # 대상만 셈

    r = c.post(f"/api/backup/{b1.drive_id}/targets", json={"all": False, "storage_ids": []}, headers=H)
    assert r.status_code == 400
    c.post("/api/tasks/backup", json={"backup_id": b1.drive_id}, headers=H)
    t = wait_task(c)
    assert t["status"] == "done" and t["result"]["excluded"] == ["보관1"] and t["result"]["copied"] == EXTRA


def test_api_targets_need_connected_backup_drive(client):
    c, s1, s2, b1 = client
    shutil.move(str(b1.root), str(b1.root.with_name("백업1_서랍속")))
    api_state_refresh(c)
    assert not c.get("/api/backup/overview").json()["backups"][0]["connected"]
    r = c.post(f"/api/backup/{b1.drive_id}/targets", json={"all": True}, headers=H)
    assert r.status_code == 409


def api_state_refresh(c) -> None:
    """드라이브 연결 상태를 다시 읽게 한다 (화면은 몇 초마다 자동으로 함)."""
    c.get("/api/status")


def test_drive_cards_show_backup_and_check_info(client):
    c, s1, s2, b1 = client
    cards = {d["label"]: d for d in c.get("/api/drives").json()["drives"]}
    assert cards["보관1"]["unbacked"] == NEW_COUNT and cards["보관1"]["last_verified_at"] is None
    assert cards["백업1"]["last_backup_at"] is None and cards["백업1"]["backup_copies"] == 0

    c.post("/api/tasks/backup", json={"backup_id": b1.drive_id}, headers=H)
    assert wait_task(c)["status"] == "done"
    run_verify("보관1", extra_paths=[s1.root, s2.root, b1.root])
    cards = {d["label"]: d for d in c.get("/api/drives").json()["drives"]}
    assert cards["보관1"]["unbacked"] == 0 and cards["보관2"]["unbacked"] == 0
    assert cards["보관1"]["last_verified_at"] and cards["보관1"]["verify_summary"].startswith("정상")
    assert cards["백업1"]["last_backup_at"] and cards["백업1"]["backup_copies"] == NEW_COUNT + EXTRA
