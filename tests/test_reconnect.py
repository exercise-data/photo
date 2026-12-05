"""빠졌던 드라이브가 다시 연결되면 화면에 알림 (자동으로 이어하지는 않음).

- 드라이브가 빠져 멈춘 작업(가져오기·백업·점검)이 있고, 그 뒤 빠졌던 드라이브가 다시 보이면 /api/status 의 reconnect.
- 아직 빠져 있으면, 다른 이유로 끝났으면, 다음 작업을 시작했으면 알림 없음.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import api
from app import drives as drives_mod
from app import importer as importer_mod
from app.api import reconnect_hint
from app.drives import DriveInfo
from app.tasks import Task

H = {"X-PhotoArchive": "1"}


def task_with(kind: str, status: str | None, at_end: set[str], **result) -> Task:
    t = Task(1, kind, {}, status="done")
    t.result = {"status": status, **result} if status else None
    t.drives_at_end = at_end
    return t


def drive(i: str, label: str) -> DriveInfo:
    return DriveInfo(i, "storage", label, 1, "", "", Path("X:/"))


def test_hint_rules():
    back = {"a": drive("a", "보관1"), "b": drive("b", "백업1")}
    t = task_with("backup", "backup_missing", {"a"})
    hint = reconnect_hint(t, False, back)
    assert hint["labels"] == ["백업1"] and "다시 연결되었습니다" in hint["text"] and "남은 것만" in hint["text"]

    assert reconnect_hint(t, False, {"a": back["a"]}) is None  # 아직 빠져 있음
    assert reconnect_hint(t, True, back) is None  # 다른 작업이 도는 중
    assert reconnect_hint(task_with("backup", "done", {"a"}), False, back) is None  # 끊겨서 멈춘 게 아님
    assert reconnect_hint(task_with("backup", None, {"a"}), False, back) is None  # 결과 없음 (오류)
    assert reconnect_hint(None, False, back) is None
    assert reconnect_hint(task_with("verify", "drive_missing", {"b"}), False, back)["labels"] == ["보관1"]


@pytest.fixture
def own_src(generated_samples, tmp_path) -> Path:
    src, _ = generated_samples
    dest = tmp_path / "card"
    shutil.copytree(src, dest)
    return dest


def wait(c) -> dict:
    import time

    for _ in range(400):
        t = c.get("/api/task").json()["task"]
        if t["status"] not in ("running", "paused"):
            return t
        time.sleep(0.05)
    raise AssertionError("작업이 끝나지 않음")


def test_import_storage_reconnected_shows_hint(own_src, register, monkeypatch):
    s1 = register("보관1")
    real_copy, real_alive, real_read = importer_mod.copy_with_hash, importer_mod.drive_alive, drives_mod.read_drive
    state = {"copies": 0, "gone": False}

    def copy_with_hash(src, dest):
        state["copies"] += 1
        if state["copies"] == 4:
            state["gone"] = True
        if state["gone"]:
            raise OSError(22, "Invalid argument")
        return real_copy(src, dest)

    monkeypatch.setattr(importer_mod, "copy_with_hash", copy_with_hash)
    monkeypatch.setattr(importer_mod, "drive_alive",
                        lambda p: not (state["gone"] and Path(p) == s1.root) and real_alive(p))
    monkeypatch.setattr(drives_mod, "read_drive", lambda root: None if state["gone"] and Path(root) == s1.root else real_read(root))

    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        r = c.post("/api/tasks/import", json={"sources": [str(own_src)]}, headers=H)
        assert r.status_code == 200, r.text
        t = wait(c)
        assert t["result"]["status"] == "storage_missing"
        st = c.get("/api/status").json()
        assert st["reconnect"] is None and not st["drives"][0]["connected"]  # 아직 빠져 있음

        state["gone"] = False  # 다시 꽂음
        st = c.get("/api/status").json()
        hint = st["reconnect"]
        assert hint["labels"] == ["보관1"] and hint["job_id"] == t["result"]["job_id"] and hint["kind"] == "import"
        assert "이어하기" in hint["text"]
        assert c.get("/api/task").json()["task"]["status"] == "done"  # 저절로 이어하지 않음

        r = c.post("/api/tasks/resume", json={"job_id": hint["job_id"]}, headers=H)
        assert r.status_code == 200, r.text
        assert wait(c)["result"]["status"] == "done"
        assert c.get("/api/status").json()["reconnect"] is None  # 이어한 뒤에는 사라짐
