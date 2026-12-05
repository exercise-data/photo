"""가져오기: 미리보기(dry-run) → 복사 → SHA-256 검증 → 이름 확정 → DB 기록, 이어하기 (PRD F4).

안전 원칙 (CLAUDE.md 3절):
- 원본은 읽기만 한다.
- 복사는 *.partial 임시 파일로 쓰고, 검증을 통과해야 최종 이름으로 바꾼다. 이미 있는 이름이면 바꾸지 않는다(덮어쓰기 없음).
- 검증 실패한 복사본은 .photoarchive/quarantine/ 으로 격리한다.
- 등록된 '현재 사용 중' 보관 드라이브에만 쓴다. 미리보기는 드라이브에 아무것도 쓰지 않는다.

명령줄:
    python -m app.importer --src <원본 폴더> [--src …] [--label 출처이름] --dry-run   미리보기
    python -m app.importer --src <원본 폴더> [--label 출처이름]                       가져오기
    python -m app.importer --resume [--job 번호]                                       이어하기

진행 알림 progress(단계, 처리한 수, 전체 수, 파일 이름, 크기, 전체 크기):
    단계: analyze(파일 정보 읽기) / check(미리보기 중복 확인) / recheck(이어하기 전 직전 복사본 확인) / copy(복사)
    copy 단계는 시작할 때 한 번 progress("copy", 0, 전체 수, total_bytes=전체 크기)를 보낸다.

드라이브 연결이 끊길 때 (외장하드·USB 허브는 갑자기 빠질 수 있다):
- 파일 하나만 읽지 못하면 그 파일만 '오류'로 기록하고 계속한다.
- 원본이나 보관 드라이브 자체가 사라졌으면 그 자리에서 멈추고(source_missing / storage_missing)
  남은 파일은 '대기'로 둬서 다시 연결한 뒤 이어하기로 가져온다. 남은 파일을 '오류'로 바꾸지 않는다.
- 이어하기를 시작할 때 직전에 복사한 파일 몇 개를 다시 읽어 확인한다 (끊기는 순간 잃은 내용이 있으면 원본에서 다시 복사).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from app.catalog import Session, connect
from app.config import (
    APP_DIR_NAME,
    DEFAULT_TIMEZONE,
    SPACE_MARGIN_BYTES,
    UNKNOWN_DATE_DIR,
    app_data_dir,
)
from app.db import (
    add_file,
    create_job,
    file_by_sha,
    get_job,
    job_items,
    library_revision,
    now_iso,
    open_jobs,
    open_library,
    pending_items,
    set_job_status,
    unfinished_jobs,
    update_item,
)
from app.drives import free_space, get_filesystem, paths_overlap
from app.scanner import analyze_folder
from app.settings import load as load_settings

CHUNK = 1024 * 1024  # 1MB씩 읽기 (CLAUDE.md 8절)
FAT32_MAX_FILE = 4 * 1024**3 - 1
MAX_SUFFIX = 999


class ImportAbort(Exception):
    """가져오기를 시작할 수 없는 상황 (보관 드라이브 미연결, 원본·보관 위치 겹침 등)."""


class CopyError(Exception):
    pass


def drive_alive(path: Path | str | None) -> bool:
    """폴더(드라이브)가 아직 보이는지. 연결이 끊긴 드라이브는 is_dir()가 False이거나 OSError를 낸다."""
    if path is None:
        return False
    try:
        return Path(path).is_dir()
    except OSError:
        return False


@dataclass
class ImportReport:
    dry_run: bool
    status: str  # preview / done / interrupted / stopped_no_space / source_missing / storage_missing
    storage_label: str | None
    storage_root: Path | None = None
    job_id: int | None = None
    total: int = 0
    new: int = 0
    new_bytes: int = 0
    duplicates: Counter = field(default_factory=Counter)  # 어디에 이미 있는지 → 개수
    unknown_date: int = 0
    remaining: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)
    orphan_sidecars: list[str] = field(default_factory=list)
    samples: list[tuple[str, str]] = field(default_factory=list)  # (원본, 보관 위치)
    warnings: list[str] = field(default_factory=list)
    log_path: Path | None = None

    @property
    def duplicate_total(self) -> int:
        return sum(self.duplicates.values())


# ── 해시·복사 ────────────────────────────────────────────


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def copy_with_hash(src: Path, dest: Path) -> str:
    """src를 dest(새 파일)로 복사하면서 원본의 SHA-256을 계산한다. dest가 이미 있으면 실패(덮어쓰기 없음)."""
    h = hashlib.sha256()
    with open(src, "rb") as fi, open(dest, "xb") as fo:
        while chunk := fi.read(CHUNK):
            h.update(chunk)
            fo.write(chunk)
        fo.flush()
        os.fsync(fo.fileno())
    return h.hexdigest()


def _quarantine(root: Path, partial: Path) -> Path:
    qdir = root / APP_DIR_NAME / "quarantine"
    qdir.mkdir(parents=True, exist_ok=True)
    stamp, name = f"{datetime.now():%Y%m%d_%H%M%S}", partial.name.removesuffix(".partial")
    target = qdir / f"{stamp}_{name}"
    n = 1
    while target.exists():  # 격리 폴더 안에서도 덮어쓰지 않음
        target = qdir / f"{stamp}_{n:03d}_{name}"
        n += 1
    os.rename(partial, target)
    return target


def copy_verified(src: Path, dest: Path, root: Path, mtime: float, expected_sha: str | None = None) -> str:
    """임시 파일로 복사 → 복사본 해시 검증 → 수정일 보존 → 최종 이름으로 변경. 원본 해시를 돌려준다."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".partial")
    partial.unlink(missing_ok=True)  # 지난번에 끊긴 이 프로그램의 임시 파일
    try:
        sha = copy_with_hash(src, partial)
        if expected_sha and sha != expected_sha:
            raise CopyError("복사하는 동안 원본 내용이 달라졌습니다")
        if sha256_file(partial) != sha:
            moved = _quarantine(root, partial)
            raise CopyError(f"복사본 검증 실패 → 격리: {moved.name}")
        os.utime(partial, (mtime, mtime))
        os.rename(partial, dest)  # Windows: dest가 있으면 실패 → 덮어쓰기 불가
        return sha
    finally:
        partial.unlink(missing_ok=True)


