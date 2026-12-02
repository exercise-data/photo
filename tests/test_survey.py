"""Phase 1: 기종 조사 보고서 테스트."""

from __future__ import annotations

from app.scanner import AnalyzedFile
from app.survey import (
    NO_MODEL,
    SUSPECT_INVALID,
    SUSPECT_VIDEO_LOCAL,
    build_survey,
    format_survey,
    model_name,
)


def test_model_name():
    assert model_name("SONY", "DSC-WX50") == "SONY DSC-WX50"
    assert model_name("Canon", "Canon PowerShot S95") == "Canon PowerShot S95"
    assert model_name(None, None) == NO_MODEL


def _survey(analyzed_samples):
    _, _, scan, by_rel = analyzed_samples
    analyzed: list[AnalyzedFile] = list(by_rel.values())
    return scan, {s.name: s for s in build_survey(analyzed)}


def test_groups_by_model(analyzed_samples):
    _, groups = _survey(analyzed_samples)
    assert {"TESTCAM T-100", "SONY DSC-WX50", "OLDCAM V-1", NO_MODEL} <= set(groups)
    assert groups["SONY DSC-WX50"].total == 2
    assert groups["SONY DSC-WX50"].by_source["exif"] == 2


def test_flags_local_time_video_camera(analyzed_samples):
    """현지 시간을 기록하는 카메라 흉내 동영상만 9시간 의심으로 잡혀야 한다."""
    _, groups = _survey(analyzed_samples)
    assert groups["OLDCAM V-1"].suspects[SUSPECT_VIDEO_LOCAL] == ["old_camera/MOV00001.mp4"]
    flagged = [p for s in groups.values() for p in s.suspects.get(SUSPECT_VIDEO_LOCAL, [])]
    assert flagged == ["old_camera/MOV00001.mp4"]  # 정상 UTC 동영상은 잡히지 않음


def test_flags_invalid_dates(analyzed_samples):
    _, groups = _survey(analyzed_samples)
    assert "camera/DCIM/100MSDCF/DSC00040.JPG" in groups[NO_MODEL].suspects[SUSPECT_INVALID]


def test_format_contains_table(analyzed_samples):
    scan, groups = _survey(analyzed_samples)
    text = format_survey(scan, list(groups.values()))
    assert "기종 조사 보고서" in text
    assert "SONY DSC-WX50" in text
    assert "의심 사항" in text
