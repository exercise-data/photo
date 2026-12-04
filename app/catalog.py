"""통합 목록(catalog.db): 모든 보관 드라이브의 파일 요약 (PRD F5.4).

- 위치: PC(%LOCALAPPDATA%\\PhotoArchive\\catalog.db) + 연결된 모든 보관·백업 드라이브의 .photoarchive/catalog.db 사본
- 중복 판정은 이 목록 기준이라, 연결되지 않은 드라이브에 있는 사진도 중복으로 잡힌다.
- 각 보관 드라이브의 항목은 그 드라이브의 library.db가 기준이다. revision(바뀐 횟수)으로 최신 여부를 판단한다.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from app.config import APP_DIR_NAME, app_data_dir
from app.classify import has_class_columns, merge_tags, merge_with_library, read_classes, read_tags
from app.db import backup_before_upgrade, ensure_columns, library_path, library_revision, now_iso, open_library, schema_version
from app.drives import DriveInfo, find_drives

CATALOG_FILE = "catalog.db"
BACKUP_DB_FILE = "backup.db"  # 백업 드라이브의 기준 기록 (app/backup.py)
CATALOG_SCHEMA_VERSION = 4  # 2: 타임라인 정보 패널용 항목 추가 (Phase 4), 3: 분류 (Phase 6.6), 4: 백업 기록 (Phase 6)

CATALOG_DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS drives (
    drive_id     TEXT PRIMARY KEY,
    role         TEXT NOT NULL,
    label        TEXT NOT NULL,
    seq          INTEGER,
    created_at   TEXT,
    last_path    TEXT,
    last_seen_at TEXT
);
CREATE TABLE IF NOT EXISTS drive_sync (
    drive_id  TEXT PRIMARY KEY,
    revision  INTEGER NOT NULL,
    synced_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    drive_id     TEXT NOT NULL,
    rel_path     TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    taken_at     TEXT,
    media_type   TEXT,
    file_size    INTEGER,
    camera_make  TEXT,
    camera_model TEXT,
    date_source  TEXT,
    original_name TEXT,
    width        INTEGER,
    height       INTEGER,
    duration_sec REAL,
    date_notes   TEXT,
    orientation  INTEGER,
    PRIMARY KEY (drive_id, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_catalog_sha ON files(sha256);
CREATE INDEX IF NOT EXISTS idx_catalog_size ON files(file_size);
DROP INDEX IF EXISTS idx_catalog_taken;
-- 타임라인 순서 그대로의 색인: 10만 장 중 어디로 건너뛰어도 전체를 다시 정렬하지 않는다
CREATE INDEX IF NOT EXISTS idx_catalog_order ON files(taken_at, rel_path, drive_id);
-- 하위 분류 목록 (library.db의 tags와 같은 모양)
CREATE TABLE IF NOT EXISTS tags (
    id         TEXT PRIMARY KEY,
    parent     TEXT NOT NULL,
    name       TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted    INTEGER NOT NULL DEFAULT 0
);
-- 백업 기록 (각 백업 드라이브의 backup.db 사본). 백업 드라이브의 revision은 drive_sync에 둔다
CREATE TABLE IF NOT EXISTS backups (
    backup_id  TEXT NOT NULL,
    storage_id TEXT NOT NULL,
    rel_path   TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    file_size  INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    backup_rel TEXT NOT NULL,
    backed_at  TEXT NOT NULL,
    PRIMARY KEY (backup_id, storage_id, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_backups_file ON backups(storage_id, rel_path);
-- 백업 드라이브별 마지막 백업 시각 (알림용)
CREATE TABLE IF NOT EXISTS backup_info (
    backup_id      TEXT PRIMARY KEY,
    last_backup_at TEXT
);
-- 드라이브별 마지막 점검 시각·결과 요약 (알림용)
CREATE TABLE IF NOT EXISTS verify_info (
    drive_id         TEXT PRIMARY KEY,
    last_verified_at TEXT,
    summary          TEXT
);
"""
# 분류 칸이 생긴 뒤에 만드는 색인 (개인/업무 필터에서도 타임라인 순서 그대로)
CATALOG_LATE_DDL = "CREATE INDEX IF NOT EXISTS idx_catalog_cat ON files(category, taken_at, rel_path, drive_id);"
CLASS_FIELDS = ("category", "tags", "class_at")
CLASS_DEFAULTS = {"category": "'personal'", "tags": "''", "class_at": "''"}

