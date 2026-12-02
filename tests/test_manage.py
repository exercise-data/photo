"""Phase 5: 화면에서 하는 관리 기능 API — 드라이브 등록·관리, 미리보기 → 가져오기, 이어하기, 기종 조사, 설정.

완료 조건(명령줄 없이 화면만으로 등록 → 가져오기 → 타임라인)을 화면이 쓰는 API 순서 그대로 확인한다.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import api, api_manage, importer
from app.drives import read_drive
from app.importer import start_import

H = {"X-PhotoArchive": "1"}
NEW_COUNT = 18


@pytest.fixture
def client():
    app = api.create_app(background=False)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c
        c.app.state.photo.wait_thumbnails()


def post(c, url, body=None, status=200):
    r = c.post(url, json=body or {}, headers=H)
    assert r.status_code == status, r.text
    return r.json()


def wait_task(c, timeout: float = 120) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        t = c.get("/api/task").json()["task"]
        if t and t["status"] not in ("running", "paused"):
            return t
        time.sleep(0.05)
    raise TimeoutError(c.get("/api/task").json())


def snapshot(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.stat().st_size for p in root.rglob("*")}


def register_via_api(c, path: Path, label=None, role="storage", activate=False, accept=False) -> dict:
    path.mkdir(parents=True, exist_ok=True)
    check = post(c, "/api/drives/check", {"path": str(path), "role": role})
    assert check["errors"] == []
    return post(c, "/api/drives/register", {"path": str(path), "role": role, "label": label or check["suggested_label"],
                                            "accept_warnings": accept, "activate": activate})


# ── 드라이브 등록·관리 (PRD F1, F8.4) ─────────────────────


def test_register_storage_from_screen(client, tmp_path):
    target = tmp_path / "외장하드"
    target.mkdir()
    check = post(client, "/api/drives/check", {"path": str(target), "role": "storage"})
    assert (check["errors"], check["warnings"], check["suggested_label"]) == ([], [], "보관1")
    assert not (target / ".photoarchive").exists()  # 검사만으로는 아무것도 만들지 않는다

    reg = post(client, "/api/drives/register", {"path": str(target), "role": "storage", "label": "보관1"})
    assert reg["active"] is True  # 첫 보관 드라이브는 자동으로 '현재 사용 중'
    assert read_drive(target).label == "보관1"
    st = client.get("/api/status").json()
    assert [(d["label"], d["connected"], d["active"]) for d in st["drives"]] == [("보관1", True, True)]
    drives = client.get("/api/drives").json()["drives"]
    assert drives[0]["total"] > 0 and drives[0]["free"] > 0 and drives[0]["path"] == str(target)


def test_register_refusals_and_warnings(client, tmp_path):
    sd = tmp_path / "sdcard"
    (sd / "DCIM").mkdir(parents=True)
    check = post(client, "/api/drives/check", {"path": str(sd), "role": "storage"})
    assert any("DCIM" in w for w in check["warnings"])
    body = {"path": str(sd), "role": "storage", "label": "보관1"}
    r = client.post("/api/drives/register", json=body, headers=H)
    assert r.status_code == 400 and "확인이 필요합니다" in r.json()["detail"]  # 경고 확인 없이는 등록 안 됨
    assert not (sd / ".photoarchive").exists()

    register_via_api(client, tmp_path / "보관")
    again = post(client, "/api/drives/check", {"path": str(tmp_path / "보관"), "role": "backup"})
    assert any("이미" in e for e in again["errors"])  # 보관·백업 겸용 금지
    for n, (label, why) in enumerate([("보관1", "이미"), ("a/b", "쓸 수 없습니다"), ("  ", "입력")]):
        other = tmp_path / f"other{n}"
        other.mkdir()
        r = client.post("/api/drives/register", json={"path": str(other), "role": "storage", "label": label}, headers=H)
        assert r.status_code == 400 and why in r.json()["detail"]
    missing = post(client, "/api/drives/check", {"path": str(tmp_path / "없는폴더"), "role": "storage"})
    assert missing["errors"]


def test_backup_activate_rename(client, tmp_path):
    s1 = register_via_api(client, tmp_path / "d1")
    s2 = register_via_api(client, tmp_path / "d2")
    b1 = register_via_api(client, tmp_path / "b1", role="backup")
    assert (s2["label"], b1["label"], b1["active"]) == ("보관2", "백업1", False)

    post(client, f"/api/drives/{s2['drive_id']}/activate")
    st = client.get("/api/status").json()
    assert [d["label"] for d in st["drives"] if d["active"]] == ["보관2"]
    copy = json.loads(json.dumps(read_drive(tmp_path / "d1").to_json()))
    assert copy["label"] == "보관1"
    r = client.post(f"/api/drives/{b1['drive_id']}/activate", headers=H)
    assert r.status_code == 404  # 백업 드라이브는 '사용 중'이 될 수 없다

    post(client, f"/api/drives/{s1['drive_id']}/rename", {"label": "거실 외장하드"})
    assert read_drive(tmp_path / "d1").label == "거실 외장하드"  # 드라이브 안의 신분증도 바뀜
    assert {d["label"] for d in client.get("/api/status").json()["drives"]} == {"거실 외장하드", "보관2", "백업1"}
    r = client.post(f"/api/drives/{s1['drive_id']}/rename", json={"label": "보관2"}, headers=H)
    assert r.status_code == 400  # 다른 드라이브와 같은 이름

    (tmp_path / "d2").rename(tmp_path / "d2_빠짐")
    client.get("/api/status")  # 빠진 것 알아채기
    r = client.post(f"/api/drives/{s2['drive_id']}/rename", json={"label": "새이름"}, headers=H)
    assert r.status_code == 409 and "연결" in r.json()["detail"]


def test_pick_folder(client, monkeypatch, tmp_path):
    monkeypatch.setattr(api_manage, "pick_folder", lambda title: str(tmp_path))
    assert post(client, "/api/pick-folder", {"title": "원본 폴더"})["path"] == str(tmp_path)


# ── 미리보기 → 가져오기 → 타임라인 (완료 조건) ─────────────


def test_preview_then_import_then_timeline(client, tmp_path, generated_samples, monkeypatch):
    src, _ = generated_samples
    drive = tmp_path / "보관1"
    register_via_api(client, drive)
    before = snapshot(drive)

    post(client, "/api/tasks/preview", {"sources": [str(src)], "label": "SD카드"})
    preview = wait_task(client)
    assert preview["status"] == "done" and preview["kind"] == "preview"
    r = preview["result"]
    assert (r["new"], r["unknown_date"], r["dry_run"]) == (NEW_COUNT, 1, True)
    assert r["samples"] and r["errors"]  # 예시 경로, 0바이트 파일 보고
    assert snapshot(drive) == before  # 미리보기는 드라이브에 아무것도 쓰지 않음

    def no_reanalysis(*a, **k):
        raise AssertionError("미리보기 계획을 다시 써야 하는데 파일 정보를 다시 읽음")

    monkeypatch.setattr(importer, "plan_sources", no_reanalysis)
    post(client, "/api/tasks/import", {"sources": [str(src)], "label": "SD카드", "preview_id": preview["id"]})
    done = wait_task(client)
    assert done["status"] == "done" and done["phase"] == "copy", done
    assert (done["result"]["status"], done["result"]["new"]) == ("done", NEW_COUNT)
    assert done["bytes_total"] > 0 and done["bytes_done"] == done["bytes_total"]

    items = client.get("/api/items").json()["items"]
    assert len(items) == NEW_COUNT  # 타임라인에 바로 보인다
    client.app.state.photo.wait_thumbnails()
    assert client.get(f"/thumb/{items[0]['id']}").status_code == 200  # 썸네일도 뒤에서 만들어짐
    assert client.get("/api/jobs/unfinished").json()["jobs"] == []


def test_preview_cancel_during_analysis(client, tmp_path, generated_samples):
    src, _ = generated_samples
    register_via_api(client, tmp_path / "보관1")
    post(client, "/api/tasks/preview", {"sources": [str(src)]})
    post(client, "/api/task/pause")
    r = client.post("/api/tasks/import", json={"sources": [str(src)]}, headers=H)
    assert r.status_code == 409  # 한 번에 작업 하나
    post(client, "/api/task/cancel")
    t = wait_task(client)
    assert t["status"] == "cancelled" and t["result"] is None


def test_task_errors(client, tmp_path):
    drive = tmp_path / "보관1"
    register_via_api(client, drive)
    post(client, "/api/tasks/preview", {"sources": [str(tmp_path / "없는폴더")]})
    assert "원본 폴더가 없습니다" in wait_task(client)["error"]
    post(client, "/api/tasks/preview", {"sources": [str(drive)]})
    assert "겹칩니다" in wait_task(client)["error"]  # 보관 드라이브를 원본으로 고르면 막음
    post(client, "/api/tasks/import", {"sources": []})
    assert "하나 이상" in wait_task(client)["error"]


def test_import_without_storage_is_refused(client, tmp_path, generated_samples):
    src, _ = generated_samples
    post(client, "/api/tasks/import", {"sources": [str(src)]})
    t = wait_task(client)
    assert t["status"] == "error" and "보관 드라이브" in t["error"]


def test_resume_and_discard_unfinished(client, tmp_path, generated_samples):
    src, _ = generated_samples
    register_via_api(client, tmp_path / "보관1")
    calls = {"n": 0}

    def stop_after_three():
        calls["n"] += 1
        return calls["n"] > 3

    first = start_import([src], "SD카드", should_stop=stop_after_three)  # 중간에 멈춘 작업 만들기
    assert first.status == "interrupted"
    jobs = client.get("/api/jobs/unfinished").json()["jobs"]
    assert len(jobs) == 1 and jobs[0]["remaining"] > 0 and jobs[0]["source_label"] == "SD카드"

    post(client, "/api/tasks/resume", {"job_id": jobs[0]["id"]})
    t = wait_task(client)
    assert t["status"] == "done" and t["result"]["status"] == "done" and t["result"]["remaining"] == 0
    assert client.get("/api/jobs/unfinished").json()["jobs"] == []

    calls["n"] = 0
    other = tmp_path / "other_src"
    other.mkdir()
    (other / "IMG_20250101_120000.jpg").write_bytes((src / "camera/DCIM/100MSDCF/DSC00001.JPG").read_bytes()[:-1] + b"x")
    (other / "IMG_20250102_120000.jpg").write_bytes((src / "camera/DCIM/100MSDCF/DSC00020.JPG").read_bytes()[:-1] + b"y")
    interrupted = start_import([other], should_stop=lambda: True)
    assert interrupted.status == "interrupted"
    job_id = client.get("/api/jobs/unfinished").json()["jobs"][0]["id"]
    post(client, f"/api/jobs/{job_id}/discard")
    assert client.get("/api/jobs/unfinished").json()["jobs"] == []  # 버린 작업은 더 묻지 않음


def test_survey_task(client, generated_samples):
    src, _ = generated_samples
    post(client, "/api/tasks/survey", {"sources": [str(src)]})
    t = wait_task(client)
    assert t["status"] == "done"
    models = {m["name"]: m for m in t["result"]["models"]}
    assert "OLDCAM V-1" in models and models["OLDCAM V-1"]["suspects"]  # 9시간 의심 기종
    assert t["result"]["media"] > 0 and t["result"]["errors"]


# ── 설정 ────────────────────────────────────────────────


def test_settings(client):
    s = client.get("/api/settings").json()
    assert (s["timezone"], s["default_order"], s["low_space_gb"]) == ("Asia/Seoul", "asc", 50)
    assert "Europe/Paris" in s["timezones"]
    saved = post(client, "/api/settings", {"timezone": "Europe/Paris", "default_order": "desc", "low_space_gb": 100,
                                           "reminder_months": 3})
    assert saved["timezone"] == "Europe/Paris"
    assert client.get("/api/settings").json()["default_order"] == "desc"
    r = client.post("/api/settings", json={"timezone": "Mars/Base"}, headers=H)
    assert r.status_code == 400 and "시간대" in r.json()["detail"]
    r = client.post("/api/settings", json={"low_space_gb": "많이"}, headers=H)
    assert r.status_code == 400


# ── 카메라 시계 보정 (PRD F3.4) · 용량 경고 기준 (F1.7) ───────


def test_time_shift_per_import(client, tmp_path, generated_samples):
    src, _ = generated_samples
    drive = tmp_path / "보관1"
    register_via_api(client, drive)
    post(client, "/api/tasks/import", {"sources": [str(src / "camera")], "shift_minutes": -90})
    t = wait_task(client)
    assert t["status"] == "done", t
    item = next(i for i in client.get("/api/items").json()["items"] if i["taken_at"] and i["taken_at"].startswith("2025-05-05 08:50"))
    detail = client.get(f"/api/item/{item['id']}").json()
    assert detail["original_name"] == "DSC00001.JPG"  # 10:20:30 → 1시간 30분 빼서 08:50:30
    assert "시간 보정 -1시간 30분 적용" in detail["date_notes"]
    assert (drive / "2025" / "2025-05" / "2025-05-05_085030.jpg").is_file()
    assert (drive / "_미확인날짜" / "DSC00040.jpg").is_file()  # 날짜 미확인은 보정하지 않음


def test_low_space_setting_warns_in_preview(client, tmp_path, generated_samples):
    src, _ = generated_samples
    register_via_api(client, tmp_path / "보관1")
    post(client, "/api/settings", {"low_space_gb": 100_000})  # 남은 공간이 반드시 기준보다 적게
    post(client, "/api/tasks/preview", {"sources": [str(src)]})
    r = wait_task(client)["result"]
    assert any("남은 공간" in w for w in r["warnings"]), r["warnings"]
    assert client.get("/api/drives").json()["low_space_bytes"] == 100_000 * 1024**3


def test_discard_unknown_job(client):
    r = client.post("/api/jobs/999/discard", headers=H)
    assert r.status_code == 404
