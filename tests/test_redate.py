"""날짜이동 (타임라인에서 고른 사진의 촬영일시를 직접 고치기).

- 시간 옮기기 / 날짜 지정(시각은 그대로) / 날짜 미확인으로 / 처음 날짜로
- 보관 드라이브 안에서 새 날짜 폴더·이름으로 옮김 (사이드카 함께, 내용·해시 그대로, 덮어쓰기 없음, 원본은 그대로)
- 되돌리기, 끊긴 날짜이동 정리, 다음 백업 때 백업 사본도 새 자리로 (지우지 않고 옮김)
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import api
from app.backup import run_backup
from app.catalog import pc_catalog_path
from app.importer import start_import

H = {"X-PhotoArchive": "1"}


@pytest.fixture
def own_src(generated_samples, tmp_path) -> Path:
    src, _ = generated_samples
    dest = tmp_path / "card"
    shutil.copytree(src, dest)
    return dest


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def lib_rows(root: Path) -> dict[str, sqlite3.Row]:
    conn = sqlite3.connect(root / ".photoarchive" / "library.db")
    conn.row_factory = sqlite3.Row
    try:
        return {r["original_name"]: r for r in conn.execute("SELECT * FROM files")}
    finally:
        conn.close()


def sidecar_rels(root: Path) -> list[str]:
    conn = sqlite3.connect(root / ".photoarchive" / "library.db")
    try:
        return [r[0] for r in conn.execute("SELECT rel_path FROM sidecars")]
    finally:
        conn.close()


def catalog_row(sha256: str) -> sqlite3.Row:
    conn = sqlite3.connect(pc_catalog_path())
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM files WHERE sha256=?", (sha256,)).fetchone()
    finally:
        conn.close()


def wait(c) -> dict:
    for _ in range(400):
        t = c.get("/api/task").json()["task"]
        if t and t["status"] not in ("running", "paused"):
            return t
        time.sleep(0.05)
    raise AssertionError("작업이 끝나지 않음")


def redate(c, ids, mode, **kw) -> dict:
    body = {"sel": {"ids": ids}, "mode": mode, **kw}
    r = c.post("/api/tasks/redate", json=body, headers=H)
    assert r.status_code == 200, r.text
    t = wait(c)
    assert t["status"] == "done", t
    return t["result"]


@pytest.fixture
def archived(own_src, register):
    s1 = register("보관1")
    assert start_import([own_src]).status == "done"
    return s1, own_src


def by_name(root: Path, name: str) -> sqlite3.Row:
    return lib_rows(root)[name]


def test_shift_moves_files_and_undo(archived):
    s1, src = archived
    before = lib_rows(s1.root)
    dated = [r for r in before.values() if r["taken_at"]][:3]
    ids = [r["sha256"] for r in dated]
    originals = {p: p.read_bytes() for p in src.rglob("*") if p.is_file()}
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        pv = c.post("/api/redate/preview", json={"sel": {"ids": ids}, "mode": "shift",
                                                 "shift": {"years": -3, "months": 1, "days": 2}}, headers=H).json()
        assert pv["changes"] == 3 and pv["examples"][0]["from"] and pv["examples"][0]["to"]
        res = redate(c, ids, "shift", shift={"years": -3, "months": 1, "days": 2})
        assert res["moved"] == 3 and res["errors"] == []
        after = lib_rows(s1.root)
        for r in dated:
            new = after[r["original_name"]]
            assert new["date_source"] == "manual" and new["orig_taken_at"] == r["taken_at"]
            assert new["orig_date_source"] == r["date_source"] and "처음 날짜" in new["date_notes"]
            assert new["taken_at"][:4] in (str(int(r["taken_at"][:4]) - 3), str(int(r["taken_at"][:4]) - 2))
            assert new["taken_at"][11:] == r["taken_at"][11:]  # 시각은 그대로
            assert new["rel_path"].startswith(new["taken_at"][:4] + "/" + new["taken_at"][:7] + "/")
            assert sha(s1.root / new["rel_path"]) == r["sha256"]  # 내용 그대로
            assert not (s1.root / r["rel_path"]).exists()  # 옛 자리에는 없음
            cat = catalog_row(r["sha256"])
            assert cat["rel_path"] == new["rel_path"] and cat["taken_at"] == new["taken_at"]
        assert {p: p.read_bytes() for p in src.rglob("*") if p.is_file()} == originals  # 원본은 그대로

        assert c.get("/api/undo").json()["undo"].startswith("3개 날짜이동")
        r = c.post("/api/undo", headers=H).json()
        assert r["task"]["kind"] == "redate"
        assert wait(c)["status"] == "done"
        back = lib_rows(s1.root)
        for r in dated:
            b = back[r["original_name"]]
            assert (b["rel_path"], b["taken_at"], b["date_source"]) == (r["rel_path"], r["taken_at"], r["date_source"])
            assert b["orig_date_source"] is None  # 처음 날짜로 돌아오면 비움
        assert c.get("/api/undo").json()["undo"] is None


def test_set_day_keeps_time_and_orders_same_names(archived):
    s1, _ = archived
    dated = sorted((r for r in lib_rows(s1.root).values() if r["taken_at"]), key=lambda r: r["taken_at"])[:4]
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        redate(c, [r["sha256"] for r in dated], "set", day="2004-02-01")
    after = lib_rows(s1.root)
    for r in dated:
        new = after[r["original_name"]]
        assert new["taken_at"] == "2004-02-01 " + r["taken_at"][11:]
        assert new["rel_path"].startswith("2004/2004-02/2004-02-01_")
    rels = [after[r["original_name"]]["rel_path"] for r in dated]
    assert len(set(rels)) == len(rels)  # 같은 시각이면 _001 (덮어쓰기 없음)


def test_unknown_and_original_with_sidecar(archived):
    s1, _ = archived
    main = by_name(s1.root, "DSC00020.JPG")
    old_sidecars = sidecar_rels(s1.root)
    assert any(x.endswith(".xmp") for x in old_sidecars)
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        redate(c, [main["sha256"]], "unknown")
        moved = by_name(s1.root, "DSC00020.JPG")
        assert moved["rel_path"] == "_미확인날짜/DSC00020.jpg" and moved["taken_at"] is None
        assert moved["date_source"] == "unknown" and moved["orig_taken_at"] == main["taken_at"]
        assert "_미확인날짜/DSC00020.xmp" in sidecar_rels(s1.root) and (s1.root / "_미확인날짜/DSC00020.xmp").is_file()

        pv = c.post("/api/redate/preview", json={"sel": {"ids": [main["sha256"]]}, "mode": "shift",
                                                 "shift": {"days": 1}}, headers=H).json()
        assert pv["skipped_unknown"] == 1 and pv["changes"] == 0  # 미확인은 옮길 기준이 없음

        redate(c, [main["sha256"]], "original")
        back = by_name(s1.root, "DSC00020.JPG")
        assert (back["rel_path"], back["taken_at"], back["date_source"]) == (main["rel_path"], main["taken_at"], main["date_source"])
        assert sorted(sidecar_rels(s1.root)) == sorted(old_sidecars)
        assert not (s1.root / "_미확인날짜" / "DSC00020.jpg").exists()


def test_rejects_bad_range_and_reports_offline(archived):
    s1, _ = archived
    r0 = next(r for r in lib_rows(s1.root).values() if r["taken_at"])
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        r = c.post("/api/tasks/redate", json={"sel": {"ids": [r0["sha256"]]}, "mode": "shift",
                                              "shift": {"years": 50}}, headers=H)
        assert r.status_code == 400 and "미래" in r.json()["detail"]
        r = c.post("/api/tasks/redate", json={"sel": {"ids": [r0["sha256"]]}, "mode": "set", "day": "2004/02/01"}, headers=H)
        assert r.status_code == 400
    # 드라이브가 연결되지 않은 경우 (통합 목록에만 있음)
    from app.catalog import read_catalog
    from app.redate import make_plan

    conn = read_catalog()
    try:
        plan = make_plan(conn, {}, [r0["sha256"]], "set", day="2004-02-01")
    finally:
        conn.close()
    assert plan.offline == {"보관1": 1} and plan.targets == []


def test_recover_interrupted_move(archived):
    """파일 이름은 바꿨는데 기록하기 전에 끊긴 경우: 다음 날짜이동 때 마저 기록한다."""
    from app.db import open_library
    from app.redate import recover_moves

    s1, _ = archived
    r0 = next(r for r in lib_rows(s1.root).values() if r["taken_at"] and not r["original_name"].startswith("DSC00020"))
    new_rel = "2004/2004-02/2004-02-01_000000" + Path(r0["rel_path"]).suffix
    lib = open_library(s1.root, s1.drive_id)
    try:
        state = {"taken_at": "2004-02-01 00:00:00", "taken_at_utc": None, "date_source": "manual", "date_notes": "x"}
        with lib:
            lib.execute("INSERT INTO moves (file_id, pairs, state, at) VALUES (?, ?, ?, '')",
                        (r0["id"], json.dumps([[r0["rel_path"], new_rel]]), json.dumps(state)))
        (s1.root / new_rel).parent.mkdir(parents=True)
        (s1.root / r0["rel_path"]).rename(s1.root / new_rel)  # 이름만 바뀐 채 끊김
        assert recover_moves(lib, s1.root) == 1
        row = lib.execute("SELECT * FROM files WHERE id=?", (r0["id"],)).fetchone()
        assert row["rel_path"] == new_rel and row["taken_at"] == "2004-02-01 00:00:00"
        assert row["orig_taken_at"] == r0["taken_at"]
        assert lib.execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 0

        # 이름을 바꾸기 전에 끊긴 경우: 기록만 지우고 그대로
        with lib:
            lib.execute("INSERT INTO moves (file_id, pairs, state, at) VALUES (?, ?, ?, '')",
                        (r0["id"], json.dumps([[new_rel, "2010/2010-01/x.jpg"]]), json.dumps(state)))
        assert recover_moves(lib, s1.root) == 1
        assert (s1.root / new_rel).is_file() and lib.execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 0
    finally:
        lib.close()


def test_backup_follows_moved_files(archived, register):
    s1, _ = archived
    b1 = register("백업1", role="backup")
    first = run_backup()
    assert first.status == "done"
    dated = [r for r in lib_rows(s1.root).values() if r["taken_at"]][:2]
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        redate(c, [r["sha256"] for r in dated], "set", day="2004-02-01")

    pv = run_backup(dry_run=True)
    part = pv.parts[0]
    assert part.moves == 2 and part.only_in_backup == []
    before_files = sorted(p for p in b1.root.rglob("*") if p.is_file() and ".photoarchive" not in p.parts)

    second = run_backup()
    assert second.status == "done" and second.parts[0].moved == 2 and second.parts[0].copied == 0
    after_files = sorted(p for p in b1.root.rglob("*") if p.is_file() and ".photoarchive" not in p.parts)
    assert len(after_files) == len(before_files)  # 복사해서 늘어나지 않고 자리만 옮김 (지운 것도 없음)
    folder = second.parts[0].folder
    for r in dated:
        new = by_name(s1.root, r["original_name"])
        assert sha(b1.root / folder / new["rel_path"]) == r["sha256"]
        assert not (b1.root / folder / r["rel_path"]).exists()
    third = run_backup(dry_run=True)
    assert third.parts[0].pending == [] and third.parts[0].only_in_backup == []