def replace_damaged(src: Path, target: Path, root: Path, sha: str, mtime: float) -> Path | None:
    """정상본 src를 target 옆에 복사·검증한 뒤, 손상된 target은 지우지 않고 격리하고 제자리에 둔다.

    정상본 복사가 실패하면 target은 그대로 둔다 (CopyError/OSError). 격리한 위치를 돌려준다 (target이 없었으면 None).
    """
    staging = target.with_name(target.name + ".restoring")
    staging.unlink(missing_ok=True)  # 지난번에 끊긴 이 프로그램의 임시 파일
    try:
        copy_verified(src, staging, root, mtime, expected_sha=sha)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise
    moved = _quarantine(root, target) if target.exists() else None
    os.rename(staging, target)
    return moved


# ── 이름 정하기 ──────────────────────────────────────────


def target_parts(plan: dict) -> tuple[str, str]:
    """(폴더, 기본 이름) — 2025/2025-05, 2025-05-05_102030  또는  _미확인날짜, 원본 이름."""
    if plan.get("taken_at"):
        t = datetime.strptime(plan["taken_at"], "%Y-%m-%d %H:%M:%S")
        return f"{t:%Y}/{t:%Y-%m}", f"{t:%Y-%m-%d_%H%M%S}"
    return UNKNOWN_DATE_DIR, Path(plan["name"]).stem


def choose_name(
    root: Path | None, folder: str, base: str, ext: str, sidecar_exts: list[str], reserved: set[str]
) -> tuple[str, dict[str, str]]:
    """겹치지 않는 이름을 고른다: base, base_001, base_002 … (본 파일·사이드카·임시 파일 모두 비어 있어야 함)."""
    for n in range(MAX_SUFFIX + 1):
        stem = base if n == 0 else f"{base}_{n:03d}"
        main = f"{folder}/{stem}{ext}"
        sidecars = {sx: f"{folder}/{stem}{sx}" for sx in sidecar_exts}
        names = [main, *sidecars.values()]
        if any(x.casefold() in reserved for x in names):
            continue
        if root is not None and any((root / x).exists() or (root / (x + ".partial")).exists() for x in names):
            continue
        reserved.update(x.casefold() for x in names)
        return main, sidecars
    raise CopyError(f"같은 이름이 {MAX_SUFFIX}개를 넘습니다: {folder}/{base}{ext}")


def _sort_key(item: dict) -> tuple:
    plan = item["plan"]
    sub = plan.get("subsec")
    frac = float(f"0.{sub}") if sub and str(sub).isdigit() else 0.0
    return (plan.get("taken_at") or "~", frac, plan["name"].lower(), str(item["source_path"]).lower())


def _sidecar_plan(plan: dict) -> tuple[list[str], list[str]]:
    """(복사할 사이드카 경로들, 그 확장자들). 같은 확장자가 둘이면 첫 번째만."""
    paths, exts = [], []
    for p in plan.get("sidecars", []):
        ext = Path(p).suffix.lower()
        if ext not in exts:
            paths.append(p)
            exts.append(ext)
    return paths, exts


# ── 계획 세우기 (탐색 + 촬영일시) ─────────────────────────


def shift_text(minutes: int) -> str:
    sign = "+" if minutes > 0 else "-"
    h, m = divmod(abs(minutes), 60)
    return f"{sign}{h}시간" + (f" {m}분" if m else "")


