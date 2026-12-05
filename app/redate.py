"""날짜이동: 타임라인에서 고른 사진의 촬영일시를 박사님이 직접 고친다 (2026-12-05).

방식
- shift    : 시간 옮기기 (+N년 N개월 N일 N시간 N분). 카메라 시계가 틀렸을 때. 고른 사진끼리의 순서·간격은 그대로.
             날짜 미확인 사진은 옮길 기준이 없어 건너뛴다.
- set      : 날짜 지정 (YYYY-MM-DD). 각 사진의 시각(시분초)은 그대로 두고 날짜만 바꾼다(미확인 사진은 00:00:00).
- unknown  : 날짜 미확인으로 (`_미확인날짜/원래이름`).
- original : 처음 읽은 날짜로 (직접 고치기 전 값).

보관 드라이브에서 일어나는 일
- 새 날짜에 맞는 폴더·이름(`연/연-월/연-월-일_시분초`)으로 **같은 드라이브 안에서 이름만 옮긴다**(사이드카 포함).
  파일 내용·EXIF는 건드리지 않으므로 해시는 그대로다. 이름이 겹치면 _001 (덮어쓰기 없음). 원본 드라이브는 손대지 않는다.
- 처음 읽은 날짜는 library.db의 orig_* 칸에 남긴다(처음 고칠 때 한 번). 처음 날짜로 돌아가면 비운다.
- 옮기기 전에 할 일을 library.db의 moves 표에 적어 두고, 다 끝나면 지운다. 중간에 끊기면(전원·드라이브 빠짐)
  다음 날짜이동 때 그 기록을 보고 마저 끝내거나 되돌린다(recover_moves).
- 백업 드라이브의 사본은 다음 백업 때 새 위치로 옮겨진다(app/backup.py, 지우지 않음).
"""

from __future__ import annotations

import calendar
import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path, PurePosixPath

from app.catalog import Catalog
from app.config import app_data_dir
from app.db import bump_revision, library_path, library_revision, now_iso, open_jobs, open_library
from app.drives import DriveInfo
from app.importer import CopyError, choose_name, drive_alive, target_parts

TS = "%Y-%m-%d %H:%M:%S"
MIN_DATE = datetime(1900, 1, 1)
MODES = ("shift", "set", "unknown", "original")
SOURCE_KO = {"exif": "사진 정보", "video_meta": "동영상 정보", "filename": "파일 이름", "mtime": "파일 수정일",
             "unknown": "날짜 미확인", "manual": "직접 수정"}
STATE_FIELDS = ("taken_at", "taken_at_utc", "date_source", "date_notes")


class RedateError(ValueError):
    """요청 자체가 잘못됨 (화면에 그대로 보여 줄 문구)."""


@dataclass
class Shift:
    years: int = 0
    months: int = 0
    days: int = 0
    hours: int = 0
    minutes: int = 0

    def empty(self) -> bool:
        return not any((self.years, self.months, self.days, self.hours, self.minutes))

    def text(self) -> str:
        parts = [(self.years, "년"), (self.months, "개월"), (self.days, "일"), (self.hours, "시간"), (self.minutes, "분")]
        out = " ".join(f"{v:+d}{u}" for v, u in parts if v)
        return out or "0"

    def apply(self, t: datetime) -> datetime:
        months = t.month - 1 + self.months + self.years * 12
        y, m = t.year + months // 12, months % 12 + 1
        if not 1 <= y <= 9998:
            raise RedateError("옮긴 날짜가 범위를 벗어납니다")
        t = t.replace(year=y, month=m, day=min(t.day, calendar.monthrange(y, m)[1]))
        return t + timedelta(days=self.days, hours=self.hours, minutes=self.minutes)


@dataclass
class Target:
    """사진 하나를 이렇게 바꾼다: state = taken_at, taken_at_utc, date_source, date_notes."""

    drive_id: str
    sha: str
    name: str            # 화면 표시용 (원래 이름)
    old: dict            # 바꾸기 전 state (되돌리기용)
    new: dict
    prefer: str | None = None      # 되돌리기: 원래 있던 자리 (비어 있으면 그 이름으로)
    rel_before: str | None = None  # 실행하면서 채움: 옮기기 전 자리


@dataclass
class Plan:
    files: int = 0                      # 고른 사진 수
    targets: list[Target] = field(default_factory=list)
    unchanged: int = 0                  # 이미 그 날짜 (바뀌는 것 없음)
    skipped_unknown: int = 0            # 시간 옮기기: 날짜 미확인이라 건너뜀
    skipped_original: int = 0           # 처음 날짜로: 고친 적이 없음
    offline: dict[str, int] = field(default_factory=dict)  # 연결되지 않은 드라이브 이름 → 수
    bad_range: int = 0                  # 1900년 이전·미래가 되는 사진 (전체 거절)


