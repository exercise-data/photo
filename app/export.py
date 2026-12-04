"""내보내기 (PRD F12.8): 고른 사진을 박사님이 지정한 폴더로 '복사'한다. 보관 드라이브의 파일은 그대로.

- 복사 절차는 가져오기와 같다: *.partial(임시 이름)로 쓰기 → 해시 확인 → 최종 이름으로 바꾸기.
- 받는 폴더의 기존 파일은 덮어쓰지 않는다. 이름이 겹치면 _001, _002 …
- 보관·백업 드라이브 안, 가져오기 원본으로 쓰인 폴더 안은 받는 폴더로 고를 수 없다.
- 연결되지 않은 드라이브에 있는 사진은 건너뛰고 "보관N 연결 필요"로 알린다.
- 받는 폴더에는 사진 파일만 만든다(.photoarchive 등 프로그램 파일을 만들지 않음). 파일 이름은 보관 드라이브의 이름 그대로
  (예: 2026-12-02_140312.jpg) → 이름순 = 시간순.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from app.config import app_data_dir
from app.db import open_jobs
from app.drives import DriveInfo, paths_overlap, read_drive
from app.importer import MAX_SUFFIX, CopyError, copy_with_hash, sha256_file

SPACE_MARGIN = 50 * 1024 * 1024  # 남은 공간 여유 (50MB)


@dataclass
class ExportItem:
    sha: str
    src: Path
    name: str
    size: int


def source_roots() -> list[Path]:
    """지금까지 가져오기 원본으로 쓰인 폴더 (jobs.db 기록)."""
    jobs = open_jobs(app_data_dir())
    try:
        out = []
        for r in jobs.execute("SELECT source_roots FROM import_jobs"):
            out += [Path(p) for p in json.loads(r[0] or "[]")]
        return out
    finally:
        jobs.close()


def forbidden_reason(dest: Path, drives: list[DriveInfo], sources: list[Path]) -> str | None:
    """받는 폴더로 쓸 수 없는 이유. 쓸 수 있으면 None."""
    if not dest.is_absolute():
        return "받는 폴더는 전체 경로(예: C:\\사진 내보내기)로 고르세요"
    if not dest.is_dir():
        return f"폴더가 없습니다: {dest}"
    for d in drives:
        if paths_overlap(dest, d.root):
            kind = "보관" if d.role == "storage" else "백업"
            return f"{d.label}({kind} 드라이브) 안에는 내보낼 수 없습니다. 다른 폴더를 고르세요"
    for p in [dest, *dest.parents]:  # 연결 목록에 없더라도 등록된 드라이브 안이면 막는다
        info = read_drive(p)
        if info:
            return f"등록된 드라이브({info.label}) 안에는 내보낼 수 없습니다. 다른 폴더를 고르세요"
    for s in sources:
        try:
            if paths_overlap(dest, s):
                return f"가져오기 원본으로 쓴 폴더({s})와 겹칩니다. 원본 폴더에는 아무것도 쓰지 않습니다"
        except OSError:
            continue
    return None


def collect(conn: sqlite3.Connection, shas: list[str], drives: dict[str, DriveInfo]) -> tuple[list[ExportItem], Counter]:
    """내보낼 파일과, 드라이브가 연결되지 않아 못 내보내는 수(드라이브 이름별)."""
    items: list[ExportItem] = []
    offline: Counter = Counter()
    for i in range(0, len(shas), 500):
        chunk = shas[i:i + 500]
        rows = conn.execute(
            "SELECT f.sha256, f.drive_id, f.rel_path, f.file_size, COALESCE(d.label, substr(f.drive_id, 1, 8)) AS label "
            f"FROM files f LEFT JOIN drives d ON d.drive_id = f.drive_id WHERE f.sha256 IN ({', '.join('?' for _ in chunk)})",
            chunk,
        ).fetchall()
        by_sha: dict[str, list] = {}
        for r in rows:
            by_sha.setdefault(r["sha256"], []).append(r)
        for sha in chunk:
            cands = by_sha.get(sha, [])
            here = next((r for r in cands if r["drive_id"] in drives), None)
            if here is None:
                if cands:
                    offline[cands[0]["label"]] += 1
                continue
            items.append(ExportItem(sha, drives[here["drive_id"]].root / here["rel_path"],
                                    Path(here["rel_path"]).name, here["file_size"] or 0))
    return items, offline


def check(items: list[ExportItem], offline: Counter, dest: Path) -> dict:
    """시작 전 요약: 개수·용량·남은 공간·못 내보내는 사진."""
    need = sum(it.size for it in items)
    try:
        free = shutil.disk_usage(dest).free
    except OSError:
        free = None
    return {"files": len(items), "bytes": need, "free": free, "enough": free is None or need + SPACE_MARGIN <= free,
            "offline": dict(offline), "dest": str(dest)}


def unique_name(dest: Path, name: str, reserved: set[str]) -> str:
    stem, ext = Path(name).stem, Path(name).suffix.lower()
    for n in range(MAX_SUFFIX + 1):
        cand = f"{stem}{ext}" if n == 0 else f"{stem}_{n:03d}{ext}"
        key = cand.casefold()
        if key in reserved or (dest / cand).exists() or (dest / (cand + ".partial")).exists():
            continue
        reserved.add(key)
        return cand
    raise CopyError(f"같은 이름이 {MAX_SUFFIX}개를 넘습니다: {name}")


def copy_one(src: Path, dest: Path, expected_sha: str) -> None:
    """임시 파일로 복사 → 보관 기록(해시)과 같은지 + 복사본 해시 확인 → 수정일 보존 → 최종 이름."""
    partial = dest.with_name(dest.name + ".partial")
    try:
        sha = copy_with_hash(src, partial)
        if sha != expected_sha:
            raise CopyError("보관 파일 내용이 기록과 다릅니다 (보관 상태 점검이 필요합니다)")
        if sha256_file(partial) != sha:
            raise CopyError("복사본 확인 실패 (받는 폴더의 디스크를 확인하세요)")
        mtime = src.stat().st_mtime
        os.utime(partial, (mtime, mtime))
        os.rename(partial, dest)  # Windows: 같은 이름이 생겼으면 실패 → 덮어쓰기 없음
    finally:
        partial.unlink(missing_ok=True)  # 이 프로그램이 방금 만든 임시 파일만


def run(items: list[ExportItem], dest: Path, progress=None, should_stop=None) -> dict:
    total_bytes = sum(it.size for it in items)
    reserved: set[str] = set()
    copied, copied_bytes, errors, done = 0, 0, [], 0
    stopped = False
    for i, it in enumerate(items):
        if should_stop and should_stop():
            stopped = True
            break
        try:
            if not it.src.is_file():
                raise CopyError("보관 드라이브에서 파일을 찾을 수 없습니다 (점검이 필요합니다)")
            if shutil.disk_usage(dest).free < it.size + SPACE_MARGIN:
                errors.append({"name": it.name, "why": "받는 폴더의 디스크 공간이 모자라 멈췄습니다"})
                stopped = True
                break
            copy_one(it.src, dest / unique_name(dest, it.name, reserved), it.sha)
            copied += 1
            copied_bytes += it.size
        except (CopyError, OSError) as e:
            errors.append({"name": it.name, "why": str(e)})
        done = i + 1
        if progress:
            progress("copy", i + 1, len(items), it.name, it.size, total_bytes)
    return {"copied": copied, "bytes": copied_bytes, "errors": errors, "stopped": stopped,
            "remaining": len(items) - done, "dest": str(dest)}
