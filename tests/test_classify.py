"""Phase 6.6: 분류(개인·업무 + 하위 분류)·되돌리기·내보내기 테스트 (PRD F12).

완료 조건: 기간을 골라 업무 › 강의·연구로 분류하고, '업무 전체'와 '업무 › 강의' 필터·내보내기가 동작.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import api
from app.catalog import connect, pc_catalog_path
from app.classify import join_tags, plan_change
from app.db import library_path, open_library
from app.importer import sha256_file, start_import

H = {"X-PhotoArchive": "1"}
SRC1 = ["IMG_20250101_120000.jpg", "IMG_20250102_120000.jpg", "IMG_20250103_120000.jpg", "IMG_20250104_120000.jpg"]
SRC2 = ["IMG_20250201_120000.jpg", "IMG_20250202_120000.jpg"]


def _make(folder: Path, names: list[str], seed: int) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for i, n in enumerate(names):
        Image.new("RGB", (64, 48), ((seed * 40 + i * 30) % 256, i * 50 % 256, seed * 90 % 256)).save(folder / n)
    return folder


@pytest.fixture
def env(tmp_path, register):
    """보관1(사진 4장) + 보관2(사진 2장)."""
    d1 = register("보관1", activate=True)
    start_import([_make(tmp_path / "src1", SRC1, 1)])
    d2 = register("보관2", activate=True)
    start_import([_make(tmp_path / "src2", SRC2, 2)])
    return {"d1": d1, "d2": d2, "tmp": tmp_path}


@pytest.fixture
def client(env):
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        yield c


def items(client, **params) -> list[dict]:
    return client.get("/api/items", params={"limit": 1000, **params}).json()["items"]


def tag(client, parent: str, name: str) -> str:
    r = client.post("/api/tags", json={"parent": parent, "name": name}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def classify(client, ids, action, **kw):
    r = client.post("/api/classify", json={"sel": {"ids": ids}, "action": action, **kw}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def lib_classes(client, root: Path) -> dict[str, tuple[str, str]]:
    """보관 드라이브의 library.db에 적힌 분류 (드라이브에는 뒤에서 적으므로 먼저 다 적히기를 기다린다)."""
    assert client.app.state.photo.writer.flush()
    conn = sqlite3.connect(library_path(root))
    try:
        return {r[0]: (r[1], r[2]) for r in conn.execute("SELECT sha256, category, tags FROM files")}
    finally:
        conn.close()


def wait_task(client, timeout=30) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        t = client.get("/api/task").json()["task"]
        if t and t["status"] not in ("running", "paused"):
            return t
        time.sleep(0.05)
    raise TimeoutError


# ── 계산 규칙 ───────────────────────────────────────────


def test_plan_rules():
    tags = {"aaaaaaaaaaaa": {"parent": "work"}, "bbbbbbbbbbbb": {"parent": "work"}, "cccccccccccc": {"parent": "personal"}}
    cur = {"s1": ("work", join_tags(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])), "s2": ("personal", ""), "s3": ("work", "")}
    p = plan_change(cur, tags, "set_category", category="personal")
    assert (p.files, len(p.changes), p.dropped_files, p.dropped_tags) == (3, 2, 1, 2)
    assert {c.sha: (c.new_cat, c.new_tags) for c in p.changes} == {"s1": ("personal", ""), "s3": ("personal", "")}
    # 다른 상위의 하위 분류를 붙이면 상위도 바뀌고 원래 하위 분류는 빠진다
    p = plan_change(cur, tags, "add_tag", tag="cccccccccccc")
    assert p.dropped_tags == 2 and {c.sha for c in p.changes} == {"s1", "s2", "s3"}
    assert all(c.new_cat == "personal" and c.new_tags == ",cccccccccccc," for c in p.changes)
    # 빼기는 상위를 바꾸지 않는다
    p = plan_change(cur, tags, "remove_tag", tag="aaaaaaaaaaaa")
    assert [(c.sha, c.new_cat, c.new_tags) for c in p.changes] == [("s1", "work", ",bbbbbbbbbbbb,")]
    # 지운 하위 분류의 흔적은 바뀌는 김에 정리되지만 '빠지는 수'에는 세지 않는다
    p = plan_change({"s1": ("work", ",dddddddddddd,")}, tags, "set_category", category="personal")
    assert p.dropped_tags == 0 and p.changes[0].new_tags == ""


# ── DB 변환 ─────────────────────────────────────────────


def test_old_library_upgraded_with_backup(env):
    root = env["d1"].root
    path = library_path(root)
    conn = sqlite3.connect(path)  # 예전 판(분류 없음)처럼 만들기
    for col in ("category", "tags", "class_at"):
        conn.execute(f"ALTER TABLE files DROP COLUMN {col}")
    conn.execute("DROP TABLE tags")
    conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    lib = open_library(root, env["d1"].drive_id)
    rows = lib.execute("SELECT category, tags FROM files").fetchall()
    version = lib.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    lib.close()
    assert len(rows) == len(SRC1) and all(tuple(r) == ("personal", "") for r in rows)  # 기존 사진은 모두 개인
    assert version == "2"
    backups = list(path.parent.glob("library.v1-*.bak.db"))
    assert len(backups) == 1  # 변환 전 사본
    old = sqlite3.connect(backups[0])
    cols = {r[1] for r in old.execute("PRAGMA table_info(files)")}
    n = old.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    old.close()
    assert "category" not in cols and n == len(SRC1)
    lib = open_library(root, env["d1"].drive_id)  # 두 번째부터는 사본을 또 만들지 않는다
    lib.close()
    assert len(list(path.parent.glob("library.v1-*.bak.db"))) == 1


def test_imported_photos_start_personal(client):
    its = items(client)
    assert len(its) == len(SRC1) + len(SRC2)
    assert all(i["category"] == "personal" and i["tags"] == [] for i in its)


# ── 분류 바꾸기·필터·개수·되돌리기 ──────────────────────────


def test_classify_filter_and_undo(client, env):
    lecture, research = tag(client, "work", "강의"), tag(client, "work", "연구")
    family = tag(client, "personal", "가족")
    its = items(client)
    two = [its[0]["id"], its[1]["id"]]

    r = classify(client, two, "add_tag", tag=lecture)
    assert r["changes"] == 2 and r["pending"] == [] and "강의" in r["undo"]
    classify(client, two, "add_tag", tag=research)
    classify(client, [its[2]["id"]], "set_category", category="work")

    assert {i["id"] for i in items(client, cat="work")} == {*two, its[2]["id"]}  # 업무 전체
    assert {i["id"] for i in items(client, tags=lecture)} == set(two)          # 업무 › 강의
    assert items(client, tags=family) == []
    assert client.get("/api/days", params={"cat": "work"}).json()["total"] == 3
    cls = client.get("/api/classes").json()
    assert {c["id"]: c["n"] for c in cls["categories"]} == {"personal": 3, "work": 3}
    assert {t["name"]: t["n"] for t in cls["tags"]} == {"가족": 0, "강의": 2, "연구": 2}

    # 보관 드라이브의 library.db에도 같은 분류 (드라이브만 다른 PC에 꽂아도 유지)
    lib = lib_classes(client, env["d1"].root)
    assert lib[two[0]] == ("work", join_tags([lecture, research]))
    detail = client.get(f"/api/item/{two[0]}").json()
    assert detail["category"] == "work" and {t["name"] for t in detail["tags"]} == {"강의", "연구"}

    # 개인으로 바꾸기: 먼저 '빠지는 하위 분류' 확인
    pv = client.post("/api/classify", json={"sel": {"ids": two}, "action": "set_category", "category": "personal",
                                            "preview": True}, headers=H).json()
    assert (pv["dropped_files"], pv["dropped_tags"]) == (2, 4)
    assert items(client, cat="work") and lib_classes(client, env["d1"].root)[two[0]][0] == "work"  # 미리보기는 바꾸지 않음
    classify(client, two, "set_category", category="personal")
    assert all(i["category"] == "personal" and i["tags"] == [] for i in items(client) if i["id"] in two)

    # 되돌리기: 바로 직전 것부터 차례로
    assert "개인" in client.post("/api/undo", headers=H).json()["undone"]
    assert {t["id"] for t in client.get(f"/api/item/{two[0]}").json()["tags"]} == {lecture, research}
    client.post("/api/undo", headers=H)  # 3번째 사진 업무로 → 취소
    client.post("/api/undo", headers=H)  # 연구 붙이기 → 취소
    assert [t["name"] for t in client.get(f"/api/item/{two[0]}").json()["tags"]] == ["강의"]
    assert lib_classes(client, env["d1"].root)[two[0]] == ("work", join_tags([lecture]))
    assert items(client, cat="work").__len__() == 2


def test_tag_rename_delete_and_rules(client):
    lecture = tag(client, "work", "강의")
    one = items(client)[0]["id"]
    classify(client, [one], "add_tag", tag=lecture)

    assert client.post(f"/api/tags/{lecture}/rename", json={"name": "강의·세미나"}, headers=H).status_code == 200
    assert client.get(f"/api/item/{one}").json()["tags"][0]["name"] == "강의·세미나"  # 붙은 사진 모두에 반영

    for bad in ("강의·세미나", "", "가" * 31):  # 같은 상위 안에서 겹침 / 빈 이름 / 30자 넘음
        assert client.post("/api/tags", json={"parent": "work", "name": bad}, headers=H).status_code == 400
    assert client.post("/api/tags", json={"parent": "personal", "name": "강의·세미나"}, headers=H).status_code == 200  # 다른 상위는 가능

    # 지우기: 표시만 빠지고 사진·상위 분류는 그대로
    assert client.post(f"/api/tags/{lecture}/delete", headers=H).status_code == 200
    d = client.get(f"/api/item/{one}").json()
    assert d["category"] == "work" and d["tags"] == []
    assert len(items(client)) == len(SRC1) + len(SRC2)
    assert lecture not in {t["id"] for t in client.get("/api/classes").json()["tags"]}
    client.post("/api/undo", headers=H)  # 지우기 취소 → 다시 붙어 있다
    assert client.get(f"/api/item/{one}").json()["tags"][0]["name"] == "강의·세미나"
    client.post("/api/undo", headers=H)  # '개인 › 강의·세미나' 만들기 취소
    client.post("/api/undo", headers=H)  # 이름 바꾸기 취소
    assert client.get(f"/api/item/{one}").json()["tags"][0]["name"] == "강의"


def test_range_selection(client):
    """목록의 몇 번째부터 몇 번째까지로 고르기 (날짜·월 머리글 클릭)."""
    total = len(SRC1) + len(SRC2)
    sel = {"ranges": [[0, 2], [4, 5]], "total": total, "order": "asc"}
    r = client.post("/api/classify", json={"sel": sel, "action": "set_category", "category": "work"}, headers=H)
    assert r.status_code == 200 and r.json()["changes"] == 3
    cats = [i["category"] for i in items(client)]
    assert cats == ["work", "work", "personal", "personal", "work", "personal"]
    # 필터가 걸린 목록에서의 번호도 그 목록 기준 (업무 목록의 두 번째 = 전체의 두 번째)
    sel = {"ranges": [[1, 2]], "total": 3, "cat": "work"}
    client.post("/api/classify", json={"sel": sel, "action": "set_category", "category": "personal"}, headers=H)
    assert [i["category"] for i in items(client)] == ["work", "personal", "personal", "personal", "work", "personal"]
    # 그사이 목록이 바뀌었으면(개수가 다르면) 거절
    bad = {"ranges": [[0, 1]], "total": total + 1}
    assert client.post("/api/classify", json={"sel": bad, "action": "set_category", "category": "work"},
                       headers=H).status_code == 409


# ── 연결되지 않은 드라이브 ─────────────────────────────────


def test_disconnected_drive_synced_on_connect(client, env):
    d2 = env["d2"]
    ids2 = [i["id"] for i in items(client, drive=d2.drive_id)]
    moved = d2.root.with_name("보관2_빠짐")
    d2.root.rename(moved)  # 드라이브를 뺀 것처럼
    try:
        assert client.post("/api/refresh", headers=H).status_code == 200
        r = classify(client, ids2, "set_category", category="work")
        assert r["pending"] == ["보관2"]  # 연결되면 옮겨 적는다
        assert {i["category"] for i in items(client, drive=d2.drive_id)} == {"work"}  # 통합 목록에는 바로
        assert set(c for c, _ in lib_classes(client, moved).values()) == {"personal"}      # 드라이브는 아직
    finally:
        moved.rename(d2.root)
    client.post("/api/refresh", headers=H)
    assert set(c for c, _ in lib_classes(client, d2.root).values()) == {"work"}


def test_classification_restored_when_pc_catalog_lost(client, env):
    """PC의 통합 목록이 없어져도(새 PC 등) 보관 드라이브의 기록으로 분류가 되살아난다."""
    lecture = tag(client, "work", "강의")
    one = items(client)[0]["id"]
    classify(client, [one], "add_tag", tag=lecture)
    client.close()  # 프로그램 종료
    for p in pc_catalog_path().parent.glob("catalog.db*"):
        p.unlink()
    for d in (env["d1"], env["d2"]):
        (d.root / ".photoarchive" / "catalog.db").unlink(missing_ok=True)  # 사본도 없다고 치면 (library.db만 남음)
    session = connect(extra_paths=[env["d1"].root, env["d2"].root])
    row = session.catalog.conn.execute("SELECT category, tags FROM files WHERE sha256=?", (one,)).fetchone()
    names = [r[0] for r in session.catalog.conn.execute("SELECT name FROM tags WHERE deleted=0")]
    session.catalog.close()
    assert tuple(row) == ("work", join_tags([lecture])) and names == ["강의"]


# ── 내보내기 ────────────────────────────────────────────


def test_export_copies_without_overwrite(client, env):
    its = items(client)
    two = [its[0]["id"], its[1]["id"]]
    out = env["tmp"] / "내보내기"
    out.mkdir()
    existing = out / "2025-01-01_120000.jpg"
    existing.write_bytes(b"do not overwrite")
    body = {"sel": {"ids": two}, "dest": str(out)}
    chk = client.post("/api/export/check", json=body, headers=H).json()
    assert chk["error"] is None and chk["files"] == 2 and chk["enough"]
    assert client.post("/api/tasks/export", json=body, headers=H).status_code == 200
    t = wait_task(client)
    assert t["status"] == "done" and t["result"]["copied"] == 2 and t["result"]["errors"] == []
    assert existing.read_bytes() == b"do not overwrite"  # 덮어쓰기 0건
    names = sorted(p.name for p in out.iterdir())
    assert names == ["2025-01-01_120000.jpg", "2025-01-01_120000_001.jpg", "2025-01-02_120000.jpg"]
    assert sha256_file(out / "2025-01-01_120000_001.jpg") == two[0]  # 내용 확인
    assert not list(out.glob("*.partial")) and not (out / ".photoarchive").exists()


def test_export_forbidden_places(client, env):
    one = [items(client)[0]["id"]]
    inside = env["d1"].root / "2025"
    for dest in (inside, env["d2"].root, env["tmp"] / "src1", env["tmp"] / "없는폴더"):
        r = client.post("/api/export/check", json={"sel": {"ids": one}, "dest": str(dest)}, headers=H).json()
        assert r["error"], dest
        assert client.post("/api/tasks/export", json={"sel": {"ids": one}, "dest": str(dest)}, headers=H).status_code == 400


def test_export_skips_disconnected_drive(client, env):
    out = env["tmp"] / "out"
    out.mkdir()
    total = len(SRC1) + len(SRC2)
    d2 = env["d2"]
    moved = d2.root.with_name("보관2_빠짐")
    d2.root.rename(moved)
    try:
        client.post("/api/refresh", headers=H)
        body = {"sel": {"ranges": [[0, total]], "total": total}, "dest": str(out)}
        chk = client.post("/api/export/check", json=body, headers=H).json()
        assert chk["files"] == len(SRC1) and chk["offline"] == {"보관2": len(SRC2)}  # "보관2 연결 필요"
        client.post("/api/tasks/export", json=body, headers=H)
        t = wait_task(client)
        assert t["result"]["copied"] == len(SRC1) and t["result"]["offline"] == {"보관2": len(SRC2)}
    finally:
        moved.rename(d2.root)
    assert len(list(out.iterdir())) == len(SRC1)


# ── [개인용 ▾]/[업무용 ▾] 목록의 [적용] (2026-12-04 변경) ─────────


def test_apply_with_summary_and_single_undo(client):
    lecture, research, company = tag(client, "work", "강의"), tag(client, "work", "연구"), tag(client, "work", "회사")
    family = tag(client, "personal", "가족")
    ids = [i["id"] for i in items(client)][:4]
    classify(client, ids[:1], "add_tag", tag=family)      # 1번: 개인 › 가족
    classify(client, ids[1:3], "add_tag", tag=research)   # 2·3번: 업무 › 연구

    sel = {"sel": {"ids": ids}}
    s = client.post("/api/classify/summary", json=sel, headers=H).json()
    assert s["files"] == 4 and s["categories"] == {"personal": 2, "work": 2}
    assert s["tags"] == {family: 1, research: 2}  # 연구는 4장 중 2장(반쯤 표시)

    # 업무용으로: 강의 체크(붙임), 회사 해제(뺌), 연구는 반쯤 그대로 → 미리보기에서 빠지는 개인 하위 분류 1개
    body = {"sel": {"ids": ids}, "action": "apply", "category": "work", "add": [lecture], "remove": [company]}
    pv = client.post("/api/classify", json={**body, "preview": True}, headers=H).json()
    assert (pv["changes"], pv["dropped_files"], pv["dropped_tags"]) == (4, 1, 1)
    r = classify(client, ids, **{k: v for k, v in body.items() if k != "sel"})
    assert "업무용으로" in r["label"] and "강의 붙임" in r["label"]
    got = {i["id"]: (i["category"], set(i["tags"])) for i in items(client) if i["id"] in ids}
    assert got[ids[0]] == ("work", {lecture})               # 개인 › 가족은 빠짐
    assert got[ids[1]] == got[ids[2]] == ("work", {lecture, research})  # 반쯤 표시는 그대로 유지
    assert got[ids[3]] == ("work", {lecture})

    # 연구를 모두에서 빼기 (체크 해제)
    classify(client, ids, "apply", category="work", add=[], remove=[research])
    assert all(i["tags"] == [lecture] for i in items(client) if i["id"] in ids)

    # 적용 한 번 = 되돌리기 한 번
    client.post("/api/undo", headers=H)
    client.post("/api/undo", headers=H)
    got = {i["id"]: (i["category"], set(i["tags"])) for i in items(client) if i["id"] in ids}
    assert got[ids[0]] == ("personal", {family}) and got[ids[1]] == ("work", {research})
    assert got[ids[3]] == ("personal", set())

    # 다른 상위의 하위 분류는 적용할 수 없다
    bad = {"sel": {"ids": ids}, "action": "apply", "category": "personal", "add": [lecture]}
    assert client.post("/api/classify", json=bad, headers=H).status_code == 400


def test_drive_writes_in_background(client, env):
    """분류 변경은 통합 목록에 바로, 드라이브에는 뒤에서 — 그리고 결국 같아진다 (열어 둔 DB는 쉬면 닫힌다)."""
    from app import drive_writer

    lecture = tag(client, "work", "강의")
    ids = [i["id"] for i in items(client, drive=env["d1"].drive_id)]
    for _ in range(3):  # 잇단 변경
        classify(client, ids, "add_tag", tag=lecture)
        classify(client, ids, "remove_tag", tag=lecture)
    classify(client, ids, "add_tag", tag=lecture)
    assert all(v == ("work", join_tags([lecture])) for v in lib_classes(client, env["d1"].root).values())
    writer = client.app.state.photo.writer
    assert writer._conns  # 잇단 변경 동안은 열어 둔 채로
    writer._q.put(None)  # 일꾼을 멈추면 열어 둔 DB를 닫는다 (쉬는 시간이 지난 것과 같은 정리)
    writer._thread.join(5)
    assert not writer._conns and drive_writer.IDLE_CLOSE > 0