def _parse(s: str | None) -> datetime | None:
    return datetime.strptime(s, TS) if s else None


def _fmt(t: datetime | None) -> str | None:
    return t.strftime(TS) if t else None


def _utc_moved(utc: str | None, old: datetime | None, new: datetime | None) -> str | None:
    """기록된 UTC도 현지 시각이 움직인 만큼 함께 옮긴다."""
    if not utc or old is None or new is None:
        return None
    try:
        return (datetime.fromisoformat(utc) + (new - old)).isoformat()
    except ValueError:
        return None


def _was(row) -> str:
    """'원래 날짜' 설명: 2000-01-01 18:47:22 (사진 정보)."""
    when = row["orig_taken_at"] if row["orig_date_source"] else row["taken_at"]
    src = row["orig_date_source"] or row["date_source"]
    return f"{when or '날짜 미확인'} ({SOURCE_KO.get(src, src)})"


def _manual_state(row, new_t: datetime | None, how: str) -> dict:
    old_t = _parse(row["taken_at"])
    return {
        "taken_at": _fmt(new_t),
        "taken_at_utc": _utc_moved(row["taken_at_utc"], old_t, new_t),
        "date_source": "manual" if new_t else "unknown",
        "date_notes": f"직접 {how} — 처음 날짜: {_was(row)}",
    }


def _state(row) -> dict:
    return {k: row[k] for k in STATE_FIELDS}


def _lib_rows(root: Path, shas: list[str]) -> dict[str, sqlite3.Row]:
    """보관 드라이브 library.db에서 읽기만 (미리보기용)."""
    path = library_path(root)
    if not path.is_file():
        return {}
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
        extra = ", ".join(c if c in cols else f"NULL AS {c}" for c in ORIG_FIELDS)
        out = {}
        for i in range(0, len(shas), 500):
            chunk = shas[i:i + 500]
            for r in conn.execute(f"SELECT *, {extra} FROM files WHERE sha256 IN ({', '.join('?' for _ in chunk)})", chunk):
                out[r["sha256"]] = r
        return out
    finally:
        conn.close()


ORIG_FIELDS = ("orig_taken_at", "orig_taken_at_utc", "orig_date_source", "orig_date_notes")


def make_plan(cat_conn: sqlite3.Connection, drives: dict[str, DriveInfo], shas: list[str], mode: str,
              shift: Shift | None = None, day: str | None = None) -> Plan:
    """고른 사진(sha)을 어떻게 바꿀지 계산한다. 파일은 건드리지 않는다."""
    if mode not in MODES:
        raise RedateError(f"알 수 없는 방식: {mode}")
    if mode == "shift" and (shift is None or shift.empty()):
        raise RedateError("옮길 시간을 넣어 주세요")
    new_day: date | None = None
    if mode == "set":
        try:
            new_day = datetime.strptime((day or "").strip(), "%Y-%m-%d").date()
        except ValueError as e:
            raise RedateError("날짜를 2004-02-01 모양으로 넣어 주세요") from e
    limit = datetime.now() + timedelta(days=1)
    plan = Plan(files=len(shas))
    where: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    for i in range(0, len(shas), 500):
        chunk = shas[i:i + 500]
        for r in cat_conn.execute(
            "SELECT f.sha256, f.drive_id, COALESCE(d.label, substr(f.drive_id, 1, 8)) FROM files f "
            f"LEFT JOIN drives d ON d.drive_id = f.drive_id WHERE f.sha256 IN ({', '.join('?' for _ in chunk)})", chunk):
            where.setdefault(r[1], []).append(r[0])
            labels[r[1]] = r[2]
    for drive_id, ids in where.items():
        d = drives.get(drive_id)
        rows = _lib_rows(d.root, ids) if d is not None and d.role == "storage" else {}
        for sha in ids:
            row = rows.get(sha)
            if row is None:
                plan.offline[labels[drive_id]] = plan.offline.get(labels[drive_id], 0) + 1
                continue
            old_t = _parse(row["taken_at"])
            if mode == "shift":
                if old_t is None:
                    plan.skipped_unknown += 1
                    continue
                new = _manual_state(row, shift.apply(old_t), f"시간 옮김 ({shift.text()})")
            elif mode == "set":
                new = _manual_state(row, datetime.combine(new_day, old_t.time() if old_t else time(0)), "날짜 지정")
            elif mode == "unknown":
                new = _manual_state(row, None, "날짜 미확인으로 바꿈")
            else:  # original
                if not row["orig_date_source"]:
                    plan.skipped_original += 1
                    continue
                new = {"taken_at": row["orig_taken_at"], "taken_at_utc": row["orig_taken_at_utc"],
                       "date_source": row["orig_date_source"], "date_notes": row["orig_date_notes"]}
            new_t = _parse(new["taken_at"])
            if new_t is not None and not (MIN_DATE <= new_t <= limit) and mode != "original":
                plan.bad_range += 1
                continue
            old = _state(row)
            if (new["taken_at"], new["date_source"]) == (old["taken_at"], old["date_source"]):
                plan.unchanged += 1
                continue
            plan.targets.append(Target(drive_id, sha, row["original_name"], old, new))
    plan.targets.sort(key=lambda t: (t.old["taken_at"] or "~", t.name))
    return plan