def plan_sources(sources: list[Path], tz_name: str, progress=None, shift_minutes: int = 0) -> tuple[list[dict], dict]:
    """원본 폴더들을 탐색·분석해 파일별 계획을 만든다.

    shift_minutes: 카메라 시계가 틀렸을 때 이 원본들의 촬영일시를 그만큼 보정 (PRD F3.4). 날짜 미확인은 그대로.
    """
    items: list[dict] = []
    notes = {"errors": [], "orphan_sidecars": []}
    shift = timedelta(minutes=shift_minutes)
    for src in sources:
        step = (lambda done, total, _src=src: progress("analyze", done, total, _src.name)) if progress else None
        scan, analyzed = analyze_folder(src, tz_name, progress=step)
        if not drive_alive(src):
            raise ImportAbort(f"파일 정보를 읽는 동안 원본({src}) 연결이 끊겼습니다. 다시 연결한 뒤 처음부터 다시 하세요")
        notes["errors"] += [[str(p), why] for p, why in scan.errors]
        notes["orphan_sidecars"] += [str(p) for p in scan.orphan_sidecars]
        for a in analyzed:
            d, info, m = a.date, a.info, a.media
            if shift and d.taken_at is not None:
                d.taken_at += shift
                d.taken_at_utc = d.taken_at_utc + shift if d.taken_at_utc else None
                d.notes.append(f"시간 보정 {shift_text(shift_minutes)} 적용 (카메라 시계 오차)")
            items.append({
                "source_root": src, "source_path": m.path, "size": m.size, "mtime": m.mtime,
                "plan": {
                    "rel": m.rel_path, "name": m.path.name, "media_type": m.media_type,
                    "taken_at": f"{d.taken_at:%Y-%m-%d %H:%M:%S}" if d.taken_at else None,
                    "taken_at_utc": d.taken_at_utc.isoformat() if d.taken_at_utc else None,
                    "subsec": d.subsec, "date_source": d.source, "notes": d.notes,
                    "make": info.make, "model": info.model, "width": info.width, "height": info.height,
                    "duration": info.duration_sec, "orientation": info.orientation,
                    "sidecars": [str(p) for p in m.sidecars],
                },
            })
    items.sort(key=_sort_key)
    return items, notes


def _size_or_zero(path: str | Path) -> int:
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def _check_sources(session: Session, sources: list[Path]) -> None:
    for src in sources:
        if not src.is_dir():
            raise ImportAbort(f"원본 폴더가 없습니다: {src}")
        for d in session.drives:
            if paths_overlap(src, d.root):
                raise ImportAbort(f"원본 폴더와 {d.label}({d.root})가 겹칩니다. 서로 다른 위치여야 합니다")


def _no_storage_message(session: Session) -> str:
    label = session.active_label()
    if label:
        return f"현재 사용 중인 보관 드라이브 '{label}'이(가) 연결되어 있지 않습니다. 연결한 뒤 다시 시도하세요"
    return "등록된 보관 드라이브가 없습니다. 먼저 '드라이브' 화면에서 보관 드라이브를 등록하세요"


# ── 미리보기 ────────────────────────────────────────────


