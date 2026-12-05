"""Phase 3: 썸네일 생성·캐시 테스트 (PRD F6).

완료 조건: 샘플 전 형식 썸네일 생성, 세로 사진이 바르게 보임, 보관 드라이브 분리 후에도 PC 캐시에 썸네일 존재.
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from app import thumbnails
from app.config import find_tool
from app.db import open_library
from app.drives import read_drive
from app.importer import start_import
from app.thumbnails import (
    ThumbnailMaker,
    drive_thumb_path,
    find_thumbnail,
    generate_for_drive,
    pc_thumb_path,
    reset_failed,
)

NEW_COUNT = 18


@pytest.fixture
def imported(generated_samples, register):
    src, _ = generated_samples
    s1 = register("보관1")
    start_import([src])
    return read_drive(s1.root)


def rows(drive) -> dict[str, sqlite3.Row]:
    conn = sqlite3.connect(drive.root / ".photoarchive" / "library.db")
    conn.row_factory = sqlite3.Row
    try:
        return {r["original_name"]: r for r in conn.execute("SELECT * FROM files")}
    finally:
        conn.close()


def is_red(px) -> bool:
    return px[0] > 150 and px[1] < 80 and px[2] < 80


def is_blue(px) -> bool:
    return px[2] > 150 and px[0] < 80 and px[1] < 80


def snapshot(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file() and ".photoarchive" not in p.parts}


# ── 일괄 생성 (보관 드라이브) ─────────────────────────────


def test_every_sample_gets_a_webp_thumbnail(imported):
    report = generate_for_drive(imported)
    assert (report.made, report.failed, report.remaining) == (NEW_COUNT, [], 0)
    for name, r in rows(imported).items():
        assert r["thumb_status"] == "done", name
        thumb = drive_thumb_path(imported.root, r["sha256"])
        with Image.open(thumb) as im:
            assert im.format == "WEBP"
            assert max(im.size) <= 400


def test_portrait_photo_is_upright(imported):
    """Orientation=6 사진: 64x48로 저장돼 있지만 썸네일은 48x64, 위쪽 빨강·아래쪽 파랑."""
    generate_for_drive(imported)
    r = rows(imported)["DSC00030.JPG"]
    with Image.open(drive_thumb_path(imported.root, r["sha256"])) as im:
        im = im.convert("RGB")
        assert im.size == (48, 64)
        assert is_red(im.getpixel((24, 8)))
        assert is_blue(im.getpixel((24, 56)))


def test_video_thumbnails(imported):
    generate_for_drive(imported)
    r = rows(imported)
    with Image.open(drive_thumb_path(imported.root, r["VID_20250701_103000.mp4"]["sha256"])) as im:
        assert is_red(im.convert("RGB").getpixel((32, 24)))  # 빨간 화면 동영상
    mts = r["00000.MTS"]  # AVCHD 형식(가짜)도 장면을 꺼낼 수 있음
    with Image.open(drive_thumb_path(imported.root, mts["sha256"])) as im:
        assert is_blue(im.convert("RGB").getpixel((32, 24)))
    assert (mts["width"], mts["height"]) == (64, 48) and mts["duration_sec"]  # 동영상 정보 저장


def test_only_pending_items_are_processed(imported):
    first = generate_for_drive(imported, limit=5)
    assert (first.made, first.remaining) == (5, NEW_COUNT - 5)
    second = generate_for_drive(imported)
    assert second.made == NEW_COUNT - 5
    third = generate_for_drive(imported)
    assert (third.made, third.copied_to_pc) == (0, 0)


def test_stored_originals_unchanged(imported):
    before = snapshot(imported.root)
    generate_for_drive(imported)
    assert snapshot(imported.root) == before


# ── PC 캐시 (보관 드라이브를 빼도 보이게) ───────────────────


def test_pc_cache_survives_drive_removal(imported):
    report = generate_for_drive(imported)
    assert report.copied_to_pc == NEW_COUNT
    sha = rows(imported)["DSC00001.JPG"]["sha256"]
    assert find_thumbnail(sha, imported.root) == drive_thumb_path(imported.root, sha)
    imported.root.rename(imported.root.with_name("보관1_분리"))
    assert find_thumbnail(sha, None) == pc_thumb_path(sha)  # 드라이브 없이도 PC 캐시에서
    pc_thumb_path(sha).unlink()
    assert find_thumbnail(sha, None) is None  # 둘 다 없으면 자리표시


# ── 실패 처리 ────────────────────────────────────────────


def test_broken_file_is_recorded_and_others_continue(tmp_path, register):
    src = tmp_path / "src"
    src.mkdir()
    Image.new("RGB", (64, 48), (0, 200, 0)).save(src / "IMG_20250101_120000.jpg")
    (src / "IMG_20250101_130000.jpg").write_bytes(b"this is not a picture" * 100)
    s1 = register("보관1")
    start_import([src])
    drive = read_drive(s1.root)

    report = generate_for_drive(drive)
    assert report.made == 1 and len(report.failed) == 1
    r = rows(drive)
    assert r["IMG_20250101_130000.jpg"]["thumb_status"] == "failed"
    assert "읽을 수 없음" in r["IMG_20250101_130000.jpg"]["thumb_error"]
    assert r["IMG_20250101_120000.jpg"]["thumb_status"] == "done"

    assert generate_for_drive(drive).failed == []  # 실패한 것은 자동으로 다시 시도하지 않음
    assert reset_failed(drive) == 1  # 요청하면 다시 시도
    assert len(generate_for_drive(drive).failed) == 1


# ── 형식별 단위 테스트 ────────────────────────────────────


def test_large_photo_is_downscaled(tmp_path):
    src = tmp_path / "big.jpg"
    Image.new("RGB", (1600, 1200), (10, 120, 200)).save(src)
    with ThumbnailMaker() as maker:
        assert maker.make(src, "photo", tmp_path / "t.webp") == (400, 300)


def test_heic_photo(tmp_path):
    src = tmp_path / "phone.heic"
    Image.new("RGB", (800, 600), (0, 200, 0)).save(src)
    with ThumbnailMaker() as maker:
        assert maker.make(src, "photo", tmp_path / "t.webp") == (400, 300)
    with Image.open(tmp_path / "t.webp") as im:
        px = im.convert("RGB").getpixel((200, 150))
        assert px[1] > 150 and px[0] < 80


def test_png_keeps_transparency(tmp_path):
    src = tmp_path / "screenshot.png"
    Image.new("RGBA", (100, 50), (255, 0, 0, 0)).save(src)
    with ThumbnailMaker() as maker:
        maker.make(src, "photo", tmp_path / "t.webp")
    with Image.open(tmp_path / "t.webp") as im:
        assert im.mode == "RGBA" and im.getpixel((10, 10))[3] == 0


def test_raw_uses_embedded_preview(tmp_path):
    """RAW는 현상하지 않고 파일 안의 미리보기를 쓴다. (빨간 본 그림 안에 파란 미리보기를 넣은 가짜 RAW)"""
    preview = tmp_path / "preview.jpg"
    Image.new("RGB", (160, 120), (0, 0, 220)).save(preview)
    fake = tmp_path / "fake.jpg"
    Image.new("RGB", (800, 600), (220, 0, 0)).save(fake)
    subprocess.run([str(find_tool("exiftool")), "-q", "-overwrite_original", f"-ThumbnailImage<={preview}", str(fake)], check=True)
    raw = fake.rename(tmp_path / "DSC_0001.dng")

    with ThumbnailMaker() as maker:
        size = maker.make(raw, "raw", tmp_path / "t.webp", orientation=6)
    assert size == (120, 160)  # 미리보기 크기 그대로(키우지 않음) + RAW의 회전 정보 반영
    with Image.open(tmp_path / "t.webp") as im:
        assert is_blue(im.convert("RGB").getpixel((60, 80)))


def test_old_library_gets_new_column(tmp_path):
    """예전 형식 library.db(썸네일 오류 열 없음)도 열 때 자동으로 열이 붙고 기존 기록은 그대로."""
    root = tmp_path / "old_drive"
    (root / ".photoarchive").mkdir(parents=True)
    conn = sqlite3.connect(root / ".photoarchive" / "library.db")
    conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE, rel_path TEXT NOT NULL UNIQUE, "
                 "original_name TEXT NOT NULL, media_type TEXT NOT NULL, date_source TEXT NOT NULL, file_size INTEGER NOT NULL, "
                 "imported_at TEXT NOT NULL, thumb_status TEXT NOT NULL DEFAULT 'pending', taken_at TEXT)")
    conn.execute("INSERT INTO files (sha256, rel_path, original_name, media_type, date_source, file_size, imported_at) "
                 "VALUES ('ab', 'x.jpg', 'x.jpg', 'photo', 'exif', 1, 'now')")
    conn.commit()
    conn.close()
    lib = open_library(root, "drive-id")
    cols = {r[1] for r in lib.execute("PRAGMA table_info(files)")}
    count = lib.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    lib.close()
    assert "thumb_error" in cols and count == 1


def test_cli(imported, capsys):
    assert thumbnails.main([]) == 0
    out = capsys.readouterr().out
    assert f"새로 만듦 {NEW_COUNT}개" in out and "실패 0개" in out


def test_broken_photo_uses_embedded_preview(tmp_path):
    """본 그림이 깨진 사진: 파일 안의 작은 미리보기(EXIF 썸네일)로 썸네일을 만든다. 원본은 그대로."""
    preview = tmp_path / "preview.jpg"
    Image.new("RGB", (160, 120), (0, 0, 220)).save(preview)
    photo = tmp_path / "photo.jpg"
    Image.new("RGB", (800, 600), (220, 0, 0)).save(photo)
    subprocess.run([str(find_tool("exiftool")), "-q", "-overwrite_original", f"-ThumbnailImage<={preview}", str(photo)], check=True)
    data = photo.read_bytes()
    pos = 2
    while data[pos + 1] != 0xE1:  # 앞쪽 구역(APP0 등)을 건너뛰어 EXIF(APP1) 구역 끝까지
        pos += 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
    app1_end = pos + 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
    photo.write_bytes(data[:app1_end] + bytes(range(256)) * 40)  # EXIF 뒤 본 그림이 망가진 파일
    before = photo.read_bytes()

    with ThumbnailMaker() as maker:
        assert maker.make(photo, "photo", tmp_path / "t.webp") == (160, 120)
    with Image.open(tmp_path / "t.webp") as im:
        assert is_blue(im.convert("RGB").getpixel((80, 60)))
    assert photo.read_bytes() == before


def test_audio_only_file_explains_why(tmp_path):
    """동영상 확장자지만 소리만 있는 파일(옛 폰 녹음 .3gp 등)은 이유를 알기 쉽게 남긴다."""
    src = tmp_path / "voice.mp4"
    subprocess.run([str(find_tool("ffmpeg")), "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    "-c:a", "aac", str(src)], check=True)
    with ThumbnailMaker() as maker, pytest.raises(thumbnails.ThumbnailError, match="소리만"):
        maker.make(src, "video", tmp_path / "t.webp")


def test_file_moved_after_list_was_read(imported):
    """썸네일 목록을 읽은 뒤 날짜이동으로 자리가 바뀌어도 실패로 남기지 않는다."""
    lib = open_library(imported.root, imported.drive_id)
    try:
        row = lib.execute("SELECT id, sha256, rel_path, media_type, orientation, width, height, duration_sec FROM files "
                          "WHERE media_type='photo' AND thumb_status='pending' LIMIT 1").fetchone()
        new_rel = "2004/2004-02/2004-02-01_000000" + Path(row["rel_path"]).suffix
        (imported.root / new_rel).parent.mkdir(parents=True, exist_ok=True)
        (imported.root / row["rel_path"]).rename(imported.root / new_rel)  # 그 사이 날짜이동이 옮김
        with lib:
            lib.execute("UPDATE files SET rel_path=? WHERE id=?", (new_rel, row["id"]))
        report = thumbnails.ThumbReport(imported.label)
        with ThumbnailMaker() as maker:
            thumbnails._make_one(maker, imported, lib, row, report)  # 옛 자리가 적힌 목록으로
        assert report.failed == [] and report.made == 1
        assert lib.execute("SELECT thumb_status FROM files WHERE id=?", (row["id"],)).fetchone()[0] == "done"
    finally:
        lib.close()