def describe(mode: str, n: int, shift: Shift | None = None, day: str | None = None) -> str:
    if mode == "shift":
        return f"{n:,}개 날짜이동 ({shift.text()})"
    if mode == "set":
        return f"{n:,}개 날짜를 {day}(으)로"
    if mode == "unknown":
        return f"{n:,}개를 날짜 미확인으로"
    return f"{n:,}개를 처음 날짜로"


def plan_dict(plan: Plan, examples: int = 6) -> dict:
    def ex(t: Target) -> dict:
        return {"name": t.name, "from": t.old["taken_at"], "to": t.new["taken_at"]}

    olds = [t.old["taken_at"] for t in plan.targets if t.old["taken_at"]]
    news = sorted(t.new["taken_at"] for t in plan.targets if t.new["taken_at"])
    return {
        "files": plan.files, "changes": len(plan.targets), "unchanged": plan.unchanged,
        "skipped_unknown": plan.skipped_unknown, "skipped_original": plan.skipped_original,
        "offline": plan.offline, "bad_range": plan.bad_range,
        "from_range": [min(olds), max(olds)] if olds else None,
        "to_range": [news[0], news[-1]] if news else None,
        "to_unknown": sum(1 for t in plan.targets if not t.new["taken_at"]),
        "examples": [ex(t) for t in plan.targets[:examples]],
    }


# ── 실행 (파일 옮기기 + 기록) ─────────────────────────────


@dataclass
class Result:
    moved: int = 0      # 폴더·이름이 바뀐 사진
    updated: int = 0    # 날짜 기록만 바뀜 (같은 폴더·이름 그대로)
    errors: list[tuple[str, str]] = field(default_factory=list)
    done: list[Target] = field(default_factory=list)  # 실제로 바뀐 것 (되돌리기용)
    stopped: bool = False
    recovered: int = 0  # 지난번에 끊긴 날짜이동을 마저 정리한 수


def _norm(rel: str) -> str:
    return rel.casefold()


def _reserved(lib: sqlite3.Connection) -> set[str]:
    out = {_norm(r[0]) for r in lib.execute("SELECT rel_path FROM files")}
    out |= {_norm(r[0]) for r in lib.execute("SELECT rel_path FROM sidecars")}
    return out


def _keeps_name(cur: str, folder: str, base: str) -> bool:
    """지금 이름이 이미 새 날짜의 이름(base 또는 base_NNN)이면 옮기지 않는다."""
    p = PurePosixPath(cur)
    return p.parent.as_posix() == folder and re.fullmatch(re.escape(base) + r"(_\d{3})?", p.stem, re.IGNORECASE) is not None


def _new_state_sql(lib, file_id: int, new: dict) -> None:
    """state를 적고, 처음 날짜(orig_*)를 처음 고칠 때 한 번 남긴다. 처음 날짜로 돌아오면 비운다."""
    row = lib.execute(f"SELECT {', '.join(STATE_FIELDS)}, {', '.join(ORIG_FIELDS)} FROM files WHERE id=?", (file_id,)).fetchone()
    orig = [row[k] for k in ORIG_FIELDS] if row["orig_date_source"] else [row[k] for k in STATE_FIELDS]
    if (new["taken_at"], new["date_source"]) == (orig[0], orig[2]):
        orig = [None] * 4
    lib.execute(
        "UPDATE files SET taken_at=?, taken_at_utc=?, date_source=?, date_notes=?, "
        "orig_taken_at=?, orig_taken_at_utc=?, orig_date_source=?, orig_date_notes=? WHERE id=?",
        [new[k] for k in STATE_FIELDS] + orig + [file_id],
    )


