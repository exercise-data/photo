"""SQLite 스키마와 쿼리.

- library.db : 각 보관 드라이브의 .photoarchive/ 안. 그 드라이브에 있는 파일의 기준 기록 (PRD F5.1·F5.2)
- jobs.db    : PC 쪽 프로그램 데이터 폴더. 가져오기 작업 진행 상태 (이어하기용, PRD F4.7)

경로는 모두 드라이브 기준 상대경로(슬래시 구분)로 저장한다 (CLAUDE.md 6절).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from app.config import APP_DIR_NAME

LIBRARY_SCHEMA_VERSION = 2  # 2: 분류(개인·업무 + 하위 분류) 추가 (Phase 6.6)
JOBS_SCHEMA_VERSION = 1


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _connect(path: Path, shared: bool = False) -> sqlite3.Connection:
    """shared=True: 여러 스레드가 (차례로) 같은 연결을 쓴다 — 쓰는 쪽이 순서를 지킨다(drive_writer)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=not shared)  # 다른 작업이 쓰는 중이면 잠깐 기다린다
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")  # 전원 차단에 대비해 기록마다 디스크까지 확실히
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ── library.db (보관 드라이브) ───────────────────────────

LIBRARY_DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS files (
    id            INTEGER PRIMARY KEY,
    sha256        TEXT NOT NULL UNIQUE,
    rel_path      TEXT NOT NULL UNIQUE,
    original_name TEXT NOT NULL,
    original_path TEXT,
    source_label  TEXT,
    media_type    TEXT NOT NULL,
    taken_at      TEXT,
    taken_at_utc  TEXT,
    subsec        TEXT,
    date_source   TEXT NOT NULL,
    date_notes    TEXT,
    width         INTEGER,
    height        INTEGER,
    duration_sec  REAL,
    orientation   INTEGER,
    file_size     INTEGER NOT NULL,
    camera_make   TEXT,
    camera_model  TEXT,
    imported_at   TEXT NOT NULL,
    thumb_status  TEXT NOT NULL DEFAULT 'pending',   -- pending / done / failed
    thumb_error   TEXT,
    last_verified_at TEXT,
    verify_status TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_taken ON files(taken_at);
-- 하위 분류 목록 (모든 드라이브 공통, 통합 목록과 같은 내용의 사본). 지우면 deleted=1로 남긴다(되돌리기·동기화용)
CREATE TABLE IF NOT EXISTS tags (
    id         TEXT PRIMARY KEY,
    parent     TEXT NOT NULL,      -- personal / work
    name       TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sidecars (
    id            INTEGER PRIMARY KEY,
    file_id       INTEGER NOT NULL REFERENCES files(id),
    rel_path      TEXT NOT NULL UNIQUE,
    original_name TEXT NOT NULL,
    sha256        TEXT NOT NULL,
    file_size     INTEGER NOT NULL
);
-- 날짜이동(app/redate.py) 중인 파일: 옮기기 전에 적고 다 끝나면 지운다. 끊겨 남아 있으면 다음 날짜이동 때 정리
CREATE TABLE IF NOT EXISTS moves (
    id      INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL,
    pairs   TEXT NOT NULL,      -- [[옛 경로, 새 경로], ...] (본 파일 먼저, 사이드카)
    state   TEXT NOT NULL,      -- 새 날짜 기록 (JSON)
    at      TEXT NOT NULL
);
"""

FILE_COLUMNS = (
    "sha256", "rel_path", "original_name", "original_path", "source_label", "media_type", "taken_at",
    "taken_at_utc", "subsec", "date_source", "date_notes", "width", "height", "duration_sec", "orientation",
    "file_size", "camera_make", "camera_model", "imported_at",
)


def library_path(drive_root: Path) -> Path:
    return Path(drive_root) / APP_DIR_NAME / "library.db"


# 나중에 추가된 열: 이미 만들어진 library.db에도 자동으로 붙인다 (기존 기록은 그대로)
LIBRARY_ADDED_COLUMNS = {
    "files": [("thumb_error", "TEXT"),
              # 분류 (PRD F12): 상위 분류, 하위 분류 id 목록(",id1,id2,"), 마지막으로 바꾼 시각(동기화 때 새것 판단)
              ("category", "TEXT NOT NULL DEFAULT 'personal'"), ("tags", "TEXT NOT NULL DEFAULT ''"),
              ("class_at", "TEXT NOT NULL DEFAULT ''"),
              # 날짜이동 (2026-12-05): 직접 고치기 전 처음 날짜. 고친 적 없으면 비어 있음
              ("orig_taken_at", "TEXT"), ("orig_taken_at_utc", "TEXT"), ("orig_date_source", "TEXT"),
              ("orig_date_notes", "TEXT")],
}


def ensure_columns(conn: sqlite3.Connection, added: dict[str, list[tuple[str, str]]]) -> None:
    for table, columns in added.items():
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def schema_version(conn: sqlite3.Connection) -> int | None:
    """DB에 적힌 판 번호. 새로 만든(빈) DB면 None."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.OperationalError:  # meta 표가 없음 = 새 DB
        return None
    return int(row[0]) if row else None


def backup_before_upgrade(conn: sqlite3.Connection, path: Path, old_version: int) -> Path:
    """DB 구조를 바꾸기 전에 지금 상태 그대로 사본을 남긴다 (예: library.v1-20261204_101500.bak.db).

    SQLite 백업 기능을 써서 아직 본 파일에 합쳐지지 않은 기록(-wal)까지 포함한다. 사본은 지우지 않는다.
    """
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    dest = path.with_name(f"{path.stem}.v{old_version}-{stamp}.bak.db")
    n = 1
    while dest.exists():
        dest = path.with_name(f"{path.stem}.v{old_version}-{stamp}_{n:03d}.bak.db")
        n += 1
    out = sqlite3.connect(dest)
    try:
        conn.backup(out)
    finally:
        out.close()
    return dest


def open_library(drive_root: Path, drive_id: str, shared: bool = False) -> sqlite3.Connection:
    path = library_path(drive_root)
    conn = _connect(path, shared)
    old = schema_version(conn)
    if old is not None and old < LIBRARY_SCHEMA_VERSION:
        backup_before_upgrade(conn, path, old)
    conn.executescript(LIBRARY_DDL)
    ensure_columns(conn, LIBRARY_ADDED_COLUMNS)
    if old is None or old < LIBRARY_SCHEMA_VERSION:
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(LIBRARY_SCHEMA_VERSION),))
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('drive_id', ?)", (drive_id,))
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('revision', '0')")
    conn.commit()
    return conn


