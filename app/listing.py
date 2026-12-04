"""타임라인 목록 조건(필터)과 순서 — 화면 목록(/api/items)과 '선택한 범위' 풀이(분류·내보내기)가 같은 규칙을 쓴다.

순서: 날짜 있는 항목(촬영일시 → 상대경로 → 드라이브) → 맨 끝에 날짜 미확인 항목.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from app.classify import CATEGORIES, TAG_ID_RE

ORDER_SQL = {
    "asc": "ORDER BY taken_at, rel_path, drive_id",
    "desc": "ORDER BY taken_at DESC, rel_path DESC, drive_id DESC",
}
UNDATED_ORDER_SQL = {"asc": "ORDER BY rel_path, drive_id", "desc": "ORDER BY rel_path DESC, drive_id DESC"}
REVIEW_SOURCES = ("mtime", "unknown")
# 백업 기록(통합 목록 backups)에 같은 위치·같은 내용이 없는 항목
UNBACKED_SQL = ("NOT EXISTS (SELECT 1 FROM backups b WHERE b.storage_id = files.drive_id "
                "AND b.rel_path = files.rel_path AND b.sha256 = files.sha256)")  # 날짜를 확인해 볼 필요가 있는 항목 (PRD F7.6)


@dataclass
class ListFilter:
    type: str | None = None          # photo / video
    review: bool = False             # 날짜 확인 필요만
    drive: str | None = None         # 보관 드라이브 하나만
    cat: str | None = None           # personal / work
    tags: list[str] = field(default_factory=list)  # 하위 분류 id (하나라도 붙은 사진)
    unbacked: bool = False           # 어느 백업 드라이브에도 백업 안 된 것만 (Phase 6)

    @classmethod
    def parse(cls, type_: str | None = None, review: bool = False, drive: str | None = None, cat: str | None = None,
              tags: str | list[str] | None = None, unbacked: bool = False) -> ListFilter:
        if isinstance(tags, str):
            tags = [t for t in tags.split(",") if t]
        return cls(type_ or None, bool(review), drive or None, cat if cat in CATEGORIES else None,
                    [t for t in (tags or []) if TAG_ID_RE.match(t)], bool(unbacked))

    def where(self, extra: str | None = None) -> tuple[str, list]:
        conds, args = ([extra] if extra else []), []
        if self.type == "photo":
            conds.append("media_type IN ('photo', 'raw')")
        elif self.type == "video":
            conds.append("media_type = 'video'")
        if self.review:
            conds.append(f"date_source IN ({', '.join('?' for _ in REVIEW_SOURCES)})")
            args += REVIEW_SOURCES
        if self.drive:
            conds.append("drive_id = ?")
            args.append(self.drive)
        if self.cat:
            conds.append("category = ?")
            args.append(self.cat)
        if self.tags:
            conds.append("(" + " OR ".join("tags LIKE ?" for _ in self.tags) + ")")
            args += [f"%,{t},%" for t in self.tags]
        if self.unbacked:
            conds.append(UNBACKED_SQL)
        return (" WHERE " + " AND ".join(conds) if conds else ""), args


def page(conn: sqlite3.Connection, f: ListFilter, order: str, offset: int, limit: int, columns: str) -> list[sqlite3.Row]:
    """타임라인 순서로 offset번째부터 limit개."""
    dated, args = f.where("taken_at IS NOT NULL")
    undated, _ = f.where("taken_at IS NULL")
    rows = conn.execute(
        f"SELECT {columns} FROM files{dated} {ORDER_SQL[order]} LIMIT ? OFFSET ?", [*args, limit, offset]
    ).fetchall()
    if len(rows) < limit:  # 날짜 있는 항목이 끝나면 날짜 미확인 항목으로 이어서
        n_dated = conn.execute(f"SELECT COUNT(*) FROM files{dated}", args).fetchone()[0]
        rows += conn.execute(
            f"SELECT {columns} FROM files{undated} {UNDATED_ORDER_SQL[order]} LIMIT ? OFFSET ?",
            [*args, limit - len(rows), max(0, offset - n_dated)],
        ).fetchall()
    return rows


def count(conn: sqlite3.Connection, f: ListFilter) -> int:
    where, args = f.where()
    return conn.execute(f"SELECT COUNT(*) FROM files{where}", args).fetchone()[0]
