"""Phase 4: 로컬 웹 서버(API) 테스트 (PRD F7, F8.1).

완료 조건: 보관 드라이브 2개를 한 타임라인에서 시간순으로 보고, 사진 확대·동영상 재생·이전/다음 이동이 동작.
한 드라이브를 분리해도 그 드라이브의 사진이 썸네일과 안내로 표시됨.

화면(app.js)은 이 API만 쓰므로, API가 올바르면 화면의 자료도 올바르다. 화면 동작 자체는 브라우저로 따로 확인한다.
"""

from __future__ import annotations

import socket
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import api
from app.catalog import CATALOG_SCHEMA_VERSION, Catalog, connect, pc_catalog_path
from app.drives import read_drive, register_drive
from app.importer import start_import
from app.main import pick_port
from app.thumbnails import generate_for_drive, pc_thumb_path

DRIVE1_COUNT = 18  # 가짜 샘플에서 새로 들어가는 개수
DRIVE2_FILES = {  # 보관2에 넣을 파일: 보관1의 사진들 사이사이 날짜
    "IMG_20250520_120000.jpg": ((0, 160, 0), "2025-05-20 12:00:00"),
    "IMG_20250615_120000.heic": ((0, 0, 200), "2025-06-15 12:00:00"),
    "IMG_20250720_120000.jpg": ((200, 200, 0), "2025-07-20 12:00:00"),
}
TOTAL = DRIVE1_COUNT + len(DRIVE2_FILES)
H = {"X-PhotoArchive": "1"}


def _register(root: Path, label: str, activate: bool):
    root.mkdir(parents=True, exist_ok=True)
    session = connect(extra_paths=[root])
    seq = 1 + sum(1 for d in session.catalog.list_drives() if d["role"] == "storage")
    session.catalog.close()
    info = register_drive(root, "storage", label, seq=seq)
    session = connect(extra_paths=[root])
    if activate:
        session.catalog.set_active(info.drive_id)
        session.save_copies()
    session.catalog.close()
    return info


def _make_drive2_source(src: Path) -> None:
    src.mkdir(parents=True, exist_ok=True)
    for name, (color, _) in DRIVE2_FILES.items():
        Image.new("RGB", (800, 600), color).save(src / name)


@pytest.fixture(scope="module")
def library(generated_samples, tmp_path_factory):
    """보관1(가짜 샘플 18개) + 보관2(3개), 썸네일까지 만든 상태. 이 파일의 테스트들이 함께 쓴다(읽기 위주)."""
    base = tmp_path_factory.mktemp("api_library")
    home = base / "pc_appdata"
    src1, _ = generated_samples
    src2 = base / "src2"
    _make_drive2_source(src2)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PHOTOARCHIVE_HOME", str(home))
        mp.setenv("PHOTOARCHIVE_NO_DRIVE_SCAN", "1")
        d1 = _register(base / "drives" / "보관1", "보관1", activate=True)
        start_import([src1])
        d2 = _register(base / "drives" / "보관2", "보관2", activate=True)
        start_import([src2])
        for d in (d1, d2):
            generate_for_drive(read_drive(d.root))
    return {"home": home, "d1": d1, "d2": d2}


@pytest.fixture
def client(library, monkeypatch):
    monkeypatch.setenv("PHOTOARCHIVE_HOME", str(library["home"]))
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        yield c


def all_items(client, **params) -> list[dict]:
    return client.get("/api/items", params={"limit": 1000, **params}).json()["items"]


def find(items, drive_id, taken_at) -> dict:
    return next(i for i in items if i["drive_id"] == drive_id and i["taken_at"] == taken_at)


# ── 통합 타임라인 ────────────────────────────────────────


