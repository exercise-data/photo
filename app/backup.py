"""백업: 보관 드라이브 → 백업 드라이브 한 방향 복사 (PRD F9).

안전 원칙 (CLAUDE.md 3절):
- 보관 드라이브는 읽기만 한다.
- 백업 드라이브의 파일은 덮어쓰지도 지우지도 않는다. 이름이 겹치는데 내용이 다르면 _001, _002 … 를 붙인다.
- 복사는 *.partial 임시 파일 → SHA-256 검증 → 이름 바꾸기 → 기록 (가져오기와 같은 절차).
- 보관 드라이브에서 사라진 파일은 백업에 그대로 두고 보고만 한다.

기록:
- 백업 드라이브의 .photoarchive/backup.db  : 그 백업 드라이브에 무엇이 있는지의 기준 기록
- 통합 목록(catalog.db)의 backups 표       : 위 기록의 사본 (백업 드라이브가 빠져 있어도 '백업 여부'를 알 수 있게)

구조: <백업 드라이브>/<보관 드라이브 이름>_<drive_id 앞 8자>/YYYY/YYYY-MM/... (보관 드라이브와 같은 상대경로)
보관 드라이브 이름을 바꿔도 끝의 _<id 8자>로 예전 폴더를 찾아 계속 쓴다.

백업 대상 (PRD F9.1): 백업 드라이브마다 어느 보관 드라이브를 백업할지 정한다. 기본은 '전체'(나중에 등록하는
보관 드라이브도 포함). backup.db의 meta 'targets'(JSON 목록, 없으면 전체)가 기준이고 통합 목록 backup_info에 사본.

명령줄:
    python -m app.backup [--to 백업1] --dry-run     미리보기 (아무것도 쓰지 않음)
    python -m app.backup [--to 백업1]               백업 실행 (끊기면 다시 실행하면 남은 것만)
    python -m app.backup [--to 백업1] --targets 보관1,보관2   백업 대상 정하기 (--targets all 이면 전체)
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from app.catalog import BACKUP_DB_FILE, Session, connect
from app.config import APP_DIR_NAME, SPACE_MARGIN_BYTES, app_data_dir
from app.db import _connect, bump_revision, library_path, now_iso, schema_version
from app.drives import DriveInfo, free_space, get_filesystem
from app.importer import FAT32_MAX_FILE, MAX_SUFFIX, CopyError, _quarantine, copy_verified, drive_alive, sha256_file

BACKUP_DB = BACKUP_DB_FILE
BACKUP_SCHEMA_VERSION = 1

BACKUP_DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
-- 이 백업 드라이브에 복사해 둔 파일. 보관 드라이브의 (drive_id, 상대경로)마다 한 줄
CREATE TABLE IF NOT EXISTS copies (
    storage_id TEXT NOT NULL,
    rel_path   TEXT NOT NULL,   -- 보관 드라이브 기준 상대경로
    sha256     TEXT NOT NULL,
    file_size  INTEGER NOT NULL,
    kind       TEXT NOT NULL,   -- main / sidecar
    backup_rel TEXT NOT NULL UNIQUE,   -- 백업 드라이브 기준 상대경로
    backed_at  TEXT NOT NULL,
    PRIMARY KEY (storage_id, rel_path)
);
"""


class BackupAbort(Exception):
    """백업을 시작할 수 없는 상황 (백업 드라이브 미연결 등)."""


# ── backup.db ───────────────────────────────────────────


def backup_db_path(root: Path) -> Path:
    return Path(root) / APP_DIR_NAME / BACKUP_DB


def open_backup_db(root: Path, drive_id: str) -> sqlite3.Connection:
    conn = _connect(backup_db_path(root))
    conn.executescript(BACKUP_DDL)
    if schema_version(conn) is None:
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(BACKUP_SCHEMA_VERSION),))
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('drive_id', ?)", (drive_id,))
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('revision', '0')")
    conn.commit()
    return conn


def open_backup_snapshot(root: Path) -> sqlite3.Connection | None:
    """미리보기용: 백업 드라이브에 아무 파일도 만들지 않고 읽기만 한다. 없거나 끝나지 않은 -wal이 있으면 None."""
    path = backup_db_path(root)
    if not path.is_file() or path.with_name(path.name + "-wal").exists():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _record_copy(conn: sqlite3.Connection, storage_id: str, item: dict, backup_rel: str) -> None:
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO copies VALUES (?, ?, ?, ?, ?, ?, ?)",
            (storage_id, item["rel_path"], item["sha256"], item["file_size"], item["kind"], backup_rel, now_iso()),
        )
        bump_revision(conn)


