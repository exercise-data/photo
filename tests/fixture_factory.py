"""테스트용 가짜 사진·동영상 샘플 생성기.

실제 사진 대신 프로그램으로 만든 작은 파일로 규칙을 검증한다 (CLAUDE.md 3절 6항).
pytest에서는 conftest.py가 임시 폴더(개발 폴더 밖)에 만들어 쓴다.

직접 만들어 보고 싶으면:
    python -m tests.fixture_factory <출력 폴더>
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image

from app.config import find_tool

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 특별히 지정하지 않은 파일의 수정일(mtime). EXIF 등 다른 출처가 우선되는지 확인하려고 일부러 다르게 둔다.
DEFAULT_MTIME = "2025-11-30 12:00:00"


@dataclass(frozen=True)
class Expected:
    """샘플 1개에 대해 기대하는 판정 결과."""

    kind: str  # photo / video / sidecar / ignored / error
    taken_at: str | None = None  # 기대 촬영일시(현지 시각) "YYYY-MM-DD HH:MM:SS"
    source: str | None = None  # exif / video_meta / filename / mtime / unknown
    note: str = ""


# ── 도우미 ───────────────────────────────────────────────


def _run(args: list[str]) -> None:
    subprocess.run(args, check=True, capture_output=True, creationflags=NO_WINDOW)


def _tool(name: str) -> str:
    path = find_tool(name)
    if path is None:
        raise RuntimeError(f"{name}을(를) 찾을 수 없습니다")
    return str(path)


def _jpeg(
    path: Path, color: tuple[int, int, int], size: tuple[int, int] = (64, 48), right_color: tuple[int, int, int] | None = None
) -> None:
    """단색 JPEG. right_color를 주면 오른쪽 절반을 그 색으로 (회전 방향 확인용)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    if right_color:
        img.paste(right_color, (size[0] // 2, 0, size[0], size[1]))
    img.save(path, "JPEG", quality=90)


def _png(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 48), color).save(path, "PNG")


def _write_exif(path: Path, **tags: str) -> None:
    """ExifTool로 태그 기록. 한글 파일명 문제를 피하려고 ASCII 임시 이름에서 기록 후 되돌린다.

    태그 이름 끝에 '_num'을 붙이면 숫자 값 그대로 기록한다 (예: Orientation_num="6" → -Orientation#=6).
    """
    args = []
    for k, v in tags.items():
        name = k[:-4] + "#" if k.endswith("_num") else k
        args.append(f"-{name}={v}")
    tmp = path.with_name("__exif_tmp__" + path.suffix)
    path.rename(tmp)
    try:
        _run([_tool("exiftool"), "-q", "-overwrite_original", *args, str(tmp)])
    finally:
        tmp.rename(path)


def _video(path: Path, color: str, creation_time_utc: str | None, fmt: str = "mp4") -> None:
    """1초짜리 작은 동영상. creation_time_utc 예: '2025-07-01T01:30:00Z' (None이면 시간 정보 없음)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        _tool("ffmpeg"), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s=64x48:d=1:r=10",
        "-map_metadata", "-1",
    ]
    if fmt == "mpegts":
        args += ["-c:v", "mpeg2video", "-f", "mpegts"]
    else:
        args += ["-c:v", "mpeg4"]
        if creation_time_utc:
            args += ["-metadata", f"creation_time={creation_time_utc}"]
    _run([*args, str(path)])


def _set_mtime(path: Path, local: str) -> None:
    ts = datetime.strptime(local, "%Y-%m-%d %H:%M:%S").timestamp()
    os.utime(path, (ts, ts))


# ── 샘플 만들기 ──────────────────────────────────────────


def build_fixtures(root: Path) -> dict[str, Expected]:
    """root 아래에 샘플을 만들고, {상대경로(슬래시): 기대 결과}를 돌려준다."""
    root.mkdir(parents=True, exist_ok=True)
    m: dict[str, Expected] = {}
    special_mtime: dict[str, str] = {}

    cam = root / "camera" / "DCIM" / "100MSDCF"
    phone = root / "phone" / "DCIM" / "Camera"

    # 1) EXIF 정상 사진
    p = cam / "DSC00001.JPG"
    _jpeg(p, (200, 30, 30))
    _write_exif(p, Make="TESTCAM", Model="T-100", DateTimeOriginal="2025:05:05 10:20:30", CreateDate="2025:05:05 10:20:30")
    m["camera/DCIM/100MSDCF/DSC00001.JPG"] = Expected("photo", "2025-05-05 10:20:30", "exif")

    # 2) 같은 초 연사 — 서브초 있음: 파일명 순서와 반대로 서브초를 줘서 '서브초 우선' 확인
    for name, sub, color in [("BURST_A.JPG", "55", (10, 200, 10)), ("BURST_B.JPG", "10", (10, 150, 10))]:
        p = cam / name
        _jpeg(p, color)
        _write_exif(p, Make="TESTCAM", Model="T-100", DateTimeOriginal="2025:05:05 11:00:00", SubSecTimeOriginal=sub)
        m[f"camera/DCIM/100MSDCF/{name}"] = Expected(
            "photo", "2025-05-05 11:00:00", "exif", note=f"같은 초 연사, 서브초 {sub} (B가 먼저)"
        )

    # 3) 같은 초 연사 — 서브초 없음(WX50처럼): 파일명 순서로 정렬
    for name, color in [("DSC00011.JPG", (30, 30, 200)), ("DSC00012.JPG", (30, 30, 150))]:
        p = cam / name
        _jpeg(p, color)
        _write_exif(p, Make="SONY", Model="DSC-WX50", DateTimeOriginal="2025:05:05 12:00:00")
        m[f"camera/DCIM/100MSDCF/{name}"] = Expected("photo", "2025-05-05 12:00:00", "exif", note="같은 초, 서브초 없음 → 파일명 순")

    # 4) 회전된 세로 사진 (Orientation=6, 시계방향 90도 회전 필요)
    #    왼쪽 빨강·오른쪽 파랑 → 바르게 세우면 위쪽 빨강·아래쪽 파랑
    p = cam / "DSC00030.JPG"
    _jpeg(p, (220, 0, 0), size=(64, 48), right_color=(0, 0, 220))
    _write_exif(p, DateTimeOriginal="2025:05:06 09:00:00", Orientation_num="6")
    m["camera/DCIM/100MSDCF/DSC00030.JPG"] = Expected("photo", "2025-05-06 09:00:00", "exif", note="Orientation=6 세로")

    # 5) 사이드카: 짝 있는 것 / 짝 없는 것
    p = cam / "DSC00020.JPG"
    _jpeg(p, (90, 60, 30))
    _write_exif(p, DateTimeOriginal="2025:05:07 08:00:00")
    m["camera/DCIM/100MSDCF/DSC00020.JPG"] = Expected("photo", "2025-05-07 08:00:00", "exif")
    (cam / "DSC00020.XMP").write_text('<x:xmpmeta xmlns:x="adobe:ns:meta/"/>', encoding="utf-8")
    m["camera/DCIM/100MSDCF/DSC00020.XMP"] = Expected("sidecar", note="DSC00020.JPG의 짝")
    (cam / "DSC00099.XMP").write_text('<x:xmpmeta xmlns:x="adobe:ns:meta/"/>', encoding="utf-8")
    m["camera/DCIM/100MSDCF/DSC00099.XMP"] = Expected("sidecar", note="짝 없는 사이드카 → 보고만")

    # 6) 완전히 같은 파일(중복) — 1번 사진의 바이트 사본
    (root / "backup_copy").mkdir(exist_ok=True)
    shutil.copyfile(cam / "DSC00001.JPG", root / "backup_copy" / "DSC00001_copy.JPG")
    m["backup_copy/DSC00001_copy.JPG"] = Expected("photo", "2025-05-05 10:20:30", "exif", note="DSC00001.JPG와 동일(중복)")

    # 7) 비정상 날짜(1985년) — 수정일도 1985년이라 다른 출처로도 구제 불가
    p = cam / "DSC00040.JPG"
    _jpeg(p, (60, 60, 60))
    _write_exif(p, DateTimeOriginal="1985:01:01 00:00:00")
    special_mtime["camera/DCIM/100MSDCF/DSC00040.JPG"] = "1985-01-01 00:00:00"
    m["camera/DCIM/100MSDCF/DSC00040.JPG"] = Expected("photo", None, "unknown", note="1990년 이전 → _미확인날짜")

    # 8) EXIF 없는 사진 — 메신저로 받은 사진 (수정일만 단서)
    p = root / "messenger" / "received_photo.jpg"
    _jpeg(p, (250, 250, 0))
    special_mtime["messenger/received_photo.jpg"] = "2025-06-01 09:00:00"
    m["messenger/received_photo.jpg"] = Expected("photo", "2025-06-01 09:00:00", "mtime")

    # 9) 파일명 패턴 (EXIF 없음)
    _jpeg(phone / "IMG_20250610_081500.jpg", (0, 200, 200))
    m["phone/DCIM/Camera/IMG_20250610_081500.jpg"] = Expected("photo", "2025-06-10 08:15:00", "filename")
    _jpeg(phone / "20250611_191500.jpg", (0, 150, 200))
    m["phone/DCIM/Camera/20250611_191500.jpg"] = Expected("photo", "2025-06-11 19:15:00", "filename", note="삼성 형식")
    _jpeg(phone / "PXL_20250612_101112345.jpg", (0, 100, 200))
    m["phone/DCIM/Camera/PXL_20250612_101112345.jpg"] = Expected(
        "photo", "2025-06-12 19:11:12", "filename", note="픽셀 파일명은 UTC로 알려져 있음 → +9시간 (확인 필요)"
    )
    _png(root / "phone" / "Pictures" / "Screenshots" / "Screenshot_20250613-201000.png", (200, 0, 200))
    m["phone/Pictures/Screenshots/Screenshot_20250613-201000.png"] = Expected("photo", "2025-06-13 20:10:00", "filename")

    # 10) 동영상: UTC 기록 → 현지 변환 / 시간 정보 없음 → 파일명
    _video(phone / "VID_20250701_103000.mp4", "red", "2025-07-01T01:30:00Z")
    m["phone/DCIM/Camera/VID_20250701_103000.mp4"] = Expected(
        "video", "2025-07-01 10:30:00", "video_meta", note="UTC 01:30 → 서울 10:30"
    )
    _video(phone / "VID_20250702_090000.mp4", "green", None)
    m["phone/DCIM/Camera/VID_20250702_090000.mp4"] = Expected("video", "2025-07-02 09:00:00", "filename", note="메타데이터 시간 없음")

    # 10-1) 현지 시간을 UTC 자리에 기록하는 옛 카메라 흉내 (기종 조사 보고서의 9시간 의심 대상)
    #       실제 촬영 2025-07-03 15:00(서울)인데 15:00을 그대로 기록 → 규칙대로 변환하면 07-04 00:00으로 틀어짐
    p = root / "old_camera" / "MOV00001.mp4"
    _video(p, "yellow", "2025-07-03T15:00:00Z")
    _run([_tool("exiftool"), "-q", "-overwrite_original", "-UserData:Make=OLDCAM", "-UserData:Model=V-1", str(p)])
    special_mtime["old_camera/MOV00001.mp4"] = "2025-07-03 15:00:30"
    m["old_camera/MOV00001.mp4"] = Expected(
        "video", "2025-07-04 00:00:00", "video_meta", note="현지 시간 기록 카메라 흉내 → 보고서 9시간 의심 대상"
    )

    # 11) 소니 AVCHD 폴더 구조 (.MTS만 미디어, 나머지는 관리 파일)
    avchd = root / "sony_card" / "PRIVATE" / "AVCHD" / "BDMV"
    _video(avchd / "STREAM" / "00000.MTS", "blue", None, fmt="mpegts")
    m["sony_card/PRIVATE/AVCHD/BDMV/STREAM/00000.MTS"] = Expected(
        "video", DEFAULT_MTIME, "mtime", note="가짜 MTS라 날짜 메타데이터 없음 → 수정일 (실제 WX50 MTS는 개인 샘플로 검증)"
    )
    for rel in ["INDEX.BDM", "MOVIEOBJ.BDM", "PLAYLIST/00000.MPL", "CLIPINF/00000.CPI"]:
        f = avchd / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"\x00" * 16)
        m[f"sony_card/PRIVATE/AVCHD/BDMV/{rel}"] = Expected("ignored", note="AVCHD 관리 파일")

    # 12) 한글·공백 파일명
    p = root / "가족 여행" / "바닷가 사진.jpg"
    _jpeg(p, (0, 80, 160))
    _write_exif(p, DateTimeOriginal="2025:08:15 15:30:00")
    m["가족 여행/바닷가 사진.jpg"] = Expected("photo", "2025-08-15 15:30:00", "exif", note="한글·공백 경로")

    # 13) 0바이트 파일, 제외 폴더, 지원하지 않는 파일
    (root / "messenger" / "empty.jpg").write_bytes(b"")
    m["messenger/empty.jpg"] = Expected("error", note="0바이트 → 건너뛰고 보고")
    _jpeg(root / "$RECYCLE.BIN" / "deleted.jpg", (1, 1, 1))
    m["$RECYCLE.BIN/deleted.jpg"] = Expected("ignored", note="시스템 폴더")
    _jpeg(root / "phone" / "DCIM" / ".thumbnails" / "thumb.jpg", (2, 2, 2))
    m["phone/DCIM/.thumbnails/thumb.jpg"] = Expected("ignored", note="안드로이드 썸네일 폴더")
    (root / "messenger" / "memo.txt").write_text("not media", encoding="utf-8")
    m["messenger/memo.txt"] = Expected("ignored", note="지원하지 않는 형식")

    # 마지막에 수정일 일괄 지정 (ExifTool 기록이 수정일을 바꾸므로 맨 끝에)
    for rel in m:
        f = root / rel
        if f.is_file():
            _set_mtime(f, special_mtime.get(rel, DEFAULT_MTIME))
    return m


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("사용법: python -m tests.fixture_factory <출력 폴더>")
        sys.exit(1)
    out = Path(sys.argv[1])
    manifest = build_fixtures(out)
    for rel, exp in manifest.items():
        print(f"{exp.kind:8} {exp.source or '-':10} {exp.taken_at or '-':19}  {rel}  {exp.note}")
    print(f"\n{len(manifest)}개 항목 생성: {out}")
