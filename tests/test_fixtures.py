"""Phase 0: 테스트 샘플이 의도대로 만들어졌는지 확인.

ExifTool로 다시 읽어 보는 방식은 Phase 1의 메타데이터 읽기와 같은 방식(UTF-8 인자 파일)이라,
한글 경로를 ExifTool이 제대로 읽는지도 함께 확인한다.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path

from app.config import find_tool

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def read_tags(paths: list[Path], tmp_path: Path) -> dict[str, dict]:
    """ExifTool로 여러 파일의 태그를 한 번에 읽는다. 키는 파일 이름."""
    argfile = tmp_path / "args.txt"
    argfile.write_text("\n".join(str(p) for p in paths), encoding="utf-8")
    out = subprocess.run(
        [str(find_tool("exiftool")), "-j", "-n", "-charset", "filename=utf8", "-@", str(argfile)],
        capture_output=True, creationflags=NO_WINDOW, check=True,
    ).stdout
    return {Path(d["SourceFile"]).name: d for d in json.loads(out.decode("utf-8"))}


def test_all_samples_created(generated_samples):
    root, manifest = generated_samples
    missing = [rel for rel in manifest if not (root / rel).is_file()]
    assert not missing, f"만들어지지 않은 샘플: {missing}"
    assert len(manifest) >= 25


def test_exif_written_as_intended(generated_samples, tmp_path):
    root, _ = generated_samples
    cam = root / "camera" / "DCIM" / "100MSDCF"
    files = [
        cam / "DSC00001.JPG", cam / "BURST_A.JPG", cam / "BURST_B.JPG", cam / "DSC00011.JPG",
        cam / "DSC00030.JPG", root / "가족 여행" / "바닷가 사진.jpg", root / "messenger" / "received_photo.jpg",
    ]
    t = read_tags(files, tmp_path)

    assert t["DSC00001.JPG"]["DateTimeOriginal"] == "2025:05:05 10:20:30"
    assert t["DSC00001.JPG"]["Make"] == "TESTCAM"
    assert str(t["BURST_A.JPG"]["SubSecTimeOriginal"]) == "55"
    assert str(t["BURST_B.JPG"]["SubSecTimeOriginal"]) == "10"
    assert "SubSecTimeOriginal" not in t["DSC00011.JPG"]  # WX50처럼 서브초 없음
    assert t["DSC00030.JPG"]["Orientation"] == 6
    assert t["바닷가 사진.jpg"]["DateTimeOriginal"] == "2025:08:15 15:30:00"  # 한글 경로 읽기
    assert "DateTimeOriginal" not in t["received_photo.jpg"]  # EXIF 없음


def test_video_creation_time(generated_samples, tmp_path):
    root, _ = generated_samples
    phone = root / "phone" / "DCIM" / "Camera"
    t = read_tags([phone / "VID_20250701_103000.mp4", phone / "VID_20250702_090000.mp4"], tmp_path)
    assert t["VID_20250701_103000.mp4"]["CreateDate"] == "2025:07:01 01:30:00"  # UTC로 기록됨
    assert t["VID_20250702_090000.mp4"].get("CreateDate", "0000:00:00 00:00:00").startswith("0000")


def test_mtime_and_special_files(generated_samples):
    root, _ = generated_samples
    mtime = datetime.fromtimestamp((root / "messenger" / "received_photo.jpg").stat().st_mtime)
    assert mtime == datetime(2025, 6, 1, 9, 0, 0)
    assert (root / "messenger" / "empty.jpg").stat().st_size == 0
    original = (root / "camera" / "DCIM" / "100MSDCF" / "DSC00001.JPG").read_bytes()
    assert (root / "backup_copy" / "DSC00001_copy.JPG").read_bytes() == original


def test_samples_outside_repo(generated_samples):
    """테스트 출력이 개발 폴더 밖에 만들어지는지 (CLAUDE.md 3절 9항)."""
    root, _ = generated_samples
    repo = Path(__file__).resolve().parent.parent
    assert repo not in root.resolve().parents


def test_private_samples_readable(private_samples, tmp_path):
    """박사님 실제 샘플: 모든 사진에서 촬영일시와 기종을 읽을 수 있는지."""
    photos = [p for p in private_samples.rglob("*") if p.suffix.lower() in {".jpg", ".jpeg"}]
    assert photos
    tags = read_tags(photos, tmp_path)
    for name, d in tags.items():
        assert "DateTimeOriginal" in d, f"{name}: 촬영일시 없음"
        assert d.get("Make"), f"{name}: 제조사 정보 없음"