def _preview(session: Session, items: list[dict], notes: dict, progress=None) -> ImportReport:
    storage = session.active_storage()
    root = storage.root if storage else None
    report = ImportReport(True, "preview", session.active_label(), root, total=len(items))
    if storage is None:
        report.warnings.append(_no_storage_message(session) + " (미리보기는 계속합니다)")
    fs = get_filesystem(root) if root else None
    reserved: set[str] = set()
    # 이번 가져오기 안의 같은 크기 파일들: {path, root, rel, sha(아직 안 읽었으면 None), counted(신규로 센 크기), unknown}
    by_size: dict[int, list[dict]] = {}
    unreadable: set[str] = set()

    def hash_or_none(path: Path, source_root, rel: str) -> str | None:
        """읽지 못하면 오류로 적고 None. 원본 드라이브 자체가 사라졌으면 미리보기를 멈춘다."""
        try:
            return sha256_file(path)
        except OSError as e:
            if not drive_alive(source_root):
                raise ImportAbort(f"미리보기 중 원본({source_root}) 연결이 끊겼습니다. 다시 연결한 뒤 미리보기를 다시 하세요") from e
            if str(path) not in unreadable:
                unreadable.add(str(path))
                report.errors.append((rel, f"읽을 수 없음: {e}"))
            return None

    for n, it in enumerate(items, 1):
        src, size, plan = Path(it["source_path"]), it["size"], it["plan"]
        if progress:
            progress("check", n, len(items), src.name, size)
        sha = None
        if session.catalog.has_size(size) or size in by_size:
            sha = hash_or_none(src, it["source_root"], plan["rel"])
            if sha is None:
                continue
            dups = session.catalog.find_by_sha(sha)
            if dups:
                report.duplicates[dups[0]["label"]] += 1
                continue
            same = by_size.get(size, [])
            for e in same:
                if e["sha"] is None:
                    e["sha"] = hash_or_none(Path(e["path"]), e["root"], e["rel"]) or "읽을 수 없음"
                    if e["sha"] == "읽을 수 없음" and e["counted"]:  # 앞에서 신규로 셌던 파일 → 신규에서 뺀다
                        report.new -= 1
                        report.new_bytes -= e["counted"]
                        report.unknown_date -= e["unknown"]
                        e["counted"] = 0
            if any(e["sha"] == sha for e in same):
                report.duplicates["이번 가져오기 안"] += 1
                continue
        entry = {"path": str(src), "root": it["source_root"], "rel": plan["rel"], "sha": sha, "counted": 0, "unknown": 0}
        by_size.setdefault(size, []).append(entry)

        if fs and fs.upper() in ("FAT32", "FAT") and size > FAT32_MAX_FILE:
            report.errors.append((plan["rel"], "FAT32 보관 드라이브에는 4GB 넘는 파일을 저장할 수 없음"))
            continue
        folder, base = target_parts(plan)
        sidecar_paths, sidecar_exts = _sidecar_plan(plan)
        main_rel, _ = choose_name(root, folder, base, Path(plan["name"]).suffix.lower(), sidecar_exts, reserved)
        entry["counted"] = size + sum(_size_or_zero(p) for p in sidecar_paths)
        entry["unknown"] = int(plan.get("taken_at") is None)
        report.new += 1
        report.new_bytes += entry["counted"]
        report.unknown_date += entry["unknown"]
        if len(report.samples) < 10:
            report.samples.append((plan["rel"], main_rel))

    report.errors += [(p, why) for p, why in notes["errors"]]
    report.orphan_sidecars = list(notes["orphan_sidecars"])
    if root:
        free = free_space(root)
        if report.new_bytes + SPACE_MARGIN_BYTES > free:
            report.warnings.append(f"공간 부족: 필요 {_gb(report.new_bytes)}, 남은 공간 {_gb(free)}")
        elif free - report.new_bytes < load_settings().low_space_bytes:
            report.warnings.append(f"가져온 뒤 남은 공간이 {_gb(free - report.new_bytes)}로 적습니다. 새 보관 드라이브를 준비하세요")
    return report


# ── 실제 가져오기 ────────────────────────────────────────


def start_import(
    sources: list[Path],
    source_label: str | None = None,
    dry_run: bool = False,
    extra_paths: list[Path] | tuple = (),
    tz_name: str = DEFAULT_TIMEZONE,
    progress=None,
    should_stop=None,
    time_shift_minutes: int = 0,
    planned: tuple[list[dict], dict] | None = None,
) -> ImportReport:
    """planned: 바로 앞 미리보기에서 만든 계획(파일 정보를 다시 읽지 않으려고). 없으면 새로 분석한다."""
    sources = [Path(s) for s in sources]
    session = connect(extra_paths, write=not dry_run)
    try:
        if not dry_run and session.active_storage() is None:
            raise ImportAbort(_no_storage_message(session))
        _check_sources(session, sources)
        items, notes = planned or plan_sources(sources, tz_name, progress, time_shift_minutes)
        if dry_run:
            return _preview(session, items, notes, progress)
        label = source_label or ", ".join(s.name or str(s) for s in sources)
        jobs = open_jobs(app_data_dir())
        try:
            job_id = create_job(jobs, sources, label, items, notes)
            return _execute(session, jobs, job_id, progress, should_stop)
        finally:
            jobs.close()
    finally:
        session.catalog.close()


def resume_import(
    job_id: int | None = None, extra_paths: list[Path] | tuple = (), progress=None, should_stop=None
) -> ImportReport:
    jobs = open_jobs(app_data_dir())
    session = connect(extra_paths, write=True)
    try:
        if job_id is None:
            unfinished = unfinished_jobs(jobs)
            if not unfinished:
                raise ImportAbort("이어 할 가져오기 작업이 없습니다")
            job_id = unfinished[0]["id"]
        elif get_job(jobs, job_id) is None:
            raise ImportAbort(f"작업 번호 {job_id}이(가) 없습니다")
        if session.active_storage() is None:
            raise ImportAbort(_no_storage_message(session))
        return _execute(session, jobs, job_id, progress, should_stop)
    finally:
        jobs.close()
        session.catalog.close()