def _rename_all(root: Path, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """(옛, 새) 차례로 이름 바꾸기. 실패하면 이미 바꾼 것을 되돌리고 예외를 다시 던진다."""
    done = []
    try:
        for old, new in pairs:
            dest = root / new
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.rename(root / old, dest)  # Windows: dest가 있으면 실패 → 덮어쓰기 없음
            done.append((old, new))
    except OSError:
        _undo_renames(root, done)
        raise
    return done


def _undo_renames(root: Path, done: list[tuple[str, str]]) -> None:
    for old, new in reversed(done):
        try:
            if (root / new).exists() and not (root / old).exists():
                os.rename(root / new, root / old)
        except OSError:
            pass


def _drop_empty_dirs(root: Path, rels: list[str]) -> None:
    """옮기고 나서 빈 폴더(월·연)는 정리한다. 비어 있지 않으면 그대로 (os.rmdir은 빈 폴더만 지운다)."""
    for rel in rels:
        p = (root / rel).parent
        while p != root and root in p.parents:
            try:
                p.rmdir()
            except OSError:
                break
            p = p.parent


def recover_moves(lib: sqlite3.Connection, root: Path) -> int:
    """지난번 날짜이동이 끊겨 남은 기록을 정리한다: 파일이 새 자리에 있으면 기록을 마저 바꾸고, 아니면 제자리로."""
    n = 0
    for m in lib.execute("SELECT * FROM moves").fetchall():
        pairs = [tuple(p) for p in json.loads(m["pairs"])]
        main_old, main_new = pairs[0]
        moved = (root / main_new).exists() and not (root / main_old).exists()
        try:
            if moved:
                for old, new in pairs[1:]:  # 사이드카 중 아직 못 옮긴 것
                    if (root / old).exists() and not (root / new).exists():
                        os.rename(root / old, root / new)
                with lib:
                    _apply_record(lib, m["file_id"], pairs, json.loads(m["state"]))
                    lib.execute("DELETE FROM moves WHERE id=?", (m["id"],))
            else:
                _undo_renames(root, pairs)
                with lib:
                    lib.execute("DELETE FROM moves WHERE id=?", (m["id"],))
            n += 1
        except (OSError, sqlite3.Error):
            continue
    return n


def _apply_record(lib, file_id: int, pairs: list[tuple[str, str]], new: dict) -> None:
    """한 트랜잭션 안에서: 경로·날짜 기록 바꾸기."""
    main_old, main_new = pairs[0]
    lib.execute("UPDATE files SET rel_path=?, thumb_status=CASE thumb_status WHEN 'failed' THEN 'pending' "
                "ELSE thumb_status END WHERE id=?", (main_new, file_id))
    for old, new_rel in pairs[1:]:
        lib.execute("UPDATE sidecars SET rel_path=? WHERE rel_path=?", (new_rel, old))
    _new_state_sql(lib, file_id, new)
    bump_revision(lib)


def apply(targets: list[Target], drives: dict[str, DriveInfo], catalog: Catalog,
          progress=None, should_stop=None) -> Result:
    """targets대로 보관 드라이브의 파일을 옮기고 library.db·통합 목록·가져오기 기록을 고친다."""
    result = Result()
    total = len(targets)
    by_drive: dict[str, list[Target]] = {}
    for t in targets:
        by_drive.setdefault(t.drive_id, []).append(t)
    n = 0
    jobs = open_jobs(app_data_dir())
    try:
        for drive_id, items in by_drive.items():
            d = drives.get(drive_id)
            if d is None or d.role != "storage" or not drive_alive(d.root):
                result.errors += [(t.name, "보관 드라이브가 연결되어 있지 않습니다") for t in items]
                n += len(items)
                continue
            root = d.root
            lib = open_library(root, drive_id)
            try:
                result.recovered += recover_moves(lib, root)
                reserved = _reserved(lib)
                emptied: list[str] = []
                for t in items:
                    if should_stop and should_stop():
                        result.stopped = True
                        return result
                    n += 1
                    if progress:
                        progress("redate", n, total, t.name)
                    try:
                        moved = _apply_one(lib, jobs, catalog, root, drive_id, t, reserved, emptied)
                    except (OSError, CopyError, sqlite3.Error) as e:
                        if not drive_alive(root):
                            result.errors.append((t.name, "보관 드라이브 연결이 끊겼습니다"))
                            result.stopped = True
                            return result
                        result.errors.append((t.name, str(e)))
                        continue
                    if moved is None:
                        result.errors.append((t.name, "보관 드라이브 기록에 없습니다 (점검 필요)"))
                        continue
                    result.moved += moved
                    result.updated += not moved
                    result.done.append(t)
                _drop_empty_dirs(root, emptied)
            finally:
                with catalog.conn:
                    catalog.conn.execute("INSERT OR REPLACE INTO drive_sync VALUES (?, ?, ?)",
                                         (drive_id, library_revision(lib), now_iso()))
                lib.close()
    finally:
        jobs.close()
    return result


def _preferred(root: Path, prefer: str | None, folder: str, base: str, sc_exts: list[str],
               reserved: set[str]) -> tuple[str, dict[str, str]] | None:
    """되돌릴 때 원래 자리가 새 날짜의 이름이고 비어 있으면 그 자리 그대로 (_001 순서가 뒤바뀌지 않게)."""
    if not prefer or not _keeps_name(prefer, folder, base):
        return None
    stem = PurePosixPath(prefer).with_suffix("").as_posix()
    sidecars = {x: f"{stem}{x}" for x in sc_exts}
    names = [prefer, *sidecars.values()]
    if any(_norm(x) in reserved or (root / x).exists() or (root / (x + ".partial")).exists() for x in names):
        return None
    reserved.update(_norm(x) for x in names)
    return prefer, sidecars


def _apply_one(lib, jobs, catalog: Catalog, root: Path, drive_id: str, t: Target,
               reserved: set[str], emptied: list[str]) -> bool | None:
    """사진 하나. 옮겼으면 True, 기록만 바꿨으면 False, 기록에 없으면 None."""
    row = lib.execute("SELECT id, rel_path, original_name FROM files WHERE sha256=?", (t.sha,)).fetchone()
    if row is None:
        return None
    cur = row["rel_path"]
    sidecars = [r[0] for r in lib.execute("SELECT rel_path FROM sidecars WHERE file_id=? ORDER BY rel_path", (row["id"],))]
    folder, base = target_parts({"taken_at": t.new["taken_at"], "name": row["original_name"]})
    if _keeps_name(cur, folder, base):
        pairs = [(cur, cur)]
    else:
        if not (root / cur).is_file():
            raise CopyError("보관 드라이브에 파일이 없습니다 (점검 필요)")
        ext = PurePosixPath(cur).suffix.lower()
        sc_ext = {PurePosixPath(s).suffix.lower(): s for s in sidecars}
        main, sc_new = _preferred(root, t.prefer, folder, base, list(sc_ext), reserved) or             choose_name(root, folder, base, ext, list(sc_ext), reserved)
        pairs = [(cur, main)] + [(sc_ext[x], sc_new[x]) for x in sc_ext]
    t.rel_before = cur
    move = pairs[0][0] != pairs[0][1]
    if move:
        with lib:  # 옮기기 전에 할 일을 적어 둔다 (끊기면 recover_moves가 정리)
            mid = lib.execute("INSERT INTO moves (file_id, pairs, state, at) VALUES (?, ?, ?, ?)",
                              (row["id"], json.dumps(pairs, ensure_ascii=False),
                               json.dumps(t.new, ensure_ascii=False), now_iso())).lastrowid
        try:
            done = _rename_all(root, pairs)
        except OSError:
            with lib:
                lib.execute("DELETE FROM moves WHERE id=?", (mid,))
            for _, new in pairs:
                reserved.discard(_norm(new))
            raise
        try:
            with lib:
                _apply_record(lib, row["id"], pairs, t.new)
                lib.execute("DELETE FROM moves WHERE id=?", (mid,))
        except sqlite3.Error:
            _undo_renames(root, done)
            raise
        for old, _ in pairs:
            reserved.discard(_norm(old))
        emptied.append(cur)
    else:
        with lib:
            _new_state_sql(lib, row["id"], t.new)
            bump_revision(lib)
    with catalog.conn:
        catalog.conn.execute(
            "UPDATE files SET rel_path=?, taken_at=?, date_source=?, date_notes=? WHERE drive_id=? AND rel_path=?",
            (pairs[0][1], t.new["taken_at"], t.new["date_source"], t.new["date_notes"], drive_id, cur))
    if move:
        with jobs:  # 끊긴 가져오기를 이어할 때 '직전 복사본 다시 확인'이 옮긴 파일을 없다고 보지 않게
            for old, new in pairs:
                jobs.execute("UPDATE import_items SET dest_rel=? WHERE drive_id=? AND dest_rel=?", (new, drive_id, old))
    return move