FILE_FIELDS = (
    "drive_id", "rel_path", "sha256", "taken_at", "media_type", "file_size", "camera_make", "camera_model", "date_source",
    "original_name", "width", "height", "duration_sec", "date_notes", "orientation",
)
# 예전 판 통합 목록에 없던 열 (열 때 자동으로 붙인다)
CATALOG_ADDED_COLUMNS = {
    "files": [("original_name", "TEXT"), ("width", "INTEGER"), ("height", "INTEGER"), ("duration_sec", "REAL"),
              ("date_notes", "TEXT"), ("orientation", "INTEGER"),
              ("category", "TEXT NOT NULL DEFAULT 'personal'"), ("tags", "TEXT NOT NULL DEFAULT ''"),
              ("class_at", "TEXT NOT NULL DEFAULT ''")],
    # 백업 대상 보관 드라이브 (JSON 목록, NULL = 전체). 기준은 백업 드라이브의 backup.db, 여기는 사본 (2026-12-05)
    "backup_info": [("targets", "TEXT"), ("targets_at", "TEXT")],
}
DRIVE_FIELDS = ("drive_id", "role", "label", "seq", "created_at", "last_path", "last_seen_at")
BACKUP_FIELDS = ("backup_id", "storage_id", "rel_path", "sha256", "file_size", "kind", "backup_rel", "backed_at")


def pc_catalog_path() -> Path:
    return app_data_dir() / CATALOG_FILE


def drive_catalog_path(drive_root: Path) -> Path:
    return Path(drive_root) / APP_DIR_NAME / CATALOG_FILE