def library_revision(conn: sqlite3.Connection) -> int:
    """기록이 바뀔 때마다 1씩 오르는 번호. 통합 목록이 다시 맞출 필요가 있는지 판단에 쓴다."""
    row = conn.execute("SELECT value FROM meta WHERE key='revision'").fetchone()
    return int(row[0]) if row else 0


def add_file(conn: sqlite3.Connection, record: dict, sidecars: list[dict]) -> int:
    """파일 1개(+사이드카)를 한 번에 기록한다. 중간에 끊기면 전부 취소된다(트랜잭션)."""
    with conn:
        cols = ", ".join(FILE_COLUMNS)
        marks = ", ".join("?" for _ in FILE_COLUMNS)
        cur = conn.execute(f"INSERT INTO files ({cols}) VALUES ({marks})", [record.get(c) for c in FILE_COLUMNS])
        file_id = cur.lastrowid
        for sc in sidecars:
            conn.execute(
                "INSERT INTO sidecars (file_id, rel_path, original_name, sha256, file_size) VALUES (?, ?, ?, ?, ?)",
                (file_id, sc["rel_path"], sc["original_name"], sc["sha256"], sc["file_size"]),
            )
        bump_revision(conn)
    return file_id


def bump_revision(conn: sqlite3.Connection) -> None:
    """기록이 바뀌었음을 표시 (통합 목록이 다음 연결 때 다시 맞추도록). 호출하는 쪽의 트랜잭션 안에서 쓴다."""
    conn.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='revision'")


