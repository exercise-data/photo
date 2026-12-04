"""Phase 6: 백업·점검 화면 API와 첫 화면 알림 테스트.

화면(backup.js)은 이 API만 쓰므로, API가 올바르면 화면의 자료도 올바르다. 화면 동작 자체는 브라우저로 따로 확인한다.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import api
from app.api_backup import reminders
from app.importer import start_import

from tests.test_backup import library
from tests.test_verify import corrupt

H = {"X-PhotoArchive": "1"}
NEW_COUNT = 18


@pytest.fixture
def setup(generated_samples, register):
    src, _ = generated_samples
    s1 = register("보관1")
    start_import([src])
    b1 = register("백업1", role="backup")
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        yield c, s1, b1


def wait_task(c) -> dict:
    for _ in range(300):
        t = c.get("/api/task").json()["task"]
        if t["status"] not in ("running", "paused"):
            return t
        time.sleep(0.05)
    raise AssertionError("작업이 끝나지 않음")


def test_backup_overview_task_and_result(setup):
    c, s1, b1 = setup
    o = c.get("/api/backup/overview").json()
    b = o["backups"][0]
    assert (b["label"], b["connected"], b["pending"], b["last_backup_at"]) == ("백업1", True, NEW_COUNT, None)
    assert b["parts"][0]["backed_up"] == 0

    t = c.post("/api/tasks/backup", json={"backup_id": b1.drive_id}, headers=H).json()
    assert t["kind"] == "backup"
    t = wait_task(c)
    assert t["status"] == "done", t
    assert t["result"]["copied"] == NEW_COUNT
    assert t["result"]["parts"][0]["folder"] == f"보관1_{s1.drive_id[:8]}"

    b = c.get("/api/backup/overview").json()["backups"][0]
    assert b["pending"] == 0 and b["parts"][0]["backed_up"] == NEW_COUNT and b["last_backup_at"]
    st = c.get("/api/status").json()
    assert not [r for r in st["reminders"] if r["kind"] == "backup"]  # 방금 백업했으므로 알림 없음


def test_backup_needs_connected_backup_drive(setup):
    c, s1, b1 = setup
    r = c.post("/api/tasks/backup", json={"backup_id": s1.drive_id}, headers=H)  # 보관 드라이브를 백업 대상으로
    assert r.status_code == 409


def test_verify_report_and_restore_flow(setup):
    c, s1, b1 = setup
    c.post("/api/tasks/backup", json={"backup_id": b1.drive_id}, headers=H)
    wait_task(c)
    bad = library(s1.root)[0]
    corrupt(s1.root / bad["rel_path"])

    c.post("/api/tasks/verify", json={"drive_id": s1.drive_id}, headers=H)
    t = wait_task(c)
    assert t["status"] == "done"
    r = t["result"]
    assert (r["corrupt"], r["missing"], r["restorable"]) == (1, 0, 1)
    assert r["problems"][0]["sources"] == ["백업1"]

    ov = {d["label"]: d for d in c.get("/api/verify/overview").json()["drives"]}
    assert ov["보관1"]["summary"].startswith("정상") and "손상 1" in ov["보관1"]["summary"]
    assert ov["보관1"]["unfinished"] is False and ov["백업1"]["last_verified_at"] is None

    again = c.get(f"/api/verify/{s1.drive_id}/report").json()  # 화면을 다시 열어도 결과를 볼 수 있음
    assert [p["path"] for p in again["problems"]] == [bad["rel_path"]]

    c.post("/api/tasks/restore", json={"drive_id": s1.drive_id, "paths": [bad["rel_path"]]}, headers=H)
    t = wait_task(c)
    assert t["status"] == "done"
    assert t["result"]["restored"] == [bad["rel_path"]] and len(t["result"]["quarantined"]) == 1
    after = c.get(f"/api/verify/{s1.drive_id}/report").json()
    assert after["problems"] == [] and after["restored"] == 1


def test_restore_requires_paths(setup):
    c, s1, _ = setup
    assert c.post("/api/tasks/restore", json={"drive_id": s1.drive_id, "paths": []}, headers=H).status_code == 400


def test_interrupted_verify_shows_as_unfinished(setup, monkeypatch):
    c, s1, _ = setup
    from app import verify

    real = verify.sha256_file
    calls = {"n": 0}

    def slow(p):
        calls["n"] += 1
        if calls["n"] == 3:
            c.post("/api/task/cancel", headers=H)  # 점검 도중 '멈추기'
        return real(p)

    monkeypatch.setattr(verify, "sha256_file", slow)
    c.post("/api/tasks/verify", json={"drive_id": s1.drive_id}, headers=H)
    t = wait_task(c)
    assert t["status"] == "cancelled"
    d = next(d for d in c.get("/api/verify/overview").json()["drives"] if d["label"] == "보관1")
    assert d["unfinished"] is True and d["last_verified_at"] is None


# ── 알림 규칙 ────────────────────────────────────────────


def _conn(rows_drives, backups=(), checks=(), with_files=True):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row  # read_catalog()과 같게
    conn.executescript("""
        CREATE TABLE drives (drive_id TEXT, role TEXT, label TEXT, seq INT, created_at TEXT, last_path TEXT, last_seen_at TEXT);
        CREATE TABLE files (drive_id TEXT);
        CREATE TABLE backup_info (backup_id TEXT, last_backup_at TEXT);
        CREATE TABLE verify_info (drive_id TEXT, last_verified_at TEXT, summary TEXT);""")
    conn.executemany("INSERT INTO drives VALUES (?, ?, ?, ?, ?, NULL, NULL)", rows_drives)
    conn.executemany("INSERT INTO backup_info VALUES (?, ?)", backups)
    conn.executemany("INSERT INTO verify_info VALUES (?, ?, '')", checks)
    if with_files:
        conn.execute("INSERT INTO files VALUES ('s')")
    return conn


NOW = datetime(2026, 12, 4, 12, 0, 0)


def test_reminder_rules():
    drives = [("s", "storage", "보관1", 1, "2026-01-01T00:00:00"), ("b", "backup", "백업1", 1, "2026-11-01T00:00:00")]
    # 백업한 적 없음 + 보관1은 등록 후 11개월 동안 점검 안 함
    r = reminders(_conn(drives), 6, NOW)
    assert {(x["kind"], x["label"]) for x in r} == {("backup", "백업1"), ("verify", "보관1")}
    assert "아직 백업하지 않았습니다" in next(x for x in r if x["kind"] == "backup")["text"]

    # 백업 7개월 전, 점검 2개월 전 → 백업 알림만
    r = reminders(_conn(drives, backups=[("b", "2026-05-01T00:00:00")],
                        checks=[("s", "2026-10-01T00:00:00"), ("b", "2026-10-01T00:00:00")]), 6, NOW)
    assert [(x["kind"], x["months"]) for x in r] == [("backup", 7)]
    assert "7개월 지났습니다" in r[0]["text"]

    # 모두 최근 → 알림 없음, 사진이 하나도 없으면 알림 없음
    fresh = _conn(drives, backups=[("b", "2026-12-01T00:00:00")], checks=[("s", "2026-12-01T00:00:00")])
    assert reminders(fresh, 6, NOW) == []
    assert reminders(_conn(drives, with_files=False), 6, NOW) == []