def _execute(session: Session, jobs, job_id: int, progress, should_stop) -> ImportReport:
    storage = session.active_storage()
    root = storage.root
    lib = open_library(root, storage.drive_id)
    fs = (get_filesystem(root) or "").upper()
    reserved: set[str] = set()
    status = "done"
    set_job_status(jobs, job_id, "running")
    items = pending_items(jobs, job_id)
    notes: list[str] = []
    try:
        notes = recheck_recent(session, jobs, job_id, lib, progress)
        if progress:
            progress("copy", 0, len(items), total_bytes=sum(it["size"] for it in items))
        for n, it in enumerate(items, 1):
            if should_stop and should_stop():
                status = "interrupted"
                break
            src = Path(it["source_path"])
            try:
                src_ok = src.is_file()
            except OSError:
                src_ok = False
            if not src_ok:
                missing = _missing_drive(root, it["source_root"])
                if missing:
                    status = missing  # 드라이브가 빠진 듯 → 멈추고 나중에 이어하기
                    break
                update_item(jobs, it["id"], status="error", message="원본 파일을 찾을 수 없음")
                continue
            try:
                result = _import_one(session, storage, lib, jobs, it, fs, reserved)
            except (OSError, sqlite3.Error) as e:
                missing = _missing_drive(root, it["source_root"])
                if missing:
                    status = missing  # 이 파일은 '대기'/'복사 중'으로 남아 이어하기 때 다시 확인한다
                    break
                update_item(jobs, it["id"], status="error", message=f"읽기·쓰기 오류: {e}")
                result = "error"
            if result == "no_space":
                status = "stopped_no_space"
                break
            if progress:
                progress("copy", n, len(items), src.name, it["size"])
    except KeyboardInterrupt:
        status = "interrupted"
    except BaseException:
        status = "interrupted"  # 예상 못 한 오류: '완료'로 적지 않아야 이어하기가 된다
        raise
    finally:
        try:
            lib.close()
        except sqlite3.Error:
            pass
        set_job_status(jobs, job_id, status)
        session.save_copies()
    report = _job_report(session, jobs, job_id, status)
    report.warnings = notes + report.warnings
    report.log_path = _write_log(root, report, jobs, job_id)
    set_job_status(jobs, job_id, status, log_path=str(report.log_path))
    return report


def _missing_drive(storage_root: Path, source_root) -> str | None:
    """보관 드라이브나 원본이 사라졌으면 그 상태 이름, 둘 다 보이면 None (파일 하나만의 문제)."""
    if not drive_alive(storage_root):
        return "storage_missing"
    if not drive_alive(source_root):
        return "source_missing"
    return None


RECHECK_FILES = 20  # 이어하기 전에 다시 확인할 직전 복사본 수
RECHECK_BYTES = 2 * 1024**3  # 동영상이 많으면 이만큼까지만 (적어도 1개는 확인)


def recheck_recent(session: Session, jobs, job_id: int, lib=None, progress=None) -> list[str]:
    """이어하기 전에 이 작업에서 마지막으로 복사한 파일 몇 개를 다시 읽어 기록과 같은지 확인한다.

    왜: 드라이브 연결이 끊기는 순간에는 Windows가 마지막 몇 초 동안 쓴 내용(이름 바꾸기·폴더 정보 등)을 잃을 수 있다.
    다르거나 없으면 원본에서 다시 복사해 제자리에 둔다 (손상본은 지우지 않고 격리). 원본이 없으면 알리기만 한다.
    lib: 현재 사용 중 보관 드라이브의 library.db (다시 복사한 파일의 썸네일 실패 표시를 지우려고).
    돌려주는 값: 화면·기록에 보여 줄 안내 문장들 (모두 정상이면 빈 목록).
    """
    rows = jobs.execute(
        "SELECT * FROM import_items WHERE job_id=? AND status='copied' AND dest_rel IS NOT NULL "
        "ORDER BY seq DESC LIMIT ?", (job_id, RECHECK_FILES)).fetchall()
    picked, total = [], 0
    for it in rows:
        if picked and total + it["size"] > RECHECK_BYTES:
            break
        picked.append(it)
        total += it["size"]
    if not picked:
        return []
    active = session.active_storage()
    notes: list[str] = []
    if progress:
        progress("recheck", 0, len(picked), total_bytes=total)
    for n, it in enumerate(picked, 1):
        drive = session.connected(it["drive_id"])
        if drive is None:
            continue  # 그 보관 드라이브가 연결되어 있지 않음 (공간 부족으로 다음 드라이브로 넘어간 작업 등)
        target, rel = drive.root / it["dest_rel"], it["dest_rel"]
        try:
            ok = target.is_file() and sha256_file(target) == it["sha256"]
        except OSError:
            ok = False
        if not ok:
            if not drive_alive(drive.root):
                notes.append(f"직전 복사본을 다시 확인하던 중 {drive.label} 연결이 끊겼습니다. 다시 연결한 뒤 이어하기를 다시 하세요")
                break
            try:
                moved = replace_damaged(Path(it["source_path"]), target, drive.root, it["sha256"], it["mtime"])
            except (CopyError, OSError) as e:
                notes.append(f"직전 복사본 {rel}이(가) 기록과 다릅니다. 원본을 연결하고 이어하기를 다시 하거나, "
                             f"백업이 있으면 점검·되살리기로 고치세요 ({e})")
            else:
                where = f" (손상본은 {moved.relative_to(drive.root).as_posix()}에 격리)" if moved else ""
                notes.append(f"직전 복사본 {rel}이(가) {'기록과 달라' if moved else '없어'} 원본에서 다시 복사했습니다{where}")
                if lib is not None and active is not None and drive.drive_id == active.drive_id:
                    with lib:  # 손상본으로 썸네일을 못 만들었으면 다시 만들게
                        lib.execute("UPDATE files SET thumb_status='pending', thumb_error=NULL "
                                    "WHERE rel_path=? AND thumb_status='failed'", (rel,))
        if progress:
            progress("recheck", n, len(picked), Path(rel).name, it["size"])
    return notes