# ── 백업 폴더 ───────────────────────────────────────────


def backup_folder(root: Path, storage_id: str, storage_label: str) -> str:
    """이 보관 드라이브의 백업 폴더 이름. 이미 '<아무 이름>_<id 8자>' 폴더가 있으면 그것을 쓴다(이름 바꿔도 같은 폴더)."""
    suffix = f"_{storage_id[:8]}"
    try:
        existing = sorted(p.name for p in Path(root).iterdir() if p.is_dir() and p.name.lower().endswith(suffix.lower()))
    except OSError:
        existing = []
    return existing[0] if existing else f"{storage_label}{suffix}"


def _free_backup_rel(root: Path, wanted: str, taken: set[str]) -> str:
    """백업 드라이브에서 비어 있는 상대경로: wanted, 이름_001, 이름_002 … (덮어쓰기 없음)."""
    p = Path(wanted)
    for n in range(MAX_SUFFIX + 1):
        rel = wanted if n == 0 else (p.parent / f"{p.stem}_{n:03d}{p.suffix}").as_posix()
        dest = root / rel
        if rel.casefold() in taken or dest.exists() or dest.with_name(dest.name + ".partial").exists():
            continue
        return rel
    raise CopyError(f"같은 이름이 {MAX_SUFFIX}개를 넘습니다: {wanted}")


@dataclass
class StoragePart:
    """백업 대상 보관 드라이브 하나에 대한 계획·결과."""

    drive_id: str
    label: str
    connected: bool
    folder: str
    files: int = 0  # 보관 드라이브의 사진·동영상 수
    backed_up: int = 0  # 이미 백업된 사진·동영상 수
    pending: list[dict] = field(default_factory=list)  # 복사할 항목 (사이드카 포함)
    pending_bytes: int = 0
    only_in_backup: list[str] = field(default_factory=list)  # 보관 드라이브에서 사라졌고 백업에만 있음
    moves: int = 0  # 옮길 것 (보관 드라이브에서 날짜이동으로 자리만 바뀐 사진)
    copied: int = 0
    moved: int = 0  # 백업 드라이브 안에서 새 자리로 옮긴 사진
    copied_bytes: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)

    @property
    def pending_main(self) -> int:
        return sum(1 for it in self.pending if it["kind"] == "main")


@dataclass
class BackupReport:
    dry_run: bool
    status: str  # preview / done / interrupted / stopped_no_space / storage_missing / backup_missing
    backup_label: str
    backup_root: Path
    parts: list[StoragePart] = field(default_factory=list)
    free_bytes: int = 0
    log_path: Path | None = None
    excluded: list[str] = field(default_factory=list)  # 백업 대상이 아닌 보관 드라이브 이름
    notes: list[str] = field(default_factory=list)  # 직전 복사본 다시 확인 결과 (지난번 백업이 끊겼을 때)

    @property
    def pending(self) -> int:
        return sum(p.pending_main for p in self.parts if p.connected)

    @property
    def pending_bytes(self) -> int:
        return sum(p.pending_bytes for p in self.parts if p.connected)

    @property
    def copied(self) -> int:
        return sum(p.copied for p in self.parts)

    @property
    def errors(self) -> list[tuple[str, str]]:
        return [e for p in self.parts for e in p.errors]


def _library_items(root: Path) -> list[dict]:
    """보관 드라이브 library.db의 사진·동영상 + 사이드카 (읽기만)."""
    path = library_path(root)
    if not path.is_file():
        return []
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        items = [{**dict(r), "kind": "main"} for r in conn.execute(
            "SELECT rel_path, sha256, file_size FROM files ORDER BY taken_at, rel_path")]
        items += [{**dict(r), "kind": "sidecar"} for r in conn.execute(
            "SELECT rel_path, sha256, file_size FROM sidecars ORDER BY rel_path")]
        return items
    finally:
        conn.close()


def _copies(bconn: sqlite3.Connection | None, storage_id: str) -> dict[str, sqlite3.Row]:
    if bconn is None:
        return {}
    return {r["rel_path"]: r for r in bconn.execute("SELECT * FROM copies WHERE storage_id=?", (storage_id,))}