def read_catalog() -> sqlite3.Connection:
    """PC 통합 목록을 읽기용으로 연다 (화면 요청마다 새로 열고 닫는다)."""
    conn = sqlite3.connect(pc_catalog_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


class Catalog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        version = schema_version(self.conn)
        if version is not None and version < CATALOG_SCHEMA_VERSION:
            backup_before_upgrade(self.conn, self.path, version)  # 구조를 바꾸기 전 사본 (PC 데이터 폴더)
        self.conn.executescript(CATALOG_DDL)
        ensure_columns(self.conn, CATALOG_ADDED_COLUMNS)
        self.conn.execute(CATALOG_LATE_DDL)
        if version is not None and version < CATALOG_SCHEMA_VERSION:
            # 예전 판: 새 항목을 채우려고 각 보관 드라이브가 다음에 연결될 때 library.db에서 다시 읽게 한다
            self.conn.execute("UPDATE drive_sync SET revision = -1")
        if version is None or version < CATALOG_SCHEMA_VERSION:
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(CATALOG_SCHEMA_VERSION),))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ── 드라이브 ──

    def upsert_drive(self, info: DriveInfo) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO drives VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(drive_id) DO UPDATE SET "
                "role=excluded.role, label=excluded.label, seq=excluded.seq, last_path=excluded.last_path, "
                "last_seen_at=excluded.last_seen_at",
                (info.drive_id, info.role, info.label, info.seq, info.created_at, str(info.root), now_iso()),
            )

    def list_drives(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM drives ORDER BY role DESC, seq, label")]

    def find_drive(self, name: str) -> dict | None:
        for d in self.list_drives():
            if d["label"] == name or d["drive_id"].startswith(name):
                return d
        return None

    def drive_label(self, drive_id: str) -> str:
        row = self.conn.execute("SELECT label FROM drives WHERE drive_id=?", (drive_id,)).fetchone()
        return row[0] if row else drive_id[:8]

    def known_paths(self) -> list[Path]:
        return [Path(r[0]) for r in self.conn.execute("SELECT last_path FROM drives WHERE last_path IS NOT NULL")]

    def _meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_active(self, drive_id: str) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('active_drive_id', ?)", (drive_id,))
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('active_set_at', ?)", (now_iso(),))

    def active_drive_id(self) -> str | None:
        return self._meta("active_drive_id")

    # ── 파일 ──

    def find_by_sha(self, sha256: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT f.drive_id, f.rel_path, COALESCE(d.label, substr(f.drive_id, 1, 8)) AS label "
            "FROM files f LEFT JOIN drives d ON d.drive_id = f.drive_id WHERE f.sha256=?",
            (sha256,),
        )
        return [dict(r) for r in rows]

    def has_size(self, size: int) -> bool:
        return self.conn.execute("SELECT 1 FROM files WHERE file_size=? LIMIT 1", (size,)).fetchone() is not None

    def count_files(self, drive_id: str | None = None) -> int:
        if drive_id:
            return self.conn.execute("SELECT COUNT(*) FROM files WHERE drive_id=?", (drive_id,)).fetchone()[0]
        return self.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]

    def add_file(self, drive_id: str, record: dict, library_rev: int) -> None:
        """가져오기 중 1개씩 추가 (같은 작업 안의 중복도 바로 잡히도록)."""
        row = {**record, "drive_id": drive_id}
        with self.conn:
            self.conn.execute(
                f"INSERT OR REPLACE INTO files ({', '.join(FILE_FIELDS)}) VALUES ({', '.join('?' for _ in FILE_FIELDS)})",
                [row.get(k) for k in FILE_FIELDS],
            )
            self.conn.execute("INSERT OR REPLACE INTO drive_sync VALUES (?, ?, ?)", (drive_id, library_rev, now_iso()))

    # ── 백업 기록 ──

    def add_backup(self, backup_id: str, storage_id: str, item: dict, backup_rel: str) -> None:
        """백업 중 1개씩 추가 (백업 드라이브의 backup.db에 적은 뒤)."""
        with self.conn:
            self.conn.execute(
                f"INSERT OR REPLACE INTO backups VALUES ({', '.join('?' for _ in BACKUP_FIELDS)})",
                (backup_id, storage_id, item["rel_path"], item["sha256"], item["file_size"], item["kind"], backup_rel, now_iso()),
            )

    def _replace_backup_rows(self, backup_id: str, rows: list[tuple]) -> None:
        self.conn.execute("DELETE FROM backups WHERE backup_id=?", (backup_id,))
        self.conn.executemany(f"INSERT INTO backups VALUES ({', '.join('?' for _ in BACKUP_FIELDS)})", rows)

    def _set_last_backup(self, backup_id: str, when: str | None) -> None:
        """더 나중 시각일 때만 바꾼다."""
        if when:
            self.conn.execute(
                "INSERT INTO backup_info (backup_id, last_backup_at) VALUES (?, ?) ON CONFLICT(backup_id) DO UPDATE SET "
                "last_backup_at=excluded.last_backup_at WHERE excluded.last_backup_at > COALESCE(last_backup_at, '')",
                (backup_id, when),
            )

    def _set_targets(self, backup_id: str, targets: str | None, at: str | None) -> None:
        """백업 대상(JSON 또는 NULL=전체). 더 나중에 정한 것일 때만 바꾼다."""
        if at:
            self.conn.execute(
                "INSERT INTO backup_info (backup_id, targets, targets_at) VALUES (?, ?, ?) ON CONFLICT(backup_id) DO UPDATE SET "
                "targets=excluded.targets, targets_at=excluded.targets_at WHERE excluded.targets_at > COALESCE(targets_at, '')",
                (backup_id, targets, at),
            )

    def backup_targets(self) -> dict[str, list[str] | None]:
        """백업 드라이브별 백업 대상 보관 드라이브 id 목록 (None = 전체)."""
        return {r[0]: (json.loads(r[1]) if r[1] else None)
                for r in self.conn.execute("SELECT backup_id, targets FROM backup_info")}

    def sync_backups(self, backup_id: str, bconn: sqlite3.Connection) -> bool:
        """백업 드라이브의 backup.db를 기준으로 그 드라이브의 백업 기록을 다시 맞춘다. 바뀐 게 없으면 건너뜀."""
        rev = library_revision(bconn)
        row = self.conn.execute("SELECT revision FROM drive_sync WHERE drive_id=?", (backup_id,)).fetchone()
        if row and row[0] == rev:
            return False
        rows = bconn.execute(f"SELECT {', '.join(BACKUP_FIELDS[1:])} FROM copies").fetchall()
        meta = {r[0]: r[1] for r in bconn.execute("SELECT key, value FROM meta")}
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self._replace_backup_rows(backup_id, [(backup_id, *tuple(r)) for r in rows])
            self._set_last_backup(backup_id, meta.get("last_backup_at"))
            self._set_targets(backup_id, meta.get("targets"), meta.get("targets_at"))
            self.conn.execute("INSERT OR REPLACE INTO drive_sync VALUES (?, ?, ?)", (backup_id, rev, now_iso()))
        return True

    def set_last_verified(self, drive_id: str, when: str, summary: str) -> None:
        with self.conn:
            self._set_last_verified(drive_id, when, summary)

    def _set_last_verified(self, drive_id: str, when: str | None, summary: str | None) -> None:
        if when:
            self.conn.execute(
                "INSERT INTO verify_info VALUES (?, ?, ?) ON CONFLICT(drive_id) DO UPDATE SET "
                "last_verified_at=excluded.last_verified_at, summary=excluded.summary "
                "WHERE excluded.last_verified_at > COALESCE(last_verified_at, '')",
                (drive_id, when, summary),
            )

    def last_verifications(self) -> dict[str, dict]:
        return {r[0]: {"at": r[1], "summary": r[2]} for r in self.conn.execute("SELECT * FROM verify_info")}

    def last_backups(self) -> dict[str, str]:
        return {r[0]: r[1] for r in self.conn.execute("SELECT backup_id, last_backup_at FROM backup_info")}

    def _replace_drive_rows(self, drive_id: str, fields: tuple[str, ...], rows: list[tuple]) -> None:
        """그 드라이브 항목을 rows로 통째로 바꾼다. 단, 이 목록에 더 나중에 적힌 분류는 지키고(아직 드라이브에 못 옮겨 적은 변경),
        호출하는 쪽의 트랜잭션(BEGIN IMMEDIATE) 안에서 쓴다."""
        keep = read_classes(self.conn, drive_id)
        self.conn.execute("DELETE FROM files WHERE drive_id=?", (drive_id,))
        self.conn.executemany(
            f"INSERT INTO files ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})", rows
        )
        self.conn.executemany(
            "UPDATE files SET category=?, tags=?, class_at=? WHERE drive_id=? AND rel_path=? AND class_at < ?",
            [(*v, drive_id, rel, v[2]) for rel, v in keep.items() if v[2]],
        )

    def sync_from_library(self, drive_id: str, lib: sqlite3.Connection, push: bool = True) -> bool:
        """보관 드라이브의 library.db를 기준으로 그 드라이브 항목을 다시 맞춘다. 바뀐 게 없으면 건너뜀.

        분류는 따로 양쪽을 맞춘다(나중에 바뀐 쪽이 이김). push=False면 드라이브에 쓰지 않는다.
        """
        rev = library_revision(lib)
        row = self.conn.execute("SELECT revision FROM drive_sync WHERE drive_id=?", (drive_id,)).fetchone()
        with_class = has_class_columns(lib)
        changed = False
        if not (row and row[0] == rev):
            fields = FILE_FIELDS + (CLASS_FIELDS if with_class else ())
            rows = lib.execute(f"SELECT {', '.join(fields[1:])} FROM files").fetchall()
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")  # 읽기(지킬 분류)부터 쓰기까지 다른 기록이 끼어들지 않게
                self._replace_drive_rows(drive_id, fields, [(drive_id, *tuple(r)) for r in rows])
                self.conn.execute("INSERT OR REPLACE INTO drive_sync VALUES (?, ?, ?)", (drive_id, rev, now_iso()))
            changed = True
        if with_class:
            pulled, _ = merge_with_library(self.conn, drive_id, lib, push=push)
            changed = changed or pulled > 0
        return changed

    # ── 사본과 합치기 ──

    def merge_from(self, other_path: Path) -> None:
        """다른 곳(드라이브)의 통합 목록 사본과 합친다. 드라이브별로 revision이 더 높은 쪽을 택한다.

        사본이 예전 판이면 없는 항목은 비워 두고, 그 드라이브가 연결될 때 library.db에서 다시 읽게 한다.
        """
        other = _open_readonly(other_path)
        try:
            theirs = {r[0]: r[1] for r in other.execute("SELECT key, value FROM meta")}
            stale = int(theirs.get("schema_version") or 1) < CATALOG_SCHEMA_VERSION
            their_cols = {r[1] for r in other.execute("PRAGMA table_info(files)")}
            their_tables = {r[0] for r in other.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            fields = FILE_FIELDS + CLASS_FIELDS
            select = ", ".join(c if c in their_cols else CLASS_DEFAULTS.get(c, "NULL") for c in fields)
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                merge_tags(self.conn, read_tags(other).values())
                for d in other.execute("SELECT * FROM drives"):
                    mine = self.conn.execute("SELECT last_seen_at FROM drives WHERE drive_id=?", (d["drive_id"],)).fetchone()
                    if mine is None or (d["last_seen_at"] or "") > (mine[0] or ""):
                        self.conn.execute(
                            f"INSERT OR REPLACE INTO drives VALUES ({', '.join('?' for _ in DRIVE_FIELDS)})",
                            [d[k] for k in DRIVE_FIELDS],
                        )
                for s in other.execute("SELECT * FROM drive_sync"):
                    revision = -1 if stale else s["revision"]
                    mine = self.conn.execute("SELECT revision FROM drive_sync WHERE drive_id=?", (s["drive_id"],)).fetchone()
                    if mine is not None and mine[0] >= revision:
                        continue
                    rows = other.execute(f"SELECT {select} FROM files WHERE drive_id=?", (s["drive_id"],)).fetchall()
                    self._replace_drive_rows(s["drive_id"], fields, [tuple(r) for r in rows])
                    if "backups" in their_tables:  # 백업 드라이브의 기록이면 백업 기록도 함께
                        self._replace_backup_rows(s["drive_id"], [tuple(r) for r in other.execute(
                            f"SELECT {', '.join(BACKUP_FIELDS)} FROM backups WHERE backup_id=?", (s["drive_id"],))])
                    self.conn.execute(
                        "INSERT OR REPLACE INTO drive_sync VALUES (?, ?, ?)", (s["drive_id"], revision, s["synced_at"])
                    )
                if "class_at" in their_cols:  # 사본 쪽이 더 나중에 바꾼 분류 (다른 PC에서 분류한 경우 등)
                    self.conn.executemany(
                        "UPDATE files SET category=?, tags=?, class_at=? WHERE drive_id=? AND rel_path=? AND class_at < ?",
                        [(r[0], r[1], r[2], r[3], r[4], r[2]) for r in other.execute(
                            "SELECT category, tags, class_at, drive_id, rel_path FROM files WHERE class_at > ''")],
                    )
                if "backup_info" in their_tables:
                    for b in other.execute("SELECT backup_id, last_backup_at FROM backup_info"):
                        self._set_last_backup(b[0], b[1])
                    if "targets_at" in {r[1] for r in other.execute("PRAGMA table_info(backup_info)")}:
                        for b in other.execute("SELECT backup_id, targets, targets_at FROM backup_info"):
                            self._set_targets(b[0], b[1], b[2])
                if "verify_info" in their_tables:
                    for v in other.execute("SELECT drive_id, last_verified_at, summary FROM verify_info"):
                        self._set_last_verified(v[0], v[1], v[2])
                if (theirs.get("active_set_at") or "") > (self._meta("active_set_at") or ""):
                    self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('active_drive_id', ?)", (theirs["active_drive_id"],))
                    self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('active_set_at', ?)", (theirs["active_set_at"],))
        finally:
            other.close()

    def save_copy(self, drive_root: Path) -> None:
        """이 목록의 사본을 드라이브에 저장한다 (임시 파일에 쓴 뒤 이름 바꾸기)."""
        dest = drive_catalog_path(drive_root)
        tmp = dest.with_name(dest.name + ".partial")
        tmp.unlink(missing_ok=True)
        out = sqlite3.connect(tmp)
        try:
            self.conn.backup(out)
            out.execute("PRAGMA journal_mode=DELETE")
            out.commit()
        finally:
            out.close()
        os.replace(tmp, dest)


@dataclass
class Session:
    """프로그램이 지금 보고 있는 상태: 통합 목록 + 연결된 드라이브."""

    catalog: Catalog
    drives: list[DriveInfo] = field(default_factory=list)

    def connected(self, drive_id: str | None) -> DriveInfo | None:
        return next((d for d in self.drives if d.drive_id == drive_id), None)

    def active_storage(self) -> DriveInfo | None:
        """'현재 사용 중' 보관 드라이브가 연결되어 있으면 그 정보, 아니면 None."""
        d = self.connected(self.catalog.active_drive_id())
        return d if d and d.role == "storage" else None

    def active_label(self) -> str | None:
        active = self.catalog.active_drive_id()
        return self.catalog.drive_label(active) if active else None

    def save_copies(self) -> list[str]:
        """연결된 드라이브마다 통합 목록 사본을 저장한다. 그사이 빠진 드라이브는 건너뛰고 그 이름을 돌려준다.

        PC의 통합 목록이 기준이고 드라이브의 것은 사본이므로, 건너뛰어도 다음에 연결될 때 다시 맞춰진다.
        """
        skipped = []
        for d in self.drives:
            try:
                self.catalog.save_copy(d.root)
            except (OSError, sqlite3.Error):
                skipped.append(d.label)
        return skipped

    def drive_rows(self) -> list[dict]:
        active = self.catalog.active_drive_id()
        rows = []
        for r in self.catalog.list_drives():
            d = self.connected(r["drive_id"])
            rows.append({**r, "connected": d is not None, "path": str(d.root) if d else r["last_path"], "active": r["drive_id"] == active})
        return rows


def connect(extra_paths: list[Path] | tuple = (), write: bool = True) -> Session:
    """드라이브를 찾고 통합 목록을 최신으로 맞춘다.

    write=False(미리보기)일 때는 드라이브에 아무것도 쓰지 않는다 (PC 쪽 통합 목록만 갱신).
    """
    catalog = Catalog(pc_catalog_path())
    drives = find_drives([*catalog.known_paths(), *extra_paths])
    # 1) 드라이브에 있는 사본과 합치기 (PC 목록이 없거나 오래됐을 때 복구)
    for d in drives:
        copy = drive_catalog_path(d.root)
        if copy.is_file():
            catalog.merge_from(copy)
    # 사본에서 새로 알게 된 드라이브 위치가 있으면 한 번 더 찾기
    more = find_drives([*catalog.known_paths(), *extra_paths])
    known_ids = {d.drive_id for d in drives}
    drives += [d for d in more if d.drive_id not in known_ids]
    # 2) 드라이브 정보(현재 위치) 갱신
    for d in drives:
        catalog.upsert_drive(d)
    # 3) 보관 드라이브의 library.db 기준으로 맞추기, 사본 저장
    if write:
        for d in drives:
            if d.role == "storage":
                lib = open_library(d.root, d.drive_id)
                try:
                    catalog.sync_from_library(d.drive_id, lib)
                finally:
                    lib.close()
            elif d.role == "backup":
                _sync_backup_drive(catalog, d)
        session = Session(catalog, drives)
        session.save_copies()
        return session
    for d in drives:  # 미리보기: 드라이브에 아무 파일도 만들지 않고 읽기만
        lib = _open_library_snapshot(library_path(d.root)) if d.role == "storage" else None
        if lib is None:
            continue
        try:
            catalog.sync_from_library(d.drive_id, lib, push=False)
        except sqlite3.Error:
            pass  # 읽지 못하면 드라이브의 통합 목록 사본(위 1단계)으로 대신한다
        finally:
            lib.close()
    return Session(catalog, drives)


def _sync_backup_drive(catalog: Catalog, d: DriveInfo) -> None:
    """백업 드라이브의 backup.db(있을 때만)로 백업 기록을 맞춘다. 없으면 아무것도 만들지 않는다."""
    path = Path(d.root) / APP_DIR_NAME / BACKUP_DB_FILE
    if not path.is_file():
        return
    conn = sqlite3.connect(path, timeout=30)
    try:
        catalog.sync_backups(d.drive_id, conn)
    finally:
        conn.close()


def _open_library_snapshot(path: Path) -> sqlite3.Connection | None:
    """library.db를 '변경 불가' 모드로 연다. 이 모드는 -wal/-shm 보조 파일을 만들지 않는다.

    끝나지 않은 -wal 파일이 남아 있으면(전원 차단 등) 내용이 불완전할 수 있으므로 읽지 않는다.
    """
    if not path.is_file() or path.with_name(path.name + "-wal").exists():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn
