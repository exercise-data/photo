"""Phase 1: 촬영일시 결정 규칙 단위 테스트 (ExifTool 없이 태그 사전으로 검증)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app import metadata
from app.metadata import determine_date, parse_exif_datetime

NOW = datetime(2026, 12, 2, 12, 0, 0)
MTIME_2025 = datetime(2025, 11, 30, 12, 0, 0).timestamp()  # 이 PC는 서울 시간대
MTIME_1985 = datetime(1985, 1, 1, 0, 0, 0).timestamp()


def decide(tags, media_type="photo", name="DSC00001.JPG", mtime=MTIME_2025):
    return determine_date(tags, media_type, name, mtime, "Asia/Seoul", now=NOW)


# ── 값 해석 ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2025:05:05 10:20:30", datetime(2025, 5, 5, 10, 20, 30)),
        ("2025:05:05 10:20:30.123+09:00", datetime(2025, 5, 5, 10, 20, 30)),
        ("2009:12:16 14:34:47+01:00 DST", datetime(2009, 12, 16, 14, 34, 47)),
        ("0000:00:00 00:00:00", None),
        ("    :  :     :  :  ", None),
        ("2025:13:01 00:00:00", None),
        (None, None),
    ],
)
def test_parse_exif_datetime(value, expected):
    parsed = parse_exif_datetime(value)
    assert (parsed[0] if parsed else None) == expected


# ── 사진 ─────────────────────────────────────────────────


def test_photo_exif():
    r = decide({"EXIF:DateTimeOriginal": "2025:05:05 10:20:30", "EXIF:SubSecTimeOriginal": 55})
    assert (r.taken_at, r.source, r.subsec) == (datetime(2025, 5, 5, 10, 20, 30), "exif", "55")
    assert r.taken_at_utc == datetime(2025, 5, 5, 1, 20, 30, tzinfo=timezone.utc)


def test_photo_abroad_uses_local_time_of_place():
    """결정 1(가): 파리에서 10시에 찍은 사진은 10시로 정리, UTC는 따로 기록."""
    r = decide({"EXIF:DateTimeOriginal": "2025:07:01 10:00:00", "EXIF:OffsetTimeOriginal": "+02:00"})
    assert r.taken_at == datetime(2025, 7, 1, 10, 0, 0)
    assert r.taken_at_utc == datetime(2025, 7, 1, 8, 0, 0, tzinfo=timezone.utc)
    assert any("찍은 곳" in n for n in r.notes)


def test_photo_seoul_offset_has_no_abroad_note():
    r = decide({"EXIF:DateTimeOriginal": "2025:07:01 10:00:00", "EXIF:OffsetTimeOriginal": "+09:00"})
    assert r.taken_at == datetime(2025, 7, 1, 10, 0, 0)
    assert not any("찍은 곳" in n for n in r.notes)


def test_photo_falls_back_to_create_date():
    r = decide({"EXIF:CreateDate": "2025:05:05 10:20:30"})
    assert (r.taken_at, r.source) == (datetime(2025, 5, 5, 10, 20, 30), "exif")


def test_invalid_exif_falls_back_to_next_clue():
    """결정 2(가): EXIF가 1985년이면 버리고 다음 단서(수정일)로, 기록은 남긴다."""
    r = decide({"EXIF:DateTimeOriginal": "1985:01:01 00:00:00"})
    assert (r.taken_at, r.source) == (datetime(2025, 11, 30, 12, 0, 0), "mtime")
    assert any("비정상" in n for n in r.notes)


def test_future_exif_falls_back():
    r = decide({"EXIF:DateTimeOriginal": "2030:01:01 00:00:00"}, name="IMG_20250610_081500.jpg")
    assert (r.taken_at, r.source) == (datetime(2025, 6, 10, 8, 15, 0), "filename")


def test_camera_reset_date_is_still_valid():
    """2000-01-01은 범위 안이라 그대로 쓰고, 기종 조사 보고서에서 '초기화 의심'으로 표시한다."""
    r = decide({"EXIF:DateTimeOriginal": "2000:01:01 00:00:05"})
    assert (r.taken_at, r.source) == (datetime(2000, 1, 1, 0, 0, 5), "exif")


def test_everything_invalid_is_unknown():
    r = decide({"EXIF:DateTimeOriginal": "1985:01:01 00:00:00"}, mtime=MTIME_1985)
    assert (r.taken_at, r.source) == (None, "unknown")


# ── 동영상 ───────────────────────────────────────────────


def test_video_quicktime_utc_converted():
    r = decide({"QuickTime:CreateDate": "2025:07:01 01:30:00"}, "video", "VID.mp4")
    assert (r.taken_at, r.source) == (datetime(2025, 7, 1, 10, 30, 0), "video_meta")
    assert r.taken_at_utc == datetime(2025, 7, 1, 1, 30, 0, tzinfo=timezone.utc)


def test_video_creation_date_with_offset_preferred():
    tags = {"QuickTime:CreationDate": "2025:07:01 10:30:00+09:00", "QuickTime:CreateDate": "2025:07:01 01:30:00"}
    r = decide(tags, "video", "IMG_0001.MOV")
    assert r.taken_at == datetime(2025, 7, 1, 10, 30, 0)


def test_video_avchd_is_local_time():
    """소니 AVCHD(.MTS)는 현지 시간 기록 → 변환하지 않음 (PRD F3.6)."""
    r = decide({"H264:DateTimeOriginal": "2025:07:01 10:30:00+09:00"}, "video", "00000.MTS")
    assert (r.taken_at, r.source) == (datetime(2025, 7, 1, 10, 30, 0), "video_meta")
    assert not any("UTC →" in n for n in r.notes)


def test_video_zero_date_falls_back_to_filename():
    r = decide({"QuickTime:CreateDate": "0000:00:00 00:00:00"}, "video", "VID_20250702_090000.mp4")
    assert (r.taken_at, r.source) == (datetime(2025, 7, 2, 9, 0, 0), "filename")


def test_video_local_time_model_exception(monkeypatch):
    monkeypatch.setattr(metadata, "VIDEO_LOCAL_TIME_MODELS", [("^OLDCAM$", "^V-1$")])
    tags = {"QuickTime:CreateDate": "2025:07:03 15:00:00", "QuickTime:Make": "OLDCAM", "QuickTime:Model": "V-1"}
    r = decide(tags, "video", "MOV00001.mp4")
    assert r.taken_at == datetime(2025, 7, 3, 15, 0, 0)


def test_avchd_numeric_make_and_sidecar_camera():
    assert metadata.camera_of({"H264:Make": 0x0108, "H264:Model": "DSC-WX50"}) == ("SONY", "DSC-WX50")
    video = {"QuickTime:CreateDate": "2026:12:02 16:37:40"}
    thm = {"EXIF:Make": "SONY", "EXIF:Model": "DSC-WX50", "EXIF:DateTimeOriginal": "2026:12:02 16:37:40"}
    merged = metadata.with_sidecar_camera(video, thm)
    assert metadata.extract_info(merged).model == "DSC-WX50"
    assert "EXIF:DateTimeOriginal" not in merged  # 기종만 가져온다
    own = {**video, "QuickTime:Model": "X-1"}
    assert metadata.with_sidecar_camera(own, thm) == own  # 동영상에 기종이 있으면 그대로


def test_sony_camera_mp4_is_local_time():
    """WX50 등 소니 카메라 MP4(형식 표시 MSNV)는 기종 정보가 없어도 현지 시간으로 읽는다 (실제 WX50 영상으로 확인)."""
    tags = {"QuickTime:CreateDate": "2026:12:02 16:37:40", "QuickTime:MajorBrand": "MSNV"}
    r = decide(tags, "video", "MAH04834.MP4")
    assert (r.taken_at, r.source) == (datetime(2026, 12, 2, 16, 37, 40), "video_meta")
    assert r.taken_at_utc == datetime(2026, 12, 2, 7, 37, 40, tzinfo=timezone.utc)
    assert any("소니 카메라 MP4(MSNV)" in n for n in r.notes)
    other = decide({**tags, "QuickTime:MajorBrand": "isom"}, "video", "VID.mp4")  # 일반 MP4는 그대로 UTC
    assert other.taken_at == datetime(2026, 12, 3, 1, 37, 40)


# ── 파일명 ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "name, expected",
    [
        ("IMG_20250610_081500.jpg", datetime(2025, 6, 10, 8, 15, 0)),
        ("VID_20250702_090000.mp4", datetime(2025, 7, 2, 9, 0, 0)),
        ("20250611_191500.jpg", datetime(2025, 6, 11, 19, 15, 0)),  # 삼성
        ("Screenshot_20250613-201000_KakaoTalk.jpg", datetime(2025, 6, 13, 20, 10, 0)),
        ("KakaoTalk_20250613_201000123.jpg", datetime(2025, 6, 13, 20, 10, 0)),
        ("2025-06-13 20.10.00.jpg", datetime(2025, 6, 13, 20, 10, 0)),
        ("PXL_20250612_101112345.jpg", datetime(2025, 6, 12, 19, 11, 12)),  # 픽셀: UTC → +9
    ],
)
def test_filename_patterns(name, expected):
    r = decide({}, name=name)
    assert (r.taken_at, r.source) == (expected, "filename")


@pytest.mark.parametrize("name", ["DSC00001.JPG", "IMG_1234.JPG", "MOV00001.mp4", "20251399_999999.jpg"])
def test_filename_without_date_falls_to_mtime(name):
    assert decide({}, name=name).source == "mtime"