# ── 백업 대상 ───────────────────────────────────────────


def read_targets(session: Session, backup: DriveInfo, bconn: sqlite3.Connection | None) -> list[str] | None:
    """이 백업 드라이브의 백업 대상 보관 드라이브 id 목록 (None = 전체). backup.db가 기준, 못 읽으면 통합 목록 사본."""
    if bconn is not None:
        at = _meta(bconn, "targets_at")
        if at is not None:
            raw = _meta(bconn, "targets")
            return json.loads(raw) if raw else None
    return session.catalog.backup_targets().get(backup.drive_id)


def set_targets(backup_name: str | None, storage_ids: list[str] | None, extra_paths: list[Path] | tuple = ()) -> list[str] | None:
    """백업 대상을 정한다 (None = 전체). 백업 드라이브가 연결되어 있어야 한다. 정한 목록을 돌려준다."""
    session = connect(extra_paths)
    try:
        backup = _choose_backup(session, backup_name)
        if storage_ids is not None:
            known = {d["drive_id"] for d in session.catalog.list_drives() if d["role"] == "storage"}
            unknown = [s for s in storage_ids if s not in known]
            if unknown:
                raise BackupAbort(f"등록된 보관 드라이브가 아닙니다: {', '.join(unknown)}")
            if not storage_ids:
                raise BackupAbort("백업할 보관 드라이브를 하나 이상 고르세요")
            storage_ids = sorted(set(storage_ids))
        bconn = open_backup_db(backup.root, backup.drive_id)
        try:
            with bconn:
                if storage_ids is None:
                    bconn.execute("DELETE FROM meta WHERE key='targets'")
                else:
                    bconn.execute("INSERT OR REPLACE INTO meta VALUES ('targets', ?)", (json.dumps(storage_ids),))
                # 마이크로초까지: 잇달아 바꿔도 나중 것이 통합 목록에서 이기도록
                bconn.execute("INSERT OR REPLACE INTO meta VALUES ('targets_at', ?)",
                              (datetime.now().isoformat(timespec="microseconds"),))
                bump_revision(bconn)
            session.catalog.sync_backups(backup.drive_id, bconn)
        finally:
            bconn.close()
        session.save_copies()
        return storage_ids
    finally:
        session.catalog.close()


def _resolve_storage(session: Session, names: list[str]) -> list[str]:
    """이름(또는 id 앞부분) → 보관 드라이브 id."""
    rows = [d for d in session.catalog.list_drives() if d["role"] == "storage"]
    out = []
    for n in names:
        hit = [d["drive_id"] for d in rows if d["label"] == n or d["drive_id"].startswith(n)]
        if len(hit) != 1:
            raise BackupAbort(f"보관 드라이브 '{n}'을(를) 찾을 수 없습니다")
        out.append(hit[0])
    return out


# ── 계획 (무엇을 복사할지) ───────────────────────────────


def _plan(session: Session, backup: DriveInfo, bconn: sqlite3.Connection | None,
          excluded: list[str] | None = None) -> list[StoragePart]:
    targets = read_targets(session, backup, bconn)
    parts = []
    for d in session.catalog.list_drives():
        if d["role"] != "storage":
            continue
        if targets is not None and d["drive_id"] not in targets:
            if excluded is not None:
                excluded.append(d["label"])
            continue
        storage = session.connected(d["drive_id"])
        part = StoragePart(d["drive_id"], d["label"], storage is not None, backup_folder(backup.root, d["drive_id"], d["label"]))
        done = _copies(bconn, d["drive_id"])
        if storage is not None:
            items = _library_items(storage.root)
        else:  # 연결되지 않은 보관 드라이브: 통합 목록으로 개수만 (사이드카는 알 수 없음)
            items = [{**dict(r), "kind": "main"} for r in session.catalog.conn.execute(
                "SELECT rel_path, sha256, file_size FROM files WHERE drive_id=? ORDER BY taken_at, rel_path", (d["drive_id"],))]
        present = {it["rel_path"] for it in items}
        # 보관 드라이브에서 자리만 옮긴 파일(날짜이동): 백업에 같은 내용이 옛 자리에 있으면 복사 대신 옮긴다
        stray = {row["sha256"]: row for r, row in done.items() if r not in present} if storage is not None else {}
        for it in items:
            have = done.get(it["rel_path"])
            if have is not None and have["sha256"] == it["sha256"]:
                part.backed_up += it["kind"] == "main"
                continue
            old = stray.pop(it["sha256"], None) if have is None else None
            if old is not None:
                it = {**it, "move_from": old["rel_path"], "move_backup_rel": old["backup_rel"]}
                part.moves += it["kind"] == "main"
            else:
                part.pending_bytes += it["file_size"] or 0
            part.pending.append(it)
        part.files = sum(1 for it in items if it["kind"] == "main")
        if storage is not None:
            part.only_in_backup = sorted(r for r, row in done.items()
                                         if r not in present and row["kind"] == "main" and row["sha256"] in stray)
        parts.append(part)
    return parts


