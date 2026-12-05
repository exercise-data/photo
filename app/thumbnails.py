"""썸네일 생성·캐시 (PRD F6).

- 긴 변 400px WebP, 보관 드라이브의 .photoarchive/thumbs/ab/cd/<sha256>.webp
- PC 썸네일 캐시(%LOCALAPPDATA%\\PhotoArchive\\thumbs\\…)에 사본 → 보관 드라이브를 빼도 타임라인에 보임 (F6.5)
- 사진: Pillow (HEIC는 pillow-heif), EXIF 회전 반영
- RAW: 파일 안에 들어 있는 미리보기 JPEG을 ExifTool로 꺼냄 (RAW 현상은 하지 않음)
- 동영상: FFmpeg로 1초 지점(짧으면 첫 장면) 한 장

보관된 원본 사진은 읽기만 한다. 썸네일은 프로그램 전용 캐시라 다시 만들 수 있다.

명령줄:
    python -m app.thumbnails [--limit N]   연결된 보관 드라이브에서 아직 없는 썸네일 만들기
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

import exiftool
import pillow_heif
from PIL import Image, ImageFile, ImageOps

from app.config import APP_DIR_NAME, THUMB_LONG_SIDE, THUMB_QUALITY, app_data_dir, find_tool
from app.db import bump_revision, open_library
from app.drives import DriveInfo, drive_file

pillow_heif.register_heif_opener()

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RAW_PREVIEW_TAGS = ("JpgFromRaw", "PreviewImage", "ThumbnailImage")  # 큰 것부터 시도
VIDEO_TIMEOUT = 120

# EXIF Orientation 값 → 바로 세우는 방법
_ORIENTATION_OPS = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


class ThumbnailError(Exception):
    pass


# ── 위치 ────────────────────────────────────────────────


def thumb_rel(sha256: str) -> str:
    return f"thumbs/{sha256[:2]}/{sha256[2:4]}/{sha256}.webp"


def drive_thumb_path(drive_root: Path, sha256: str) -> Path:
    return Path(drive_root) / APP_DIR_NAME / thumb_rel(sha256)


def pc_thumb_path(sha256: str) -> Path:
    return app_data_dir() / thumb_rel(sha256)


def find_thumbnail(sha256: str, drive_root: Path | None) -> Path | None:
    """보관 드라이브(연결돼 있으면) → PC 캐시 순으로 썸네일을 찾는다. 없으면 None(자리표시)."""
    if drive_root is not None:
        p = drive_thumb_path(drive_root, sha256)
        if p.is_file():
            return p
    p = pc_thumb_path(sha256)
    return p if p.is_file() else None


def _copy_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".partial")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)


# ── 그림 읽기 ────────────────────────────────────────────


def apply_orientation(img: Image.Image, orientation: int | None) -> Image.Image:
    op = _ORIENTATION_OPS.get(orientation or 1)
    return img.transpose(op) if op is not None else img


def _normalize_mode(img: Image.Image) -> Image.Image:
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        return img.convert("RGBA")
    return img.convert("RGB") if img.mode != "RGB" else img


def video_frame(src: Path, long_side: int = THUMB_LONG_SIDE) -> Image.Image:
    ffmpeg = find_tool("ffmpeg")
    if ffmpeg is None:
        raise ThumbnailError("FFmpeg을 찾을 수 없습니다")
    scale = f"scale={long_side}:{long_side}:force_original_aspect_ratio=decrease"
    last_err = ""
    for seek in ("1", "0"):  # 1초 지점, 영상이 1초보다 짧으면 첫 장면
        result = subprocess.run(
            [str(ffmpeg), "-v", "error", "-ss", seek, "-i", str(src), "-frames:v", "1", "-vf", scale,
             "-f", "image2pipe", "-vcodec", "png", "-"],
            capture_output=True, timeout=VIDEO_TIMEOUT, creationflags=NO_WINDOW,
        )
        if result.returncode == 0 and result.stdout:
            return Image.open(BytesIO(result.stdout))
        last_err = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        last_err = last_err[0]
    info = probe_video(src)
    if not info.get("width"):
        if info.get("duration_sec"):
            raise ThumbnailError("소리만 있는 파일(녹음 등) — 보여 줄 장면이 없음")
        raise ThumbnailError(f"동영상 파일이 손상되었거나 끝까지 저장되지 않음 {last_err}".strip())
    raise ThumbnailError(f"동영상에서 장면을 꺼낼 수 없음 {last_err}".strip())


def probe_video(src: Path) -> dict:
    """FFprobe로 동영상 가로·세로·길이. 실패하면 빈 사전."""
    ffprobe = find_tool("ffprobe")
    if ffprobe is None:
        return {}
    result = subprocess.run(
        [str(ffprobe), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration",
         "-of", "json", str(src)],
        capture_output=True, timeout=VIDEO_TIMEOUT, creationflags=NO_WINDOW,
    )
    try:
        data = json.loads(result.stdout.decode("utf-8"))
        stream = (data.get("streams") or [{}])[0]
        duration = data.get("format", {}).get("duration")
        return {"width": stream.get("width"), "height": stream.get("height"),
                "duration_sec": float(duration) if duration else None}
    except (ValueError, IndexError):
        return {}


class ThumbnailMaker:
    """썸네일을 만드는 도구. RAW가 나오면 ExifTool을 한 번 띄워 두고 계속 쓴다.

    사용법:
        with ThumbnailMaker() as maker:
            maker.make(원본, "photo", 저장위치, orientation)
    """

    def __init__(self) -> None:
        self._et: exiftool.ExifTool | None = None

    def __enter__(self) -> ThumbnailMaker:
        return self

    def __exit__(self, *exc) -> None:
        if self._et is not None:
            self._et.terminate()

    def _embedded(self, src: Path, tags=RAW_PREVIEW_TAGS) -> bytes | None:
        """파일 안에 들어 있는 미리보기 그림(ExifTool). 없으면 None."""
        if self._et is None:
            path = find_tool("exiftool")
            if path is None:
                raise ThumbnailError("ExifTool을 찾을 수 없습니다")
            self._et = exiftool.ExifTool(executable=str(path), common_args=["-charset", "filename=utf8"], encoding="utf-8")
            self._et.run()
        for tag in tags:
            data = self._et.execute("-b", f"-{tag}", str(src), raw_bytes=True)
            if data and len(data) > 100:
                return data
        return None

    def _raw_preview(self, src: Path) -> bytes:
        data = self._embedded(src)
        if data is None:
            raise ThumbnailError("RAW 파일 안에 미리보기 그림이 없음")
        return data

    def load(self, src: Path, media_type: str, orientation: int | None = None, long_side: int = THUMB_LONG_SIDE) -> Image.Image:
        if media_type == "video":
            return video_frame(src, long_side)  # FFmpeg이 동영상 회전 정보를 자동 반영
        if media_type == "raw":
            img = Image.open(BytesIO(self._raw_preview(src)))
            if img.getexif().get(0x0112):  # 미리보기에 자체 회전 정보가 있으면 그것을
                return ImageOps.exif_transpose(img)
            return apply_orientation(img, orientation)  # 없으면 RAW의 회전 정보를
        try:
            img = Image.open(src)
            if img.format == "JPEG":
                img.draft("RGB", (long_side * 2, long_side * 2))  # 큰 JPEG을 작게 풀어서 빠르게
            img.load()  # 본 그림이 깨졌는지 여기서 확인
            return ImageOps.exif_transpose(img)
        except Exception as e:
            # 본 그림이 깨진 사진: 파일 안에 카메라가 넣어 둔 작은 미리보기가 있으면 그것을 쓴다 (원본은 그대로)
            data = self._embedded(src, ("PreviewImage", "ThumbnailImage"))
            if data is None:
                raise ThumbnailError(f"그림을 읽을 수 없음: {e}") from e
            preview = Image.open(BytesIO(data))
            ImageFile.LOAD_TRUNCATED_IMAGES = True  # 미리보기 끝이 조금 잘렸어도 보이는 만큼 (보기용 썸네일만)
            try:
                preview.load()
            except Exception as e2:
                raise ThumbnailError(f"그림을 읽을 수 없음: {e}") from e2
            finally:
                ImageFile.LOAD_TRUNCATED_IMAGES = False
            return apply_orientation(preview, orientation)

    def make(
        self, src: Path, media_type: str, dest: Path, orientation: int | None = None, long_side: int = THUMB_LONG_SIDE
    ) -> tuple[int, int]:
        """긴 변 long_side 이하로 줄인 그림을 dest(.webp)에 저장하고 크기를 돌려준다."""
        try:
            img = self.load(src, media_type, orientation, long_side)
            img = _normalize_mode(img)
            img.thumbnail((long_side, long_side), Image.Resampling.LANCZOS)  # 작은 그림은 키우지 않음
        except ThumbnailError:
            raise
        except Exception as e:  # 깨진 파일, 지원하지 않는 형식 등
            raise ThumbnailError(f"그림을 읽을 수 없음: {e}") from e
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".partial")
        img.save(tmp, "WEBP", quality=THUMB_QUALITY, method=4)
        os.replace(tmp, dest)
        return img.size


# ── 일괄 작업 ────────────────────────────────────────────


@dataclass
class ThumbReport:
    drive_label: str
    made: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    copied_to_pc: int = 0
    remaining: int = 0
    interrupted: bool = False


def generate_for_drive(drive: DriveInfo, limit: int | None = None, progress=None, should_stop=None) -> ThumbReport:
    """보관 드라이브에서 썸네일이 아직 없는 항목만 만든다(최근 사진부터). 실패는 기록하고 계속 진행."""
    report = ThumbReport(drive.label)
    lib = open_library(drive.root, drive.drive_id)
    try:
        rows = lib.execute(
            "SELECT id, sha256, rel_path, media_type, orientation, width, height, duration_sec FROM files "
            "WHERE thumb_status='pending' ORDER BY taken_at DESC"
        ).fetchall()
        todo = rows[:limit] if limit else rows
        report.remaining = len(rows) - len(todo)
        with ThumbnailMaker() as maker:
            for n, row in enumerate(todo, 1):
                if (should_stop and should_stop()) or not drive_file(drive.root).is_file():  # 중지 요청 또는 드라이브 분리
                    report.interrupted = True
                    report.remaining += len(todo) - n + 1
                    break
                _make_one(maker, drive, lib, row, report)
                if progress:
                    progress(n, len(todo), row["rel_path"])
        report.copied_to_pc = sync_pc_cache(drive, lib)
    finally:
        lib.close()
    return report


def _make_one(maker: ThumbnailMaker, drive: DriveInfo, lib: sqlite3.Connection, row, report: ThumbReport) -> None:
    src = drive.root / row["rel_path"]
    dest = drive_thumb_path(drive.root, row["sha256"])
    try:
        if not src.is_file():
            # 목록을 읽은 뒤 날짜이동으로 자리가 바뀌었을 수 있음 → 지금 기록된 자리로 다시
            now = lib.execute("SELECT rel_path FROM files WHERE id=?", (row["id"],)).fetchone()
            if now is not None and now[0] != row["rel_path"]:
                src = drive.root / now[0]
        if not src.is_file():
            raise ThumbnailError("보관된 파일을 찾을 수 없음")
        if not dest.is_file():
            maker.make(src, row["media_type"], dest, row["orientation"])
        updates = {"thumb_status": "done", "thumb_error": None}
        if row["media_type"] == "video" and not (row["width"] and row["height"] and row["duration_sec"]):
            info = probe_video(src)  # ExifTool이 못 읽은 동영상 정보 보충 (PLAN Phase 3)
            for key in ("width", "height", "duration_sec"):
                if not row[key] and info.get(key):
                    updates[key] = info[key]
        report.made += 1
    except (ThumbnailError, OSError, subprocess.TimeoutExpired) as e:
        updates = {"thumb_status": "failed", "thumb_error": str(e)}
        report.failed.append((row["rel_path"], str(e)))
    with lib:
        sets = ", ".join(f"{k}=?" for k in updates)
        lib.execute(f"UPDATE files SET {sets} WHERE id=?", [*updates.values(), row["id"]])
        if updates.keys() & {"width", "height", "duration_sec"}:
            bump_revision(lib)  # 통합 목록(타임라인 정보)도 다시 맞추도록


def sync_pc_cache(drive: DriveInfo, lib: sqlite3.Connection) -> int:
    """드라이브에 있는 썸네일 중 PC 캐시에 없는 것을 복사한다. 복사한 개수를 돌려준다."""
    copied = 0
    for (sha,) in lib.execute("SELECT sha256 FROM files WHERE thumb_status='done'"):
        pc = pc_thumb_path(sha)
        src = drive_thumb_path(drive.root, sha)
        if not pc.is_file() and src.is_file():
            _copy_file(src, pc)
            copied += 1
    return copied


def reset_failed(drive: DriveInfo) -> int:
    """실패한 항목을 다시 시도하도록 되돌린다 (예: FFmpeg 설치 후)."""
    lib = open_library(drive.root, drive.drive_id)
    try:
        with lib:
            return lib.execute("UPDATE files SET thumb_status='pending', thumb_error=NULL WHERE thumb_status='failed'").rowcount
    finally:
        lib.close()


# ── 명령줄 ───────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    from app.catalog import connect

    parser = argparse.ArgumentParser(prog="python -m app.thumbnails", description="썸네일 만들기")
    parser.add_argument("--limit", type=int, help="이번에 만들 최대 개수")
    parser.add_argument("--retry-failed", action="store_true", help="실패했던 항목도 다시 시도")
    args = parser.parse_args(argv)

    session = connect()
    try:
        storages = [d for d in session.drives if d.role == "storage"]
        if not storages:
            print("연결된 보관 드라이브가 없습니다.")
            return 1
        for drive in storages:
            if args.retry_failed:
                reset_failed(drive)

            def progress(done: int, total: int, name: str) -> None:
                print(f"\r[{drive.label}] 썸네일 {done}/{total}  {name[-40:]:40}", end="", file=sys.stderr, flush=True)

            r = generate_for_drive(drive, args.limit, progress=progress)
            print(file=sys.stderr)
            print(f"[{r.drive_label}] 새로 만듦 {r.made}개, 실패 {len(r.failed)}개, PC 캐시로 복사 {r.copied_to_pc}개"
                  + (f", 남음 {r.remaining}개" if r.remaining else ""))
            for rel, why in r.failed[:20]:
                print(f"  실패: {rel} — {why}")
        return 0
    finally:
        session.catalog.close()


if __name__ == "__main__":
    sys.exit(main())