def file_by_sha(conn: sqlite3.Connection, sha256: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM files WHERE sha256=?", (sha256,)).fetchone()


# ── jobs.db (PC) ────────────────────────────────────────

JOBS_DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS import_jobs (
    id            INTEGER PRIMARY KEY,
    created_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,      -- running / interrupted / stopped_no_space / source_missing / done / discarded
    source_roots  TEXT NOT NULL,      -- JSON 목록
    source_label  TEXT,
    scan_notes    TEXT,               -- 탐색 단계에서 건너뛴 파일·짝 없는 사이드카 (JSON)
    log_path      TEXT
);
CREATE TABLE IF NOT EXISTS import_items (
    id            INTEGER PRIMARY KEY,
    job_id        INTEGER NOT NULL REFERENCES import_jobs(id),
    seq           INTEGER NOT NULL,   -- 처리 순서 (촬영일시 → 서브초 → 원본 이름)
    source_root   TEXT NOT NULL,
    source_path   TEXT NOT NULL,
    size          INTEGER NOT NULL,
    mtime         REAL NOT NULL,
    plan          TEXT NOT NULL,      -- 촬영일시·기종·사이드카 등 (JSON) — 이어하기 때 ExifTool을 다시 돌리지 않으려고
    status        TEXT NOT NULL,      -- pending / copying / copied / duplicate / error
    drive_id      TEXT,
    dest_rel      TEXT,
    sha256        TEXT,
    dup_of        TEXT,
    message       TEXT,
    UNIQUE (job_id, source_path)
);
CREATE INDEX IF NOT EXISTS idx_items_job ON import_items(job_id, status, seq);
"""


def jobs_path(app_dir: Path) -> Path:
    return Path(app_dir) / "jobs.db"


def open_jobs(app_dir: Path) -> sqlite3.Connection:
    conn = _connect(jobs_path(app_dir))
    conn.executescript(JOBS_DDL)
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(JOBS_SCHEMA_VERSION),))
    conn.commit()
    return conn


def create_job(
    conn: sqlite3.Connection, source_roots: list[Path], source_label: str | None, items: list[dict], scan_notes: dict
) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO import_jobs (created_at, status, source_roots, source_label, scan_notes) VALUES (?, 'running', ?, ?, ?)",
            (now_iso(), json.dumps([str(p) for p in source_roots], ensure_ascii=False), source_label,
             json.dumps(scan_notes, ensure_ascii=False)),
        )
        job_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO import_items (job_id, seq, source_root, source_path, size, mtime, plan, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')",
            [
                (job_id, i, str(it["source_root"]), str(it["source_path"]), it["size"], it["mtime"],
                 json.dumps(it["plan"], ensure_ascii=False))
                for i, it in enumerate(items)
            ],
        )
    return job_id


def update_item(conn: sqlite3.Connection, item_id: int, **fields) -> None:
    sets = ", ".join(f"{k}=?" for k in fields)
    with conn:
        conn.execute(f"UPDATE import_items SET {sets} WHERE id=?", [*fields.values(), item_id])


def set_job_status(conn: sqlite3.Connection, job_id: int, status: str, log_path: str | None = None) -> None:
    finished = now_iso() if status == "done" else None
    with conn:
        conn.execute(
            "UPDATE import_jobs SET status=?, finished_at=COALESCE(?, finished_at), log_path=COALESCE(?, log_path) WHERE id=?",
            (status, finished, log_path, job_id),
        )


def get_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM import_jobs WHERE id=?", (job_id,)).fetchone()


def unfinished_jobs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM import_jobs WHERE status NOT IN ('done', 'discarded') ORDER BY id DESC"
    ).fetchall()


def pending_items(conn: sqlite3.Connection, job_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM import_items WHERE job_id=? AND status IN ('pending', 'copying') ORDER BY seq", (job_id,)
    ).fetchall()


def job_items(conn: sqlite3.Connection, job_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM import_items WHERE job_id=? ORDER BY seq", (job_id,)).fetchall()
