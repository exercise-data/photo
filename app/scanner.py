"""원본 폴더 탐색: 미디어 파일 판별, 제외 폴더, 사이드카 짝짓기 (PRD F2).

원본은 **읽기만** 한다. 이 모듈은 어떤 파일도 만들거나 바꾸지 않는다.

명령줄 사용:
    python -m app.scanner <폴더>            파일별 촬영일시·출처 표
    python -m app.scanner <폴더> --report   기종 조사 보고서 (PRD F3.5)
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from app.config import DEFAULT_TIMEZONE
from app.metadata import DateResult, MediaInfo, MetadataReader, determine_date, extract_info, with_sidecar_camera

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
RAW_EXT = {".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2", ".raf", ".dng"}
VIDEO_EXT = {
    ".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mts", ".m2ts", ".mkv",
    # 옛 형식 (2026-12 예전 외장하드 기종 조사 후 추가): 윈도우 동영상, 옛 디지털카메라 MPEG, 옛 국산 휴대폰(3GP 계열)
    ".wmv", ".mpg", ".mpeg", ".skm", ".k3g",
}
SIDECAR_EXT = {".xmp", ".thm", ".aae", ".lrv"}
MEDIA_EXT = PHOTO_EXT | RAW_EXT | VIDEO_EXT

# 들어가지 않는 폴더 (소문자 비교)
EXCLUDED_DIRS = {"$recycle.bin", "system volume information", ".thumbnails", ".photoarchive"}

# 사이드카가 어떤 종류의 본 파일과 짝이 되는지 우선순위
_SIDECAR_PRIORITY = {
    ".xmp": ("raw", "photo", "video"),
    ".aae": ("photo", "raw", "video"),
    ".thm": ("video", "photo", "raw"),
    ".lrv": ("video", "photo", "raw"),
}


def media_type_of(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext in PHOTO_EXT:
        return "photo"
    if ext in RAW_EXT:
        return "raw"
    if ext in VIDEO_EXT:
        return "video"
    return None


@dataclass
class MediaFile:
    path: Path
    rel_path: str  # 원본 폴더 기준 상대경로 (슬래시 구분)
    media_type: str  # photo / raw / video
    size: int
    mtime: float
    sidecars: list[Path] = field(default_factory=list)


@dataclass
class ScanResult:
    root: Path
    media: list[MediaFile] = field(default_factory=list)
    orphan_sidecars: list[Path] = field(default_factory=list)  # 짝 없는 사이드카 (복사 안 함, 보고)
    errors: list[tuple[Path, str]] = field(default_factory=list)  # 0바이트·읽기 오류
    ignored: Counter = field(default_factory=Counter)  # 지원하지 않는 파일, 확장자별 개수
    excluded_dirs: list[Path] = field(default_factory=list)


@dataclass
class AnalyzedFile:
    media: MediaFile
    date: DateResult
    info: MediaInfo


def scan_folder(root: Path) -> ScanResult:
    """root 아래를 재귀 탐색한다. 결과는 상대경로 순으로 정렬."""
    root = Path(root)
    result = ScanResult(root=root)
    sidecars: list[Path] = []
    # (폴더, 소문자 이름) → 파일 / (폴더, 소문자 stem) → 파일들
    by_name: dict[tuple[str, str], MediaFile] = {}
    by_stem: dict[tuple[str, str], list[MediaFile]] = {}

    def on_error(err: OSError) -> None:
        result.errors.append((Path(err.filename or root), f"폴더를 읽을 수 없음: {err.strerror}"))

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        keep = []
        for d in sorted(dirnames):
            if d.lower() in EXCLUDED_DIRS:
                result.excluded_dirs.append(Path(dirpath) / d)
            else:
                keep.append(d)
        dirnames[:] = keep

        for name in sorted(filenames):
            path = Path(dirpath) / name
            ext = path.suffix.lower()
            if ext in SIDECAR_EXT:
                sidecars.append(path)
                continue
            mtype = media_type_of(path)
            if mtype is None:
                result.ignored[ext or "(확장자 없음)"] += 1
                continue
            try:
                st = path.stat()
            except OSError as e:
                result.errors.append((path, f"파일 정보를 읽을 수 없음: {e.strerror}"))
                continue
            if st.st_size == 0:
                result.errors.append((path, "0바이트 파일"))
                continue
            mf = MediaFile(path, path.relative_to(root).as_posix(), mtype, st.st_size, st.st_mtime)
            result.media.append(mf)
            key_dir = str(path.parent).lower()
            by_name[(key_dir, name.lower())] = mf
            by_stem.setdefault((key_dir, path.stem.lower()), []).append(mf)

    # 사이드카 짝짓기: "DSC_1234.xmp" → DSC_1234.*,  "DSC_1234.NEF.xmp" → DSC_1234.NEF
    for sc in sidecars:
        key_dir = str(sc.parent).lower()
        inner = Path(sc.stem)
        owner = None
        if inner.suffix.lower() in MEDIA_EXT:
            owner = by_name.get((key_dir, inner.name.lower()))
        if owner is None:
            candidates = by_stem.get((key_dir, sc.stem.lower()), [])
            for kind in _SIDECAR_PRIORITY.get(sc.suffix.lower(), ("raw", "photo", "video")):
                owner = next((c for c in candidates if c.media_type == kind), None)
                if owner:
                    break
        if owner:
            owner.sidecars.append(sc)
        else:
            result.orphan_sidecars.append(sc)

    result.media.sort(key=lambda m: m.rel_path)
    return result


def analyze_folder(root: Path, tz_name: str = DEFAULT_TIMEZONE, progress=None) -> tuple[ScanResult, list[AnalyzedFile]]:
    """탐색 + 메타데이터 읽기 + 촬영일시 결정."""
    scan = scan_folder(root)
    # 동영상 옆의 .THM(작은 미리보기 JPEG)도 함께 읽는다 — 동영상에 없는 기종 정보가 들어 있다
    thm = {m.path: s for m in scan.media if m.media_type == "video" for s in m.sidecars if s.suffix.lower() == ".thm"}
    with MetadataReader() as reader:
        tags_by_path = reader.read([m.path for m in scan.media] + list(thm.values()), progress=progress)
    analyzed = []
    for m in scan.media:
        tags = tags_by_path.get(m.path, {})
        if m.path in thm:
            tags = with_sidecar_camera(tags, tags_by_path.get(thm[m.path], {}))
        info = extract_info(tags)
        date = determine_date(tags, m.media_type, m.path.name, m.mtime, tz_name)
        if info.error:
            date.notes.insert(0, f"메타데이터 읽기 문제: {info.error}")
        analyzed.append(AnalyzedFile(m, date, info))
    return scan, analyzed


# ── 명령줄 ───────────────────────────────────────────────


def _print_table(scan: ScanResult, analyzed: list[AnalyzedFile]) -> None:
    for a in analyzed:
        when = f"{a.date.taken_at:%Y-%m-%d %H:%M:%S}" if a.date.taken_at else "-"
        note = " / ".join(a.date.notes)
        print(f"{a.media.media_type:5}  {when:19}  {a.date.source:10}  {a.media.rel_path}" + (f"  ({note})" if note else ""))
    print()
    counts = Counter(a.date.source for a in analyzed)
    print(f"미디어 {len(analyzed)}개  |  " + "  ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if scan.orphan_sidecars:
        print(f"짝 없는 사이드카 {len(scan.orphan_sidecars)}개: " + ", ".join(p.name for p in scan.orphan_sidecars[:10]))
    if scan.errors:
        print(f"건너뛴 파일 {len(scan.errors)}개:")
        for p, why in scan.errors[:20]:
            print(f"  - {p}  ({why})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.scanner", description="원본 폴더를 읽기 전용으로 조사합니다.")
    parser.add_argument("folder", type=Path, help="조사할 원본 폴더")
    parser.add_argument("--report", action="store_true", help="기종 조사 보고서 출력")
    parser.add_argument("--tz", default=DEFAULT_TIMEZONE, help=f"기본 시간대 (기본값 {DEFAULT_TIMEZONE})")
    args = parser.parse_args(argv)

    if not args.folder.is_dir():
        print(f"폴더가 없습니다: {args.folder}", file=sys.stderr)
        return 2

    def progress(done: int, total: int) -> None:
        print(f"\r메타데이터 읽는 중… {done}/{total}", end="", file=sys.stderr, flush=True)

    scan, analyzed = analyze_folder(args.folder, args.tz, progress=progress)
    print(file=sys.stderr)

    if args.report:
        from app.survey import build_survey, format_survey

        print(format_survey(scan, build_survey(analyzed)))
    else:
        _print_table(scan, analyzed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