def test_two_drives_in_one_timeline(client, library):
    items = all_items(client)
    assert len(items) == TOTAL == client.get("/api/days").json()["total"]
    dated = [i["taken_at"] for i in items if i["taken_at"]]
    assert dated == sorted(dated)  # 시간순
    assert items[-1]["taken_at"] is None  # 날짜 미확인은 맨 끝
    d2 = library["d2"].drive_id
    owners = [i["drive_id"] == d2 for i in items]
    assert sum(owners) == len(DRIVE2_FILES)
    for _, taken in DRIVE2_FILES.values():  # 보관2 사진이 보관1 사진들 사이에 끼어 있다
        pos = next(n for n, i in enumerate(items) if i["drive_id"] == d2 and i["taken_at"] == taken)
        assert 0 < pos < len(items) - 1
        assert items[pos - 1]["drive_id"] != d2 and items[pos + 1]["drive_id"] != d2


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_days_match_items(client, order):
    """화면의 배치(날짜별 개수)와 실제 항목 순서가 정확히 맞아야 가상 스크롤이 어긋나지 않는다."""
    days = client.get("/api/days", params={"order": order}).json()["days"]
    expanded = [d["day"] for d in days for _ in range(d["n"])]
    items = all_items(client, order=order)
    assert expanded == [i["taken_at"][:10] if i["taken_at"] else None for i in items]


def test_desc_is_reverse_of_asc(client):
    asc = [i["id"] for i in all_items(client) if i["taken_at"]]
    desc = [i["id"] for i in all_items(client, order="desc") if i["taken_at"]]
    assert desc == asc[::-1]


def test_paging(client):
    whole = [i["id"] for i in all_items(client)]
    pages = []
    for offset in range(0, TOTAL, 5):
        pages += [i["id"] for i in client.get("/api/items", params={"offset": offset, "limit": 5}).json()["items"]]
    assert pages == whole


def test_filters(client, library):
    videos = all_items(client, type="video")
    assert len(videos) == 4 and all(i["media_type"] == "video" for i in videos)
    assert len(all_items(client, type="photo")) == TOTAL - 4
    review = all_items(client, review="true")
    assert sorted(i["date_source"] for i in review) == ["mtime", "mtime", "unknown"]  # 메신저 사진·가짜 MTS, 1985년 사진
    assert len(all_items(client, drive=library["d2"].drive_id)) == len(DRIVE2_FILES)
    assert client.get("/api/days", params={"drive": library["d1"].drive_id}).json()["total"] == DRIVE1_COUNT


# ── 크게 보기·재생 ──────────────────────────────────────


def test_item_detail_and_photo_view(client, library):
    it = find(all_items(client), library["d1"].drive_id, "2025-05-05 10:20:30")
    d = client.get(f"/api/item/{it['id']}").json()
    assert d["original_name"] == "DSC00001.JPG" and d["camera"]
    assert (d["drive_label"], d["connected"]) == ("보관1", True)
    assert d["rel_path"] == "2025/2025-05/2025-05-05_102030.jpg"

    thumb = client.get(f"/thumb/{it['id']}")
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/webp"
    view = client.get(f"/view/{it['id']}")
    assert view.headers["content-type"] == "image/jpeg"
    assert view.content == (library["d1"].root / d["rel_path"]).read_bytes()  # 원본 그대로


def test_video_playback_supports_seeking(client, library):
    it = find(all_items(client), library["d1"].drive_id, "2025-07-01 10:30:00")
    d = client.get(f"/api/item/{it['id']}").json()
    assert d["playable"] and d["width"] == 64 and d["duration_sec"]
    whole = client.get(f"/media/{it['id']}")
    assert whole.status_code == 200 and whole.headers["content-type"] == "video/mp4"
    part = client.get(f"/media/{it['id']}", headers={"Range": "bytes=0-99"})  # 건너뛰며 보기
    assert part.status_code == 206 and len(part.content) == 100


def test_avchd_is_not_playable_in_browser(client):
    details = [client.get(f"/api/item/{i['id']}").json() for i in all_items(client, type="video")]
    mts = next(d for d in details if d["original_name"] == "00000.MTS")
    assert mts["playable"] is False  # 화면은 '기본 플레이어로 열기'를 보여준다