def _choose_backup(session: Session, name: str | None) -> DriveInfo:
    backups = [d for d in session.drives if d.role == "backup"]
    if name:
        backups = [d for d in backups if d.label == name or d.drive_id.startswith(name)]
    if not backups:
        what = f"'{name}' " if name else ""
        raise BackupAbort(f"연결된 {what}백업 드라이브가 없습니다. 백업 드라이브를 연결하거나 먼저 등록하세요")
    if len(backups) > 1:
        raise BackupAbort("백업 드라이브가 여러 개 연결되어 있습니다. 어느 것에 백업할지 이름으로 고르세요")
    return backups[0]


# ── 실행 ────────────────────────────────────────────────


def run_backup(backup_name: str | None = None, dry_run: bool = False, progress=None, should_stop=None,
               extra_paths: list[Path] | tuple = ()) -> BackupReport:
    """미리보기(dry_run) 또는 백업 실행. 다시 실행하면 아직 백업 안 된 것만 복사한다(이어하기).

    progress(처리한 수, 전체 수, 파일 이름, 크기, 전체 크기)
    """
    session = connect(extra_paths, write=not dry_run)
    try:
        backup = _choose_backup(session, backup_name)
        root = backup.root
        bconn = open_backup_snapshot(root) if dry_run else open_backup_db(root, backup.drive_id)
        try:
            notes: list[str] = []
            if not dry_run:
                if _meta(bconn, "copy_open") == "1":  # 지난번 백업이 끊긴 채 끝남 → 직전 복사본부터 확인
                    notes = recheck_recent(session, backup, bconn)
                with bconn:
                    bconn.execute("INSERT OR REPLACE INTO meta VALUES ('copy_open', '1')")
            excluded: list[str] = []
            report = BackupReport(dry_run, "preview" if dry_run else "done", backup.label, root,
                                  _plan(session, backup, bconn, excluded), free_space(root), excluded=excluded, notes=notes)
            if dry_run:
                return report
            report.status = _copy_all(session, backup, bconn, report, progress, should_stop)
            if report.status != "backup_missing":  # 백업 드라이브가 빠졌으면 기록할 곳이 없다 (복사한 것은 이미 기록됨)
                with bconn:
                    bconn.execute("INSERT OR REPLACE INTO meta VALUES ('last_backup_at', ?)", (now_iso(),))
                    bconn.execute("INSERT OR REPLACE INTO meta VALUES ('last_backup_status', ?)", (report.status,))
                    if report.status in CLEAN_END:
                        bconn.execute("INSERT OR REPLACE INTO meta VALUES ('copy_open', '0')")
                    bump_revision(bconn)
                session.catalog.sync_backups(backup.drive_id, bconn)
            session.save_copies()
        finally:
            if bconn is not None:
                try:
                    bconn.close()
                except sqlite3.Error:
                    pass
        report.log_path = _write_log(root, report)
        return report
    finally:
        session.catalog.close()


# 이렇게 끝나면 다음 백업 때 직전 복사본을 다시 확인하지 않는다 (드라이브가 끊겨 멈췄거나 프로그램이 꺼졌으면 확인)
CLEAN_END = ("done", "interrupted", "stopped_no_space")
RECHECK_FILES = 20
RECHECK_BYTES = 2 * 1024**3