def _unrecorded(lib, rel: str) -> bool:
    """그 상대경로를 드라이브 목록(사진·사이드카)이 모르는지."""
    return (lib.execute("SELECT 1 FROM files WHERE rel_path=?", (rel,)).fetchone() is None
            and lib.execute("SELECT 1 FROM sidecars WHERE rel_path=?", (rel,)).fetchone() is None)


def _import_one(session: Session, storage, lib, jobs, it, fs: str, reserved: set[str]) -> str:
    """원본 1개 처리. 돌려주는 값: copied / duplicate / error / no_space"""
    root, src, size = storage.root, Path(it["source_path"]), it["size"]
    plan = json.loads(it["plan"])
    sidecar_paths, sidecar_exts = _sidecar_plan(plan)
    sha = None

    # 1) 지난번에 '복사 중'으로 끝난 항목 정리 (전원 차단 등)
    if it["status"] == "copying" and it["dest_rel"] and it["drive_id"] == storage.drive_id:
        dest = root / it["dest_rel"]
        dest.with_name(dest.name + ".partial").unlink(missing_ok=True)
        if dest.is_file():
            sha = sha256_file(src)
            if sha256_file(dest) == sha:
                if file_by_sha(lib, sha) is None:  # 이름은 바뀌었는데 기록 전에 끊김 → 그대로 인정하고 기록
                    sc_rels = {sx: Path(it["dest_rel"]).with_suffix(sx).as_posix() for sx in sidecar_exts}
                    return _finish(session, storage, lib, jobs, it, plan, sha, it["dest_rel"], sidecar_paths, sc_rels)
                update_item(jobs, it["id"], status="copied", sha256=sha)
                return "copied"
            elif _unrecorded(lib, it["dest_rel"]):
                # 이 프로그램이 이름까지 바꿨는데 끊기면서 내용을 잃은 복사본 → 지우지 않고 격리, 아래에서 다시 복사
                _quarantine(root, dest)

    # 2) 용량 확인
    if fs in ("FAT32", "FAT") and size > FAT32_MAX_FILE:
        update_item(jobs, it["id"], status="error", message="FAT32 보관 드라이브에는 4GB 넘는 파일을 저장할 수 없음")
        return "error"
    need = size + sum(_size_or_zero(p) for p in sidecar_paths)
    if free_space(root) - need < SPACE_MARGIN_BYTES:
        return "no_space"

    # 3) 중복 확인 — 같은 크기의 파일이 목록에 있을 때만 해시를 먼저 계산 (없으면 복사하면서 계산)
    if sha is None and session.catalog.has_size(size):
        sha = sha256_file(src)
    if sha is not None:
        dups = session.catalog.find_by_sha(sha)
        if dups or file_by_sha(lib, sha) is not None:
            where = f"{dups[0]['label']}:{dups[0]['rel_path']}" if dups else f"{storage.label}"
            update_item(jobs, it["id"], status="duplicate", sha256=sha, dup_of=where)
            return "duplicate"

    # 4) 이름 정하고, 먼저 기록한 뒤 복사 (끊겨도 어디에 쓰던 중이었는지 알 수 있게)
    folder, base = target_parts(plan)
    try:
        main_rel, sc_rels = choose_name(root, folder, base, Path(plan["name"]).suffix.lower(), sidecar_exts, reserved)
    except CopyError as e:
        update_item(jobs, it["id"], status="error", message=str(e))
        return "error"
    update_item(jobs, it["id"], status="copying", drive_id=storage.drive_id, dest_rel=main_rel)
    try:
        sha = copy_verified(src, root / main_rel, root, it["mtime"], expected_sha=sha)
    except CopyError as e:
        update_item(jobs, it["id"], status="error", message=str(e))
        return "error"
    return _finish(session, storage, lib, jobs, it, plan, sha, main_rel, sidecar_paths, sc_rels)


