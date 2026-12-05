"""보관 상태 점검과 되살리기 (PRD F10).

점검 (읽기 전용 — 사진 파일은 건드리지 않고, 점검 결과만 그 드라이브의 DB에 적는다):
  기록된 파일마다 SHA-256을 다시 계산해 기록과 대조한다.
  - 정상(ok)        : 해시가 같음
  - 손상(corrupt)   : 해시가 다름 (비트 부패 등)
  - 누락(missing)   : 기록은 있는데 파일이 없음
  - 미등록          : 파일은 있는데 기록이 없음 (보고만)
  중간에 멈춰도 다시 실행하면 이어서 한다(이번 점검에서 이미 본 파일은 건너뜀).

되살리기 (박사님 확인 후에만):
  손상·누락 파일을 다른 드라이브의 정상본(같은 해시)으로 복원한다.
  정상본을 먼저 옆에 복사·검증해 둔 다음, 손상본을 .photoarchive/quarantine/ 으로 옮기고(지우지 않음),
  정상본을 제자리 이름으로 바꾼다. 어느 단계에서 끊겨도 사진이 사라지지 않는다.

명령줄:
    python -m app.verify --drive 보관1              점검 (이어하기 자동)
    python -m app.verify --drive 보관1 --restart    처음부터 다시 점검
    python -m app.verify --drive 보관1 --restore    되살릴 수 있는 것 목록만 보기
    python -m app.verify --drive 보관1 --restore --yes   실제로 되살리기
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from app.backup import backup_db_path, open_backup_db
from app.catalog import Session, connect
from app.config import APP_DIR_NAME, app_data_dir
from app.db import ensure_columns, now_iso, open_library
from app.drives import DriveInfo
from app.importer import CopyError, copy_verified, drive_alive, sha256_file

STATUS_KO = {"ok": "정상", "corrupt": "손상", "missing": "누락", "restored": "되살림"}
_SKIP_DIRS = {APP_DIR_NAME, "$recycle.bin", "system volume information"}
VERIFY_COLUMNS = [("last_verified_at", "TEXT"), ("verify_status", "TEXT")]


class VerifyAbort(Exception):
    pass


def _stamp() -> str:
    """점검 시각. 마이크로초까지 적어 '이번 점검에서 본 파일'을 같은 초 안에서도 정확히 가린다."""
    return datetime.now().isoformat(timespec="microseconds")


# ── 드라이브별 기록 읽기·쓰기 ─────────────────────────────


@dataclass
class Record:
    path: str  # 이 드라이브 기준 상대경로
    sha256: str
    size: int
    kind: str  # main / sidecar
    table: str  # files / sidecars / copies
    key: str  # 갱신할 때 찾는 열 값 (rel_path 또는 backup_rel)
    last_verified_at: str | None = None
    verify_status: str | None = None


class DriveRecords:
    """보관 드라이브(library.db) 또는 백업 드라이브(backup.db)의 파일 기록을 같은 모양으로 다룬다."""

    def __init__(self, drive: DriveInfo):
        self.drive = drive
        if drive.role == "storage":
            self.conn = open_library(drive.root, drive.drive_id)
            ensure_columns(self.conn, {"sidecars": VERIFY_COLUMNS})
            self.key_col = {"files": "rel_path", "sidecars": "rel_path"}
        else:
            if not backup_db_path(drive.root).is_file():
                raise VerifyAbort(f"{drive.label}에는 아직 백업한 파일이 없습니다")
            self.conn = open_backup_db(drive.root, drive.drive_id)
            ensure_columns(self.conn, {"copies": VERIFY_COLUMNS})
            self.key_col = {"copies": "backup_rel"}
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def records(self) -> list[Record]:
        c = self.conn
        if self.drive.role == "storage":
            rows = [Record(r[0], r[1], r[2], "main", "files", r[0], r[3], r[4]) for r in c.execute(
                "SELECT rel_path, sha256, file_size, last_verified_at, verify_status FROM files ORDER BY rel_path")]
            rows += [Record(r[0], r[1], r[2], "sidecar", "sidecars", r[0], r[3], r[4]) for r in c.execute(
                "SELECT rel_path, sha256, file_size, last_verified_at, verify_status FROM sidecars ORDER BY rel_path")]
            return rows
        return [Record(r[0], r[1], r[2], r[3], "copies", r[0], r[4], r[5]) for r in c.execute(
            "SELECT backup_rel, sha256, file_size, kind, last_verified_at, verify_status FROM copies ORDER BY backup_rel")]

    def mark(self, rec: Record, status: str, when: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                f"UPDATE {rec.table} SET verify_status=?, last_verified_at=? WHERE {self.key_col[rec.table]}=?",
                (status, when or _stamp(), rec.key),
            )

    def meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str | None) -> None:
        with self.conn:
            if value is None:
                self.conn.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


# ── 점검 ────────────────────────────────────────────────


@dataclass
class Problem:
    path: str
    status: str  # corrupt / missing
    kind: str
    sha256: str
    sources: list[str] = field(default_factory=list)  # 정상본이 있는 드라이브 이름들


@dataclass
class VerifyReport:
    drive_label: str
    drive_root: Path
    role: str
    status: str  # done / interrupted / drive_missing
    total: int = 0
    ok: int = 0
    restored: int = 0
    problems: list[Problem] = field(default_factory=list)
    unregistered: list[str] = field(default_factory=list)
    started_at: str = ""
    log_path: Path | None = None

    def count(self, status: str) -> int:
        return sum(1 for p in self.problems if p.status == status)


def _choose_drive(session: Session, name: str | None) -> DriveInfo:
    drives = session.drives
    if name:
        drives = [d for d in drives if d.label == name or d.drive_id.startswith(name)]
    if not drives:
        raise VerifyAbort(f"연결된 '{name}' 드라이브가 없습니다" if name else "연결된 보관·백업 드라이브가 없습니다")
    if len(drives) > 1:
        raise VerifyAbort("드라이브가 여러 개 연결되어 있습니다. 점검할 드라이브를 이름으로 고르세요")
    return drives[0]


def _walk_files(root: Path) -> list[str]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        if Path(dirpath) == root:
            dirnames[:] = [d for d in dirnames if d.lower() not in _SKIP_DIRS]
        rel_dir = Path(dirpath).relative_to(root)
        out += [(rel_dir / f).as_posix() for f in filenames]
    return out


def _sources(session: Session, drive: DriveInfo, sha: str) -> list[str]:
    """이 드라이브 말고 같은 해시의 정상본이 있다고 기록된 드라이브 이름들 (보관·백업)."""
    c = session.catalog.conn
    rows = c.execute(
        "SELECT DISTINCT COALESCE(d.label, f.drive_id) FROM files f LEFT JOIN drives d ON d.drive_id=f.drive_id "
        "WHERE f.sha256=? AND f.drive_id<>?", (sha, drive.drive_id)).fetchall()
    rows += c.execute(
        "SELECT DISTINCT COALESCE(d.label, b.backup_id) FROM backups b LEFT JOIN drives d ON d.drive_id=b.backup_id "
        "WHERE b.sha256=? AND b.backup_id<>?", (sha, drive.drive_id)).fetchall()
    return sorted({r[0] for r in rows})


def run_verify(drive_name: str | None = None, restart: bool = False, progress=None, should_stop=None,
               extra_paths: list[Path] | tuple = ()) -> VerifyReport:
    """점검. progress(처리한 수, 전체 수, 파일 이름, 크기, 전체 크기)"""
    session = connect(extra_paths)
    try:
        drive = _choose_drive(session, drive_name)
        recs = DriveRecords(drive)
        try:
            started = None if restart else recs.meta("verify_started_at")
            if started is None:
                started = _stamp()
                recs.set_meta("verify_started_at", started)
            records = recs.records()
            todo = [r for r in records if not (r.last_verified_at and r.last_verified_at >= started)]
            total_bytes = sum(r.size or 0 for r in todo)
            if progress:
                progress(0, len(todo), "", 0, total_bytes)
            status = "done"
            try:
                for n, rec in enumerate(todo, 1):
                    if should_stop and should_stop():
                        status = "interrupted"
                        break
                    path = drive.root / rec.path
                    try:
                        if not path.is_file():
                            result = "missing"
                        else:
                            result = "ok" if sha256_file(path) == rec.sha256 else "corrupt"
                    except OSError:
                        result = "corrupt"  # 드라이브는 보이는데 이 파일만 읽을 수 없음 = 손상
                    if not drive_alive(drive.root):
                        status = "drive_missing"  # 드라이브가 빠졌으면 '누락'·'손상'으로 잘못 적지 않고 멈춤
                        break
                    recs.mark(rec, result)
                    if progress:
                        progress(n, len(todo), Path(rec.path).name, rec.size or 0, total_bytes)
            except KeyboardInterrupt:
                status = "interrupted"
            except (OSError, sqlite3.Error):
                if drive_alive(drive.root):
                    raise
                status = "drive_missing"
            if status == "drive_missing":  # 드라이브의 기록을 더 읽을 수 없다. 다시 연결하면 이어서 점검
                report = VerifyReport(drive.label, drive.root, drive.role, status, started_at=started)
                report.log_path = _write_log(drive.root, "verify", format_report(report))
                return report
            report = _build_report(session, drive, recs, started, status)
            if status == "done":
                recs.set_meta("verify_started_at", None)
                recs.set_meta("last_verified_at", now_iso())
                session.catalog.set_last_verified(drive.drive_id, now_iso(), _summary(report))
                session.save_copies()
        finally:
            try:
                recs.close()
            except sqlite3.Error:
                pass
        report.log_path = _write_log(drive.root, "verify", format_report(report))
        return report
    finally:
        session.catalog.close()


def _build_report(session: Session, drive: DriveInfo, recs: DriveRecords, started: str, status: str) -> VerifyReport:
    report = VerifyReport(drive.label, drive.root, drive.role, status, started_at=started)
    known = set()
    for rec in recs.records():
        known.add(rec.path.casefold())
        if not (rec.last_verified_at and rec.last_verified_at >= started):
            continue
        report.total += 1
        if rec.verify_status == "ok":
            report.ok += 1
        elif rec.verify_status == "restored":
            report.restored += 1
        elif rec.verify_status in ("corrupt", "missing"):
            report.problems.append(Problem(rec.path, rec.verify_status, rec.kind, rec.sha256,
                                           _sources(session, drive, rec.sha256)))
    if status == "done":
        report.unregistered = sorted(p for p in _walk_files(drive.root) if p.casefold() not in known)
    return report


def _summary(r: VerifyReport) -> str:
    return f"정상 {r.ok} · 손상 {r.count('corrupt')} · 누락 {r.count('missing')} · 미등록 {len(r.unregistered)}"


# ── 되살리기 ─────────────────────────────────────────────


@dataclass
class RestoreResult:
    restored: list[str] = field(default_factory=list)
    quarantined: list[str] = field(default_factory=list)  # 격리한 손상본 위치
    failed: list[tuple[str, str]] = field(default_factory=list)


def _candidate_files(session: Session, drive: DriveInfo, sha: str) -> list[Path]:
    """연결된 다른 드라이브에서 같은 해시가 기록된 파일 위치들."""
    out = []
    c = session.catalog.conn
    for d in session.drives:
        if d.drive_id == drive.drive_id:
            continue
        if d.role == "storage":
            rows = c.execute("SELECT rel_path FROM files WHERE drive_id=? AND sha256=?", (d.drive_id, sha)).fetchall()
            sc = sqlite3.connect(f"{(d.root / APP_DIR_NAME / 'library.db').resolve().as_uri()}?mode=ro", uri=True)
            try:  # 사이드카는 통합 목록에 없으므로 드라이브의 기록에서
                rows += sc.execute("SELECT rel_path FROM sidecars WHERE sha256=?", (sha,)).fetchall()
            except sqlite3.Error:
                pass
            finally:
                sc.close()
        else:
            rows = c.execute("SELECT backup_rel FROM backups WHERE backup_id=? AND sha256=?", (d.drive_id, sha)).fetchall()
        out += [d.root / r[0] for r in rows]
    return out


def _quarantine(root: Path, path: Path) -> Path:
    qdir = root / APP_DIR_NAME / "quarantine"
    qdir.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    target = qdir / f"{stamp}_{path.name}"
    n = 1
    while target.exists():  # 격리 폴더 안에서도 덮어쓰지 않음
        target = qdir / f"{stamp}_{n:03d}_{path.name}"
        n += 1
    os.rename(path, target)
    return target


def restorable(report: VerifyReport) -> list[Problem]:
    return [p for p in report.problems if p.sources]


def run_restore(drive_name: str | None = None, paths: list[str] | None = None,
                extra_paths: list[Path] | tuple = (), should_stop=None, progress=None) -> RestoreResult:
    """마지막 점검에서 손상·누락으로 나온 파일을 연결된 다른 드라이브의 정상본으로 되살린다.

    paths를 주면 그 파일들만. 화면·명령줄에서 박사님이 확인한 뒤에만 부른다.
    """
    session = connect(extra_paths)
    result = RestoreResult()
    try:
        drive = _choose_drive(session, drive_name)
        recs = DriveRecords(drive)
        try:
            wanted = set(paths) if paths is not None else None
            todo = [r for r in recs.records() if r.verify_status in ("corrupt", "missing")
                    and (wanted is None or r.path in wanted)]
            if progress:
                progress(0, len(todo), "", 0, sum(r.size or 0 for r in todo))
            for n, rec in enumerate(todo, 1):
                if should_stop and should_stop():
                    break
                if not drive_alive(drive.root):
                    result.failed.append(("(나머지)", f"{drive.label} 연결이 끊겨 멈췄습니다. 다시 연결한 뒤 점검부터 다시 하세요"))
                    break
                try:
                    why = _restore_one(session, drive, recs, rec, result)
                except (OSError, sqlite3.Error) as e:
                    why = f"되살리기 실패: {e}"
                if why:
                    result.failed.append((rec.path, why))
                if progress:
                    progress(n, len(todo), Path(rec.path).name, rec.size or 0, 0)
        finally:
            recs.close()
        if result.restored:
            _write_log(drive.root, "restore", "\n".join(
                ["되살림:"] + [f"  {p}" for p in result.restored] + ["격리한 손상본:"] + [f"  {p}" for p in result.quarantined]
                + ["실패:"] + [f"  {p}: {w}" for p, w in result.failed]))
        return result
    finally:
        session.catalog.close()


def _restore_one(session, drive: DriveInfo, recs: DriveRecords, rec: Record, result: RestoreResult) -> str | None:
    target = drive.root / rec.path
    if rec.verify_status == "corrupt" and target.is_file() and sha256_file(target) == rec.sha256:
        recs.mark(rec, "ok")  # 점검 뒤에 이미 정상으로 돌아옴
        return None
    candidates = _candidate_files(session, drive, rec.sha256)
    if not candidates:
        return "정상본이 있는 드라이브가 연결되어 있지 않습니다"
    staging = target.with_name(target.name + ".restoring")
    staging.unlink(missing_ok=True)  # 지난번에 끊긴 이 프로그램의 임시 파일
    last_error = "정상본을 찾지 못했습니다"
    for src in candidates:
        if not src.is_file():
            continue
        try:  # 1) 정상본을 옆에 복사·검증 (원본 해시가 기록과 다르면 그 정상본은 쓰지 않음)
            copy_verified(src, staging, drive.root, src.stat().st_mtime, expected_sha=rec.sha256)
            break
        except (CopyError, OSError) as e:
            last_error = f"{src}: {e}"
            staging.unlink(missing_ok=True)
    else:
        return last_error
    if target.exists():  # 2) 손상본은 지우지 않고 격리
        result.quarantined.append(str(_quarantine(drive.root, target).relative_to(drive.root).as_posix()))
    os.rename(staging, target)  # 3) 제자리에
    recs.mark(rec, "restored")
    if rec.table == "files":  # 손상 때문에 썸네일을 못 만들었으면 다시 만들게
        with recs.conn:
            recs.conn.execute("UPDATE files SET thumb_status='pending', thumb_error=NULL "
                              "WHERE rel_path=? AND thumb_status='failed'", (rec.key,))
    result.restored.append(rec.path)
    return None


# ── 보고서·기록 ──────────────────────────────────────────


def format_report(r: VerifyReport) -> str:
    role = "보관" if r.role == "storage" else "백업"
    state = {"done": "완료", "drive_missing": "드라이브 연결이 끊겨 멈춤 — 다시 연결하고 실행하면 이어서 점검합니다"}.get(
        r.status, "중단됨 — 다시 실행하면 이어서 점검합니다")
    lines = [f"점검: {r.drive_label} ({role}, {r.drive_root})  상태: {state}  (이번 점검 시작 {r.started_at[:19].replace('T', ' ')})",
             f"점검한 파일 {r.total}개: 정상 {r.ok} · 손상 {r.count('corrupt')} · 누락 {r.count('missing')}"
             + (f" · 되살림 {r.restored}" if r.restored else "")
             + (f" · 미등록 {len(r.unregistered)}" if r.status == "done" else "")]
    for p in r.problems[:50]:
        where = f"정상본: {', '.join(p.sources)}" if p.sources else "정상본 없음"
        lines.append(f"  · {STATUS_KO[p.status]} {p.path}  ({where})")
    if r.unregistered:
        lines.append("  미등록 파일 (기록에 없음, 그대로 둠):")
        lines += [f"      {x}" for x in r.unregistered[:20]]
        if len(r.unregistered) > 20:
            lines.append(f"      … 외 {len(r.unregistered) - 20}개")
    if restorable(r):
        lines.append(f"되살릴 수 있는 파일 {len(restorable(r))}개 — 정상본이 있는 드라이브를 연결하고 되살리기를 실행하세요")
    if r.log_path:
        lines.append(f"기록: {r.log_path}")
    return "\n".join(lines)


def _write_log(root: Path, kind: str, text: str) -> Path:
    logs = root / APP_DIR_NAME / "logs"
    if not drive_alive(root):
        logs = app_data_dir() / "logs"  # 드라이브가 빠졌으면 PC 쪽에 남긴다
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / f"{kind}_{datetime.now():%Y%m%d_%H%M%S}.log"
    n = 1
    while path.exists():
        path = logs / f"{kind}_{datetime.now():%Y%m%d_%H%M%S}_{n:03d}.log"
        n += 1
    path.write_text(text + "\n", encoding="utf-8")
    return path


def last_report(drive_name: str | None = None, extra_paths: list[Path] | tuple = ()) -> VerifyReport:
    """마지막(또는 진행 중인) 점검 결과를 파일을 다시 읽지 않고 기록에서 만든다."""
    session = connect(extra_paths)
    try:
        drive = _choose_drive(session, drive_name)
        recs = DriveRecords(drive)
        try:
            started = recs.meta("verify_started_at")
            done = started is None
            if done:  # 끝난 점검: 기록된 결과 전체를 본다
                started = min((r.last_verified_at for r in recs.records() if r.last_verified_at), default="~")
            return _build_report(session, drive, recs, started, "done" if done else "interrupted")
        finally:
            recs.close()
    finally:
        session.catalog.close()


# ── 명령줄 ───────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.verify", description="보관·백업 드라이브 상태 점검 (읽기 전용)")
    parser.add_argument("--drive", help="드라이브 이름 (하나만 연결되어 있으면 생략)")
    parser.add_argument("--restart", action="store_true", help="이어하지 않고 처음부터")
    parser.add_argument("--restore", action="store_true", help="손상·누락 파일 되살리기 (--yes 없으면 목록만)")
    parser.add_argument("--yes", action="store_true", help="되살리기를 실제로 실행")
    args = parser.parse_args(argv)
    try:
        if args.restore:
            report = last_report(args.drive)
            todo = restorable(report)
            print(f"되살릴 수 있는 파일 {len(todo)}개")
            for p in todo:
                print(f"  · {STATUS_KO[p.status]} {p.path}  (정상본: {', '.join(p.sources)})")
            if not args.yes or not todo:
                if todo:
                    print("실제로 되살리려면 --yes 를 붙여 다시 실행하세요")
                return 0
            res = run_restore(args.drive, [p.path for p in todo])
            print(f"되살림 {len(res.restored)}개, 격리한 손상본 {len(res.quarantined)}개, 실패 {len(res.failed)}개")
            for p, why in res.failed:
                print(f"  · 실패 {p}: {why}")
            return 0 if not res.failed else 1

        def progress(done: int, total: int, name: str = "", size: int = 0, total_bytes: int = 0) -> None:
            print(f"\r점검 중… {done}/{total} {name[:40]:<40}", end="", file=sys.stderr, flush=True)

        report = run_verify(args.drive, restart=args.restart, progress=progress)
        print(file=sys.stderr)
        print(format_report(report))
        return 0 if report.status == "done" and not report.problems else 1
    except VerifyAbort as e:
        print(str(e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    from app.power import keep_awake

    with keep_awake():  # 몇 시간 걸리는 작업 중 PC가 절전 모드로 들어가지 않게
        code = main()
    sys.exit(code)