def test_heic_is_converted_for_viewing(client, library):
    it = find(all_items(client), library["d2"].drive_id, "2025-06-15 12:00:00")
    r = client.get(f"/view/{it['id']}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    cached = library["home"] / "previews" / it["id"][:2] / it["id"][2:4] / f"{it['id']}.webp"
    with Image.open(cached) as im:
        assert im.size == (800, 600)  # 1600px보다 작으면 키우지 않음


def test_open_buttons(client, library, monkeypatch):
    opened = []
    monkeypatch.setattr(api, "open_in_explorer", lambda p: opened.append(("explorer", p)))
    monkeypatch.setattr(api, "open_default", lambda p: opened.append(("default", p)))
    it = all_items(client)[0]
    assert client.post(f"/api/open-in-explorer/{it['id']}", headers=H).status_code == 200
    assert client.post(f"/api/open-default/{it['id']}", headers=H).status_code == 200
    rel = client.get(f"/api/item/{it['id']}").json()["rel_path"]
    assert opened == [("explorer", library["d1"].root / rel), ("default", library["d1"].root / rel)]


# ── 드라이브 분리 (PRD F7.9, F7.10) ──────────────────────


def test_disconnected_drive_still_shown(client, library):
    d2 = library["d2"]
    moved = d2.root.with_name("보관2_분리됨")
    before = client.get("/api/status").json()
    d2.root.rename(moved)
    try:
        status = client.get("/api/status").json()  # 빠진 것을 알아채고 목록을 다시 맞춘다
        assert status["version"] > before["version"]
        chips = {d["label"]: d["connected"] for d in status["drives"]}
        assert chips == {"보관1": True, "보관2": False}

        items = all_items(client)
        assert len(items) == TOTAL  # 연결되지 않은 드라이브의 항목도 타임라인에 그대로
        it = find(items, d2.drive_id, "2025-05-20 12:00:00")
        assert client.get(f"/thumb/{it['id']}").status_code == 200  # PC 썸네일 캐시
        d = client.get(f"/api/item/{it['id']}").json()
        assert d["connected"] is False and d["original_name"] == "IMG_20250520_120000.jpg"
        r = client.get(f"/view/{it['id']}")
        assert r.status_code == 409 and "보관2 드라이브를 연결해 주세요" in r.json()["detail"]
        assert client.post(f"/api/open-in-explorer/{it['id']}", headers=H).status_code == 409
    finally:
        moved.rename(d2.root)
    status = client.get("/api/status").json()  # 다시 꽂으면 자동으로 연결됨
    assert all(d["connected"] for d in status["drives"])


def test_missing_thumbnail_is_404_not_cached(client, library):
    it = find(all_items(client), library["d1"].drive_id, "2025-05-05 10:20:30")
    pc = pc_thumb_path(it["id"])
    drive = library["d1"].root / ".photoarchive" / "thumbs" / it["id"][:2] / it["id"][2:4] / f"{it['id']}.webp"
    saved = pc.read_bytes()
    pc.unlink()
    assert client.get(f"/thumb/{it['id']}").status_code == 200  # PC에 없으면 드라이브에서
    drive.rename(drive.with_suffix(".bak"))
    try:
        r = client.get(f"/thumb/{it['id']}")
        assert r.status_code == 404 and r.headers["cache-control"] == "no-store"
    finally:
        drive.with_suffix(".bak").rename(drive)
        pc.write_bytes(saved)


# ── 안전 ────────────────────────────────────────────────


def test_other_hosts_are_refused(library, monkeypatch):
    """다른 웹사이트가 주소를 속여(DNS 리바인딩) 사진을 읽어 가지 못하게."""
    monkeypatch.setenv("PHOTOARCHIVE_HOME", str(library["home"]))
    with TestClient(api.create_app(background=False), base_url="http://evil.example.com") as c:
        assert c.get("/api/items").status_code == 400


def test_post_needs_app_header(client):
    assert client.post("/api/refresh").status_code == 403
    assert client.post("/api/refresh", headers=H).status_code == 200


@pytest.mark.parametrize("bad", ["abc", "..%2F..%2Fcatalog.db", "A" * 64, "0" * 63])
def test_bad_ids(client, bad):
    assert client.get(f"/thumb/{bad}").status_code == 404
    assert client.get(f"/api/item/{bad}").status_code == 404


def test_screen_files_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "PhotoArchive" in r.text
    assert client.get("/app.js").status_code == 200
    assert client.get("/style.css").status_code == 200


def test_status_reports_tools_and_counts(client):
    st = client.get("/api/status").json()
    assert st["tools"] == {"exiftool": True, "ffmpeg": True}
    assert {d["label"]: d["files"] for d in st["drives"]} == {"보관1": DRIVE1_COUNT, "보관2": len(DRIVE2_FILES)}
    assert [d["label"] for d in st["drives"] if d["active"]] == ["보관2"]


# ── 뒤에서 썸네일 만들기 ─────────────────────────────────


def test_background_thumbnails(tmp_path, register):
    src = tmp_path / "src"
    _make_drive2_source(src)
    s1 = register("보관1")
    start_import([src])
    with TestClient(api.create_app(background=False), base_url="http://127.0.0.1") as c:
        first = [i["id"] for i in c.get("/api/items").json()["items"]]
        assert all(c.get(f"/thumb/{sha}").status_code == 404 for sha in first)
        state = c.app.state.photo
        v = state.version
        state.run_thumbnails()  # 서버가 뒤에서 하는 일을 그 자리에서 실행
        assert all(c.get(f"/thumb/{sha}").status_code == 200 for sha in first)
        assert state.thumbs["running"] is False and state.thumbs["done"] == 3
        assert state.version > v  # 다 만든 뒤 목록을 다시 맞춤 → 화면이 새로 불러옴
    assert read_drive(s1.root)


# ── 예전 판 통합 목록 ────────────────────────────────────


OLD_CATALOG_DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE drives (drive_id TEXT PRIMARY KEY, role TEXT NOT NULL, label TEXT NOT NULL, seq INTEGER,
                     created_at TEXT, last_path TEXT, last_seen_at TEXT);
CREATE TABLE drive_sync (drive_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, synced_at TEXT NOT NULL);
CREATE TABLE files (drive_id TEXT NOT NULL, rel_path TEXT NOT NULL, sha256 TEXT NOT NULL, taken_at TEXT,
                    media_type TEXT, file_size INTEGER, camera_make TEXT, camera_model TEXT, date_source TEXT,
                    PRIMARY KEY (drive_id, rel_path));
INSERT INTO meta VALUES ('schema_version', '1');
INSERT INTO drives VALUES ('old-drive', 'storage', '보관9', 9, 'x', 'Z:\\', '2026-01-01T00:00:00');
INSERT INTO drive_sync VALUES ('old-drive', 7, '2026-01-01T00:00:00');
INSERT INTO files VALUES ('old-drive', '2020/2020-01/2020-01-01_000000.jpg', 'ab', '2020-01-01 00:00:00',
                          'photo', 10, NULL, NULL, 'exif');
"""


def test_old_catalog_copy_can_be_merged(tmp_path):
    old = tmp_path / "old_catalog.db"
    conn = sqlite3.connect(old)
    conn.executescript(OLD_CATALOG_DDL)
    conn.close()
    cat = Catalog(tmp_path / "new.db")
    cat.merge_from(old)
    row = cat.conn.execute("SELECT * FROM files").fetchone()
    rev = cat.conn.execute("SELECT revision FROM drive_sync").fetchone()[0]
    cat.close()
    assert row["rel_path"].endswith(".jpg") and row["original_name"] is None
    assert rev == -1  # 그 드라이브가 연결되면 library.db에서 다시 읽는다


def test_old_pc_catalog_is_upgraded(tmp_path, register, generated_samples):
    src, _ = generated_samples
    s1 = register("보관1")
    start_import([src])
    path = pc_catalog_path()
    conn = sqlite3.connect(path)  # 예전 판처럼 만들기
    conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    conn.execute("UPDATE files SET original_name=NULL, width=NULL")
    conn.commit()
    conn.close()
    (s1.root / ".photoarchive" / "catalog.db").unlink()  # 드라이브 사본도 없다고 치면

    session = connect()
    missing = session.catalog.conn.execute("SELECT COUNT(*) FROM files WHERE original_name IS NULL").fetchone()[0]
    version = session.catalog.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    session.catalog.close()
    assert missing == 0 and version == str(CATALOG_SCHEMA_VERSION)


# ── 실행 진입점 ─────────────────────────────────────────


def test_pick_port_when_busy():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        busy = s.getsockname()[1]
        assert pick_port(busy) != busy