def recheck_recent(session, backup: DriveInfo, bconn: sqlite3.Connection) -> list[str]:
    """지난번 백업이 끊긴 채 끝났을 때, 마지막으로 복사한 사본 몇 개를 다시 읽어 기록과 같은지 확인한다.

    다르거나 없으면 그 사본은 지우지 않고 격리하고 기록에서 뺀다 → 이번 백업에서 보관 드라이브의 정상본을 다시 복사한다.
    """
    rows = bconn.execute("SELECT rowid, * FROM copies ORDER BY rowid DESC LIMIT ?", (RECHECK_FILES,)).fetchall()
    notes: list[str] = []
    total = 0
    for n, r in enumerate(rows):
        if n and total + r["file_size"] > RECHECK_BYTES:
            break
        total += r["file_size"]
        target = backup.root / r["backup_rel"]
        try:
            ok = target.is_file() and sha256_file(target) == r["sha256"]
        except OSError:
            ok = False
        if ok:
            continue
        if not drive_alive(backup.root):
            notes.append(f"직전 사본을 다시 확인하던 중 {backup.label} 연결이 끊겼습니다")
            break
        moved = _quarantine(backup.root, target) if target.exists() else None
        with bconn:
            bconn.execute("DELETE FROM copies WHERE rowid=?", (r["rowid"],))
            bump_revision(bconn)
        where = f" (손상본은 {moved.relative_to(backup.root).as_posix()}에 격리)" if moved else ""
        notes.append(f"직전 사본 {r['backup_rel']}이(가) {'기록과 달라' if moved else '없어'} 다시 복사합니다{where}")
    return notes


def _copy_all(session, backup: DriveInfo, bconn, report: BackupReport, progress, should_stop) -> str:
    root = backup.root
    fat32 = (get_filesystem(root) or "").upper() in ("FAT32", "FAT")
    work = [(part, it) for part in report.parts if part.connected for it in part.pending]
    total, total_bytes = len(work), sum(it["file_size"] or 0 for _, it in work)
    if progress:
        progress(0, total, "", 0, total_bytes)
    taken = {r[0].casefold() for r in bconn.execute("SELECT backup_rel FROM copies")}
    try:
        for n, (part, it) in enumerate(work, 1):
            if should_stop and should_stop():
                return "interrupted"
            missing = _missing_drive(session, backup, part)
            if missing:
                return missing  # 드라이브가 빠짐 → 다시 연결하고 백업을 다시 실행하면 남은 것만 복사
            try:
                result = _copy_one(session, backup, bconn, part, it, fat32, taken)
            except (OSError, sqlite3.Error) as e:
                missing = _missing_drive(session, backup, part)
                if missing:
                    return missing
                part.errors.append((it["rel_path"], f"복사 실패: {e}"))
                result = "error"
            if result == "no_space":
                return "stopped_no_space"
            if progress:
                progress(n, total, Path(it["rel_path"]).name, it["file_size"] or 0, total_bytes)
    except KeyboardInterrupt:
        return "interrupted"
    return "done"


def _missing_drive(session, backup: DriveInfo, part: StoragePart) -> str | None:
    if not drive_alive(backup.root):
        return "backup_missing"
    storage = session.connected(part.drive_id)
    if storage is None or not drive_alive(storage.root):
        return "storage_missing"
    return None


def _copy_one(session, backup: DriveInfo, bconn, part: StoragePart, it: dict, fat32: bool, taken: set[str]) -> str:
    """파일 1개 복사. 돌려주는 값: copied / error / no_space"""
    root, size = backup.root, it["file_size"] or 0
    src = session.connected(part.drive_id).root / it["rel_path"]
    if not src.is_file():
        part.errors.append((it["rel_path"], "보관 드라이브에 파일이 없습니다 (점검 필요)"))
        return "error"
    if it.get("move_from") and _move_in_backup(session, backup, bconn, part, it, f"{part.folder}/{it['rel_path']}", taken):
        return "moved"
    if fat32 and size > FAT32_MAX_FILE:
        part.errors.append((it["rel_path"], "FAT32 백업 드라이브에는 4GB 넘는 파일을 저장할 수 없습니다"))
        return "error"
    if free_space(root) - size < SPACE_MARGIN_BYTES:
        return "no_space"

    wanted = f"{part.folder}/{it['rel_path']}"
    dest = root / wanted
    try:
        # 지난번에 복사는 끝났는데 기록 전에 끊긴 경우: 내용이 같으면 그대로 인정
        if dest.is_file() and wanted.casefold() not in taken and sha256_file(dest) == it["sha256"]:
            backup_rel = wanted
        else:
            backup_rel = _free_backup_rel(root, wanted, taken)
            copy_verified(src, root / backup_rel, root, src.stat().st_mtime, expected_sha=it["sha256"])
    except CopyError as e:
        msg = str(e)
        if "원본 내용이 달라졌습니다" in msg:
            msg = "보관 드라이브의 파일 내용이 기록과 다릅니다 (손상 의심, 점검 필요) — 복사하지 않음"
        part.errors.append((it["rel_path"], msg))
        return "error"
    taken.add(backup_rel.casefold())
    _record_copy(bconn, part.drive_id, it, backup_rel)
    session.catalog.add_backup(backup.drive_id, part.drive_id, it, backup_rel)
    if it["kind"] == "main":
        part.copied += 1
    part.copied_bytes += size
    return "copied"


