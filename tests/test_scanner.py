"""Phase 1: 폴더 탐색 + 촬영일시 추출 통합 테스트 (가짜 샘플 + 박사님 실제 샘플)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.scanner import analyze_folder, main, scan_folder


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


def test_scan_finds_only_media(analyzed_samples):
    root, manifest, scan, _ = analyzed_samples
    expected = {rel for rel, e in manifest.items() if e.kind in ("photo", "video")}
    assert {m.rel_path for m in scan.media} == expected


def test_scan_sidecars_errors_and_exclusions(analyzed_samples):
    root, _, scan, by_rel = analyzed_samples
    owner = by_rel["camera/DCIM/100MSDCF/DSC00020.JPG"].media
    assert [p.name for p in owner.sidecars] == ["DSC00020.XMP"]
    assert [p.name for p in scan.orphan_sidecars] == ["DSC00099.XMP"]
    assert [(p.name, why) for p, why in scan.errors] == [("empty.jpg", "0바이트 파일")]
    assert {p.name for p in scan.excluded_dirs} == {"$RECYCLE.BIN", ".thumbnails"}
    # AVCHD 관리 파일과 txt는 미디어가 아님
    for ext in (".bdm", ".mpl", ".cpi", ".txt"):
        assert scan.ignored[ext] >= 1
    assert by_rel["sony_card/PRIVATE/AVCHD/BDMV/STREAM/00000.MTS"].media.media_type == "video"


def test_dates_match_expected(analyzed_samples):
    """모든 가짜 샘플이 기대한 촬영일시·출처로 판정되는지."""
    _, manifest, _, by_rel = analyzed_samples
    wrong = []
    for rel, exp in manifest.items():
        if exp.kind not in ("photo", "video"):
            continue
        d = by_rel[rel].date
        got = (f"{d.taken_at:%Y-%m-%d %H:%M:%S}" if d.taken_at else None, d.source)
        if got != (exp.taken_at, exp.source):
            wrong.append(f"{rel}: 기대 {exp.taken_at, exp.source} / 결과 {got} / {d.notes}")
    assert not wrong, "\n".join(wrong)


def test_extra_info(analyzed_samples):
    _, _, _, by_rel = analyzed_samples
    a = by_rel["camera/DCIM/100MSDCF/DSC00030.JPG"]
    assert a.info.orientation == 6
    assert (a.info.width, a.info.height) == (64, 48)
    burst = by_rel["camera/DCIM/100MSDCF/BURST_B.JPG"]
    assert burst.date.subsec == "10"
    video = by_rel["phone/DCIM/Camera/VID_20250701_103000.mp4"]
    assert video.info.duration_sec and 0.5 < video.info.duration_sec < 2


def test_scan_is_read_only(generated_samples):
    """원본 폴더의 파일이 하나도 바뀌거나 생기지 않아야 한다 (CLAUDE.md 3절 1항)."""
    root, _ = generated_samples
    before = _snapshot(root)
    analyze_folder(root)
    assert _snapshot(root) == before


def test_cli_table_and_report(generated_samples, capsys):
    root, _ = generated_samples
    assert main([str(root)]) == 0
    out = capsys.readouterr().out
    assert "camera/DCIM/100MSDCF/DSC00001.JPG" in out
    assert "짝 없는 사이드카 1개" in out

    assert main([str(root), "--report"]) == 0
    out = capsys.readouterr().out
    assert "OLDCAM V-1" in out
    assert "동영상 시간대 의심" in out


def test_private_wx50_photos(private_samples):
    """박사님 WX50 사진: 모두 EXIF로 판정, 기종 SONY DSC-WX50, 원본 무변경."""
    before = _snapshot(private_samples)
    scan, analyzed = analyze_folder(private_samples)
    photos = [a for a in analyzed if a.media.path.suffix.lower() == ".jpg"]
    assert photos
    for a in photos:
        assert a.date.source == "exif", a.media.rel_path
        assert (a.info.make, a.info.model) == ("SONY", "DSC-WX50")
        assert a.date.subsec is None  # WX50은 서브초를 기록하지 않음
    assert _snapshot(private_samples) == before


def test_private_wx50_videos(private_samples):
    """박사님 WX50 동영상(AVCHD .MTS, MP4): 촬영 시작 + 영상 길이 ≈ 파일 수정일(카메라가 파일을 닫은 시각, 현지 시간).

    9시간 어긋나면(UTC로 잘못 변환) 실패한다.
    """
    _, analyzed = analyze_folder(private_samples)
    videos = [a for a in analyzed if a.media.media_type == "video"]
    if not videos:
        pytest.skip("개인 샘플에 동영상이 없음")
    for a in videos:
        assert a.date.source == "video_meta", a.media.rel_path
        closed = datetime.fromtimestamp(a.media.mtime)
        end = a.date.taken_at + timedelta(seconds=a.info.duration_sec or 0)
        assert abs(end - closed) <= timedelta(seconds=60), f"{a.media.rel_path}: {a.date.taken_at} / 수정일 {closed}"
        assert (a.info.make, a.info.model) == ("SONY", "DSC-WX50"), a.media.rel_path  # MTS 번호식 제조사, MP4는 THM에서
    mp4 = [a for a in videos if a.media.path.suffix.lower() == ".mp4"]
    for a in mp4:  # MP4 옆의 .THM(작은 미리보기) 파일은 짝으로 함께 복사된다
        assert [p.suffix.upper() for p in a.media.sidecars] == [".THM"]
