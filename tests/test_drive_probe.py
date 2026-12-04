"""응답하지 않는 드라이브 (외장하드가 USB 문제로 멈춰 파일 읽기가 끝나지 않는 상태, 2026-12 실제로 겪음).

- 그 드라이브만 '응답 없음'으로 두고, 나머지 드라이브는 바로 찾는다 (프로그램 전체가 멈추지 않음).
- 멈춘 읽기가 끝나지 않았으면 다시 기다리지 않는다 (몇 초마다 확인해도 느려지지 않음).
- 다시 응답하면 저절로 연결된 것으로 돌아온다.

멈춘 드라이브는 신분증 읽기(read_drive)를 그 드라이브에 대해서만 붙잡아 두는 것으로 흉내 낸다.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import api
from app import drives as drives_mod
from app.drives import find_drives, unresponsive_roots


@pytest.fixture
def stuck_drive(monkeypatch):
    """stuck_drive(root) 로 그 루트의 신분증 읽기를 멈추게 한다. release()로 다시 응답."""
    real = drives_mod.read_drive
    gate = threading.Event()
    stuck: set[Path] = set()

    def read_drive(root):
        if Path(root) in stuck:
            gate.wait(10)
        return real(root)

    monkeypatch.setattr(drives_mod, "read_drive", read_drive)

    class Ctl:
        def __call__(self, root: Path) -> None:
            stuck.add(Path(root))

        def release(self) -> None:
            gate.set()
            for t in list(drives_mod._stuck.values()):
                t.join(5)

    ctl = Ctl()
    yield ctl
    ctl.release()
    drives_mod._stuck.clear()


def test_unresponsive_drive_is_skipped_without_blocking(register, stuck_drive):
    s1 = register("보관1")
    b1 = register("백업1", role="backup")
    stuck_drive(s1.root)

    t0 = time.monotonic()
    found = find_drives([s1.root, b1.root], timeout=0.3)
    assert time.monotonic() - t0 < 2
    assert [d.label for d in found] == ["백업1"]
    assert unresponsive_roots() == [os.path.normcase(str(s1.root))]

    t0 = time.monotonic()  # 아직 멈춰 있으면 다시 기다리지 않음
    assert [d.label for d in find_drives([s1.root, b1.root], timeout=3)] == ["백업1"]
    assert time.monotonic() - t0 < 1

    stuck_drive.release()  # 다시 응답
    assert sorted(d.label for d in find_drives([s1.root, b1.root], timeout=3)) == ["백업1", "보관1"]
    assert unresponsive_roots() == []


def test_status_shows_unresponsive_drive(register, stuck_drive, monkeypatch):
    s1 = register("보관1")
    monkeypatch.setattr(drives_mod, "PROBE_SECONDS", 0.3)
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        d = c.get("/api/status").json()["drives"][0]
        assert (d["connected"], d["unresponsive"]) == (True, False)

        stuck_drive(s1.root)
        st = c.get("/api/status").json()
        d = st["drives"][0]
        assert (d["label"], d["connected"], d["unresponsive"]) == ("보관1", False, True)
        assert len(st["unresponsive"]) == 1
        assert c.get("/api/days").status_code == 200  # 나머지 화면은 그대로 동작 (사진은 통합 목록으로 보임)

        stuck_drive.release()
        d = c.get("/api/status").json()["drives"][0]
        assert (d["connected"], d["unresponsive"]) == (True, False)