def _move_in_backup(session, backup: DriveInfo, bconn, part: StoragePart, it: dict, wanted: str, taken: set[str]) -> bool:
    """백업 드라이브 안에서 옛 자리의 사본을 새 자리로 옮긴다 (지우지 않음). 옛 사본이 없거나 크기가 다르면 False → 복사."""
    root = backup.root
    src = root / it["move_backup_rel"]
    try:
        if not src.is_file() or src.stat().st_size != (it["file_size"] or 0):
            return False
        backup_rel = _free_backup_rel(root, wanted, taken)
        (root / backup_rel).parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, root / backup_rel)  # 같은 드라이브 안 이름 바꾸기 (덮어쓰기 없음)
    except (OSError, CopyError):
        return False
    with bconn:
        bconn.execute("DELETE FROM copies WHERE storage_id=? AND rel_path=?", (part.drive_id, it["move_from"]))
        bconn.execute("INSERT OR REPLACE INTO copies VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (part.drive_id, it["rel_path"], it["sha256"], it["file_size"], it["kind"], backup_rel, now_iso()))
        bump_revision(bconn)
    with session.catalog.conn:
        session.catalog.conn.execute("DELETE FROM backups WHERE backup_id=? AND storage_id=? AND rel_path=?",
                                     (backup.drive_id, part.drive_id, it["move_from"]))
    session.catalog.add_backup(backup.drive_id, part.drive_id, it, backup_rel)
    taken.add(backup_rel.casefold())
    taken.discard(it["move_backup_rel"].casefold())
    part.moved += it["kind"] == "main"
    for p in (src.parent, src.parent.parent):  # 비게 된 옛 월·연 폴더 정리 (비어 있을 때만 지워짐)
        try:
            p.rmdir()
        except OSError:
            break
    return True


# ── 보고서 ──────────────────────────────────────────────


def _gb(n: int) -> str:
    if n >= 1024**3:
        return f"{n / 1024**3:.2f}GB"
    return f"{n / 1024**2:.1f}MB" if n >= 1024**2 else f"{n / 1024:.0f}KB"


STATUS_KO = {
    "preview": "미리보기 (아무것도 복사하지 않음)",
    "done": "완료",
    "interrupted": "중단됨 — 다시 실행하면 남은 것만 복사합니다",
    "stopped_no_space": "백업 드라이브 공간 부족으로 멈춤 — 새 백업 드라이브를 등록해 이어서 백업할 수 있습니다",
    "storage_missing": "보관 드라이브 연결이 끊겨 멈춤 — 다시 연결하고 백업을 다시 실행하면 남은 것만 복사합니다",
    "backup_missing": "백업 드라이브 연결이 끊겨 멈춤 — 다시 연결하고 백업을 다시 실행하면 남은 것만 복사합니다",
}


def format_report(r: BackupReport) -> str:
    lines = [f"백업 → {r.backup_label} ({r.backup_root})  상태: {STATUS_KO.get(r.status, r.status)}"]
    for p in r.parts:
        head = f"- {p.label}: 사진·동영상 {p.files}개 중 백업됨 {p.backed_up}개"
        if not p.connected:
            if p.pending_main:
                head += f", 미연결 — {p.label} 연결 시 백업 가능 {p.pending_main}개 ({_gb(p.pending_bytes)})"
            lines.append(head)
            continue
        if r.dry_run:
            head += f", 새로 복사할 것 {p.pending_main - p.moves}개 ({_gb(p.pending_bytes)}, 사이드카 포함)"
            if p.moves:
                head += f", 날짜이동으로 자리만 옮길 것 {p.moves}개"
        else:
            head += f", 이번에 복사 {p.copied}개 ({_gb(p.copied_bytes)})"
            if p.moved:
                head += f", 날짜이동에 맞춰 자리 옮김 {p.moved}개"
        lines.append(head + f"  → 폴더: {p.folder}")
        if p.only_in_backup:
            lines.append(f"  · 보관 드라이브에는 없고 백업에만 있음 {len(p.only_in_backup)}개 (지우지 않고 그대로 둠)")
            lines += [f"      {x}" for x in p.only_in_backup[:10]]
        for rel, why in p.errors[:20]:
            lines.append(f"  · 오류 {rel}: {why}")
    if r.excluded:
        lines.append(f"- 백업 대상 아님 (이 백업 드라이브에는 복사하지 않음): {', '.join(r.excluded)}")
    if r.notes:
        lines.append("- 지난번 백업이 끊겨 직전 사본을 다시 확인했습니다:")
        lines += [f"  · {x}" for x in r.notes]
    if r.dry_run:
        lines.append(f"백업 드라이브 남은 공간 {_gb(r.free_bytes)}, 필요 {_gb(r.pending_bytes)}")
        if r.pending_bytes + SPACE_MARGIN_BYTES > r.free_bytes:
            lines.append("※ 공간이 부족합니다. 들어가는 만큼 복사하고 멈춥니다")
    if r.log_path:
        lines.append(f"기록: {r.log_path}")
    return "\n".join(lines)


def _write_log(root: Path, report: BackupReport) -> Path:
    logs = root / APP_DIR_NAME / "logs"
    if not drive_alive(root):
        logs = app_data_dir() / "logs"  # 백업 드라이브가 빠졌으면 PC 쪽에 남긴다
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / f"backup_{datetime.now():%Y%m%d_%H%M%S}.log"
    n = 1
    while path.exists():
        path = logs / f"backup_{datetime.now():%Y%m%d_%H%M%S}_{n:03d}.log"
        n += 1
    path.write_text(format_report(report) + "\n", encoding="utf-8")
    return path


def last_backup_at(root: Path) -> str | None:
    conn = open_backup_snapshot(root)
    if conn is None:
        return None
    try:
        return _meta(conn, "last_backup_at")
    finally:
        conn.close()


# ── 명령줄 ───────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.backup", description="보관 드라이브를 백업 드라이브로 복사합니다 (한 방향).")
    parser.add_argument("--to", help="백업 드라이브 이름 (하나만 연결되어 있으면 생략)")
    parser.add_argument("--dry-run", action="store_true", help="미리보기만 (아무것도 쓰지 않음)")
    parser.add_argument("--targets", help="백업 대상 정하기: 보관 드라이브 이름을 쉼표로 (all = 전체). 백업은 하지 않음")
    args = parser.parse_args(argv)

    if args.targets is not None:
        try:
            names = [n.strip() for n in args.targets.split(",") if n.strip()]
            if names == ["all"]:
                ids = None
            else:
                session = connect(write=False)
                try:
                    ids = _resolve_storage(session, names)
                finally:
                    session.catalog.close()
            got = set_targets(args.to, ids)
        except BackupAbort as e:
            print(str(e), file=sys.stderr)
            return 2
        print("백업 대상: " + ("전체 (나중에 등록하는 보관 드라이브 포함)" if got is None else ", ".join(names)))
        return 0

    def progress(done: int, total: int, name: str = "", size: int = 0, total_bytes: int = 0) -> None:
        print(f"\r복사 중… {done}/{total} {name[:40]:<40}", end="", file=sys.stderr, flush=True)

    try:
        report = run_backup(args.to, dry_run=args.dry_run, progress=None if args.dry_run else progress)
    except BackupAbort as e:
        print(str(e), file=sys.stderr)
        return 2
    if not args.dry_run:
        print(file=sys.stderr)
    print(format_report(report))
    return 0 if report.status in ("preview", "done") else 1


if __name__ == "__main__":
    from app.power import keep_awake

    with keep_awake():  # 몇 시간 걸리는 작업 중 PC가 절전 모드로 들어가지 않게
        code = main()
    sys.exit(code)