def _finish(session, storage, lib, jobs, it, plan, sha, main_rel, sidecar_paths, sc_rels) -> str:
    """사이드카 복사 → 드라이브 DB 기록 → 통합 목록 기록 → 작업 상태 완료."""
    root = storage.root
    sidecar_records, problems = [], []
    for p in sidecar_paths:
        sp = Path(p)
        rel = sc_rels[sp.suffix.lower()]
        dest = root / rel
        try:
            if dest.is_file() and sha256_file(dest) == sha256_file(sp):
                sc_sha = sha256_file(dest)  # 지난번에 이미 복사됨
            else:
                sc_sha = copy_verified(sp, dest, root, sp.stat().st_mtime)
            sidecar_records.append({"rel_path": rel, "original_name": sp.name, "sha256": sc_sha, "file_size": sp.stat().st_size})
        except (CopyError, OSError) as e:
            problems.append(f"사이드카 {sp.name}: {e}")

    record = {
        "sha256": sha, "rel_path": main_rel, "original_name": plan["name"], "original_path": str(it["source_path"]),
        "source_label": _job_label(jobs, it["job_id"]), "media_type": plan["media_type"], "taken_at": plan["taken_at"],
        "taken_at_utc": plan["taken_at_utc"], "subsec": plan["subsec"], "date_source": plan["date_source"],
        "date_notes": " / ".join(plan["notes"]) or None, "width": plan["width"], "height": plan["height"],
        "duration_sec": plan["duration"], "orientation": plan["orientation"], "file_size": it["size"],
        "camera_make": plan["make"], "camera_model": plan["model"], "imported_at": now_iso(),
    }
    add_file(lib, record, sidecar_records)
    session.catalog.add_file(storage.drive_id, record, library_revision(lib))
    update_item(jobs, it["id"], status="copied", sha256=sha, dest_rel=main_rel, drive_id=storage.drive_id,
                message=" / ".join(problems) or None)
    return "copied"


def _job_label(jobs, job_id: int) -> str | None:
    row = get_job(jobs, job_id)
    return row["source_label"] if row else None


# ── 보고서·로그 ──────────────────────────────────────────


def list_unfinished() -> list[dict]:
    """끝나지 않은 가져오기 작업 (화면의 '이어하기' 안내용). 버린 작업은 빼고."""
    jobs = open_jobs(app_data_dir())
    try:
        out = []
        for job in unfinished_jobs(jobs):
            counts = dict(jobs.execute(
                "SELECT status, COUNT(*) FROM import_items WHERE job_id=? GROUP BY status", (job["id"],)
            ).fetchall())
            out.append({
                "id": job["id"], "created_at": job["created_at"], "status": job["status"],
                "source_label": job["source_label"], "source_roots": json.loads(job["source_roots"]),
                "remaining": counts.get("pending", 0) + counts.get("copying", 0),
                "copied": counts.get("copied", 0), "total": sum(counts.values()),
            })
        return out
    finally:
        jobs.close()


def discard_job(job_id: int) -> None:
    """이어 하지 않을 작업으로 표시 (이미 복사된 파일은 그대로 보관된다)."""
    jobs = open_jobs(app_data_dir())
    try:
        if get_job(jobs, job_id) is None:
            raise ImportAbort(f"작업 번호 {job_id}이(가) 없습니다")
        set_job_status(jobs, job_id, "discarded")
    finally:
        jobs.close()


def _gb(n: int) -> str:
    return f"{n / 1024**3:.2f}GB" if n >= 1024**3 else f"{n / 1024**2:.1f}MB"


def _job_report(session: Session, jobs, job_id: int, status: str) -> ImportReport:
    storage = session.active_storage()
    job = get_job(jobs, job_id)
    report = ImportReport(False, status, storage.label if storage else None, storage.root if storage else None, job_id)
    labels = {d["drive_id"]: d["label"] for d in session.catalog.list_drives()}
    for it in job_items(jobs, job_id):
        plan = json.loads(it["plan"])
        report.total += 1
        if it["status"] == "copied":
            report.new += 1
            report.new_bytes += it["size"]
            if plan.get("taken_at") is None:
                report.unknown_date += 1
            if len(report.samples) < 10:
                where = labels.get(it["drive_id"], "")
                report.samples.append((plan["rel"], f"{where}:{it['dest_rel']}" if where != report.storage_label else it["dest_rel"]))
            if it["message"]:
                report.errors.append((plan["rel"], it["message"]))
        elif it["status"] == "duplicate":
            report.duplicates[(it["dup_of"] or "?").split(":")[0]] += 1
        elif it["status"] == "error":
            report.errors.append((plan["rel"], it["message"] or "오류"))
        else:
            report.remaining += 1
    notes = json.loads(job["scan_notes"] or "{}")
    report.errors += [(p, why) for p, why in notes.get("errors", [])]
    report.orphan_sidecars = notes.get("orphan_sidecars", [])
    if storage:
        free = free_space(storage.root)
        if free < load_settings().low_space_bytes:
            report.warnings.append(f"'{storage.label}' 남은 공간이 {_gb(free)}입니다. 새 보관 드라이브를 준비하세요")
    return report


STATUS_KO = {
    "preview": "미리보기 (아무것도 복사하지 않음)",
    "done": "완료",
    "interrupted": "중단됨 → 이어하기 (명령줄: --resume)",
    "stopped_no_space": "공간 부족으로 멈춤 → 새 보관 드라이브 등록·지정 후 이어하기 (명령줄: --resume)",
    "source_missing": "원본을 찾을 수 없어 멈춤 → 원본을 다시 연결하고 이어하기 (명령줄: --resume)",
    "storage_missing": "보관 드라이브 연결이 끊겨 멈춤 → 다시 연결하고 이어하기 (명령줄: --resume)",
}


def format_report(r: ImportReport) -> str:
    lines = [
        f"[{STATUS_KO.get(r.status, r.status)}]" + (f"  작업 번호 {r.job_id}" if r.job_id else ""),
        f"보관 드라이브: {r.storage_label or '(없음)'}" + (f"  ({r.storage_root})" if r.storage_root else ""),
        f"전체 {r.total}개  →  신규 {r.new}개 ({_gb(r.new_bytes)})  |  중복 {r.duplicate_total}개  |  "
        f"오류 {len(r.errors)}개  |  날짜 미확인 {r.unknown_date}개" + (f"  |  남음 {r.remaining}개" if r.remaining else ""),
    ]
    if r.duplicates:
        lines.append("중복 위치: " + ", ".join(f"{k} {v}개" for k, v in r.duplicates.most_common()))
    if r.samples:
        lines.append("")
        lines.append("예시 (원본 → 보관 위치)")
        lines += [f"  {a}  →  {b}" for a, b in r.samples]
    if r.errors:
        lines.append("")
        lines.append("오류·건너뜀")
        lines += [f"  {p}: {why}" for p, why in r.errors[:30]]
    if r.orphan_sidecars:
        lines.append("")
        lines.append(f"짝 없는 사이드카 {len(r.orphan_sidecars)}개 (복사 안 함): " + ", ".join(Path(p).name for p in r.orphan_sidecars[:10]))
    for w in r.warnings:
        lines.append(f"[주의] {w}")
    if r.log_path:
        lines.append(f"로그: {r.log_path}")
    if not r.dry_run and r.new:
        lines.append("다음 단계: python -m app.thumbnails  (썸네일 만들기)")
    return "\n".join(lines)


def _write_log(root: Path, report: ImportReport, jobs, job_id: int) -> Path:
    logs = root / APP_DIR_NAME / "logs"
    if not drive_alive(root):
        logs = app_data_dir() / "logs"  # 보관 드라이브가 빠졌으면 PC 쪽에 남긴다
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / f"import_{datetime.now():%Y%m%d_%H%M%S}_job{job_id}.log"
    lines = [f"PhotoArchive 가져오기 로그  {now_iso()}", format_report(report), "", "파일별 결과"]
    for it in job_items(jobs, job_id):
        target = it["dest_rel"] if it["status"] == "copied" else (it["dup_of"] or it["message"] or "")
        lines.append(f"{it['status']:9}  {it['source_path']}  →  {target}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ── 명령줄 ───────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.importer", description="사진·동영상 가져오기")
    parser.add_argument("--src", type=Path, action="append", help="원본 폴더 (여러 번 지정 가능)")
    parser.add_argument("--label", help="출처 이름 (예: WX50 SD카드)")
    parser.add_argument("--dry-run", action="store_true", help="미리보기만 (아무것도 복사하지 않음)")
    parser.add_argument("--resume", action="store_true", help="중단된 작업 이어하기")
    parser.add_argument("--job", type=int, help="이어 할 작업 번호")
    parser.add_argument("--tz", default=DEFAULT_TIMEZONE)
    args = parser.parse_args(argv)

    phase_ko = {"analyze": "파일 정보 읽는 중", "check": "중복 확인 중", "recheck": "직전 복사본 다시 확인 중", "copy": "복사 중"}

    def progress(phase: str, done: int, total: int, name: str = "", size: int = 0, total_bytes: int = 0) -> None:
        print(f"\r{phase_ko[phase]}… {done}/{total}  {name[:40]:40}", end="", file=sys.stderr, flush=True)

    try:
        if args.resume:
            report = resume_import(args.job, progress=progress)
        elif args.src:
            report = start_import(args.src, args.label, args.dry_run, tz_name=args.tz, progress=progress)
        else:
            parser.print_help()
            return 2
    except ImportAbort as e:
        print(f"[시작할 수 없음] {e}", file=sys.stderr)
        return 1
    print(file=sys.stderr)
    print(format_report(report))
    return 0 if report.status in ("done", "preview") else 3


if __name__ == "__main__":
    from app.power import keep_awake

    with keep_awake():  # 몇 시간 걸리는 작업 중 PC가 절전 모드로 들어가지 않게
        code = main()
    sys.exit(code)
