"""분류·내보내기 API (Phase 6.6, PRD F12).

- 분류를 바꾸면 PC 통합 목록에 바로 적고, 그 사진이 있는 보관 드라이브가 연결되어 있으면 그 드라이브의 library.db에도 적는다.
  연결되지 않은 드라이브 몫은 그 드라이브가 연결될 때 자동으로 옮겨 적힌다 (catalog.sync_from_library).
- 고른 사진은 'sha256 목록' 또는 '지금 보는 목록(필터·정렬)의 몇 번째부터 몇 번째까지'로 받는다.
  후자는 수만 장(한 달 전체 등)을 화면이 하나하나 받아 오지 않고도 고를 수 있게 하려는 것이다.
  보는 동안 목록이 바뀌었으면(개수가 다르면) 엉뚱한 사진이 바뀌지 않게 거절한다.
- 파일은 하나도 바뀌지 않는다. 바뀌는 것은 DB의 분류 표시뿐이다.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from app.catalog import Catalog, pc_catalog_path, read_catalog
from app.classify import (
    CAT_KO,
    CATEGORIES,
    TAG_ID_RE,
    UndoEntry,
    describe,
    live_tags,
    merge_tags,
    name_problem,
    new_tag_id,
    plan_change,
    read_tags,
    split_tags,
    stamp,
)
from app.export import check as export_check
from app.export import collect, forbidden_reason, source_roots
from app.export import run as export_run
from app.importer import ImportAbort
from app.listing import ListFilter, count, page
from app.redate import RedateError, Shift, Target, describe as redate_describe, make_plan, plan_dict
from app.redate import apply as redate_apply
from app.tasks import TaskBusy

if TYPE_CHECKING:
    from app.api import AppState
    from app.tasks import TaskRunner

MAX_SELECTION = 300_000
SHA_LEN = 64


class SelIn(BaseModel):
    """고른 사진: ids(sha256 목록) 또는 ranges([시작, 끝) 번호 묶음 + 그때 보던 목록 조건)."""

    ids: list[str] | None = None
    ranges: list[list[int]] | None = None
    total: int | None = None  # 고를 때 화면이 본 전체 개수 (바뀌었으면 거절)
    order: str = Field("asc", pattern="^(asc|desc)$")
    type: str | None = None
    review: bool = False
    drive: str | None = None
    cat: str | None = None
    tags: list[str] | None = None
    unbacked: bool = False


class ClassifyIn(BaseModel):
    sel: SelIn
    action: str  # apply / set_category / add_tag / remove_tag
    category: str | None = None
    tag: str | None = None
    add: list[str] | None = None     # apply: 붙일 하위 분류
    remove: list[str] | None = None  # apply: 뺄 하위 분류
    preview: bool = False


class SummaryIn(BaseModel):
    sel: SelIn


class TagIn(BaseModel):
    parent: str
    name: str


class NameIn(BaseModel):
    name: str


class ShiftIn(BaseModel):
    years: int = Field(0, ge=-200, le=200)
    months: int = Field(0, ge=-2400, le=2400)
    days: int = Field(0, ge=-100_000, le=100_000)
    hours: int = Field(0, ge=-1_000_000, le=1_000_000)
    minutes: int = Field(0, ge=-10_000_000, le=10_000_000)


class RedateIn(BaseModel):
    sel: SelIn
    mode: str             # shift / set / unknown / original
    shift: ShiftIn | None = None
    day: str | None = None  # set: YYYY-MM-DD


class ExportIn(BaseModel):
    sel: SelIn
    dest: str


def _chunks(seq: list, n: int = 500):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def resolve(sel: SelIn) -> list[str]:
    """고른 사진을 sha256 목록으로 (순서 유지, 겹침 없이)."""
    if sel.ids is not None:
        shas = list(dict.fromkeys(sel.ids))
        if any(len(s) != SHA_LEN or not all(c in "0123456789abcdef" for c in s) for s in shas):
            raise HTTPException(400, "잘못된 항목 번호")
    else:
        if not sel.ranges:
            raise HTTPException(400, "고른 사진이 없습니다")
        f = ListFilter.parse(sel.type, sel.review, sel.drive, sel.cat, sel.tags, sel.unbacked)
        conn = read_catalog()
        try:
            total = count(conn, f)
            if sel.total is not None and sel.total != total:
                raise HTTPException(409, "그사이 목록이 바뀌었습니다(새로 가져옴 등). 화면을 다시 불러온 뒤 다시 골라 주세요")
            shas = []
            for r in sel.ranges:
                if len(r) != 2 or not (0 <= r[0] < r[1] <= total):
                    raise HTTPException(400, "고른 범위가 목록을 벗어났습니다")
                shas += [x[0] for x in page(conn, f, sel.order, r[0], r[1] - r[0], "sha256")]
        finally:
            conn.close()
        shas = list(dict.fromkeys(shas))
    if not shas:
        raise HTTPException(400, "고른 사진이 없습니다")
    if len(shas) > MAX_SELECTION:
        raise HTTPException(400, f"한 번에 {MAX_SELECTION:,}개까지 고를 수 있습니다")
    return shas


def _current(conn: sqlite3.Connection, shas: list[str]) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    for chunk in _chunks(shas):
        for r in conn.execute(
            f"SELECT sha256, category, tags FROM files WHERE sha256 IN ({', '.join('?' for _ in chunk)})", chunk
        ):
            out.setdefault(r[0], (r[1], r[2]))
    return out


def add_classify_routes(app: FastAPI, state: AppState, runner: TaskRunner) -> None:
    lock = threading.Lock()  # 분류 기록은 한 번에 하나 (읽고 → 계산하고 → 쓰기까지)

    def storage_connected():
        return [d for d in state.drives.values() if d.role == "storage"]

    def write_files(cat: Catalog, rows: list[tuple[str, str, str]]) -> list[str]:
        """rows: (sha, category, tags). 통합 목록 → 연결된 보관 드라이브 순으로 적는다.

        돌려주는 값: 연결되지 않아 나중에 옮겨 적힐 드라이브 이름.
        """
        at = stamp()
        params = [(c, t, at, sha, at) for sha, c, t in rows]
        with cat.conn:
            cat.conn.executemany("UPDATE files SET category=?, tags=?, class_at=? WHERE sha256=? AND class_at < ?", params)
        drive_ids: set[str] = set()
        for chunk in _chunks([r[0] for r in rows]):
            drive_ids |= {r[0] for r in cat.conn.execute(
                f"SELECT DISTINCT drive_id FROM files WHERE sha256 IN ({', '.join('?' for _ in chunk)})", chunk)}
        tags = list(read_tags(cat.conn).values())
        pending = []
        for did in sorted(drive_ids):
            d = state.drives.get(did)
            if d is None or d.role != "storage":
                pending.append(cat.drive_label(did))
                continue
            state.writer.put(did, tags, params)  # 드라이브에는 뒤에서 적는다 (외장하드를 기다리지 않음)
        state.save_copies_later()
        return pending

    def write_tag(cat: Catalog, row: dict) -> None:
        row = {**row, "updated_at": stamp()}
        with cat.conn:
            merge_tags(cat.conn, [row])
        for d in storage_connected():
            state.writer.put(d.drive_id, [row])  # 뒤에서 적는다. 못 적으면 다음 연결 때 통합 목록에서 옮겨 적는다
        state.save_copies_later()

    def open_catalog() -> Catalog:
        return Catalog(pc_catalog_path())

    def get_tag(cat: Catalog, tag_id: str, alive: bool = True) -> dict:
        tag = read_tags(cat.conn).get(tag_id) if TAG_ID_RE.match(tag_id) else None
        if tag is None or (alive and tag["deleted"]):
            raise HTTPException(404, "하위 분류를 찾을 수 없습니다")
        return tag

    def undo_info() -> dict:
        top = state.undo.peek()
        return {"undo": top.label if top else None}

    # ── 분류 목록·개수 ──

    @app.get("/api/classes")
    def classes():
        conn = read_catalog()
        try:
            tags = live_tags(conn)
            groups = conn.execute("SELECT category, tags, COUNT(*) FROM files GROUP BY category, tags").fetchall()
        finally:
            conn.close()
        per_cat = dict.fromkeys(CATEGORIES, 0)
        per_tag = dict.fromkeys(tags, 0)
        for c, t, n in groups:
            per_cat[c] = per_cat.get(c, 0) + n
            for i in split_tags(t):
                if i in per_tag:
                    per_tag[i] += n
        out = sorted(({"id": i, "parent": t["parent"], "name": t["name"], "n": per_tag[i]} for i, t in tags.items()),
                     key=lambda x: (CATEGORIES.index(x["parent"]), x["name"].casefold()))
        return {"categories": [{"id": c, "name": CAT_KO[c], "n": per_cat.get(c, 0)} for c in CATEGORIES],
                "tags": out, "total": sum(per_cat.values()), **undo_info()}

    # ── 사진 분류 바꾸기 ──

    @app.post("/api/classify")
    def classify(body: ClassifyIn):
        shas = resolve(body.sel)
        with lock:
            cat = open_catalog()
            try:
                tags = live_tags(cat.conn)
                try:
                    plan = plan_change(_current(cat.conn, shas), tags, body.action, body.category, body.tag,
                                       body.add, body.remove)
                except ValueError as e:
                    raise HTTPException(400, str(e)) from e
                summary = {"files": plan.files, "changes": len(plan.changes),
                           "dropped_files": plan.dropped_files, "dropped_tags": plan.dropped_tags}
                if body.preview or not plan.changes:
                    return {**summary, "pending": [], **undo_info()}
                label = describe(body.action, plan.files, body.category, tags.get(body.tag or ""),
                                 [tags[i]["name"] for i in body.add or [] if i in tags],
                                 [tags[i]["name"] for i in body.remove or [] if i in tags and i not in (body.add or [])])
                pending = write_files(cat, [(c.sha, c.new_cat, c.new_tags) for c in plan.changes])
                state.undo.push(UndoEntry(label, "files", files=[(c.sha, c.old_cat, c.old_tags) for c in plan.changes]))
            finally:
                cat.close()
        return {**summary, "label": label, "pending": pending, **undo_info()}

    @app.post("/api/classify/summary")
    def classify_summary(body: SummaryIn):
        """고른 사진의 분류 현황: 상위 분류별 수, 하위 분류별로 붙어 있는 수 (목록의 체크·반쯤 표시용)."""
        shas = resolve(body.sel)
        conn = read_catalog()
        try:
            tags = live_tags(conn)
            cur = _current(conn, shas)
        finally:
            conn.close()
        per_cat = dict.fromkeys(CATEGORIES, 0)
        per_tag: dict[str, int] = {}
        for c, t in cur.values():
            per_cat[c] = per_cat.get(c, 0) + 1
            for i in split_tags(t):
                if i in tags:
                    per_tag[i] = per_tag.get(i, 0) + 1
        return {"files": len(cur), "categories": per_cat, "tags": per_tag}

    # ── 하위 분류 관리 ──

    @app.post("/api/tags")
    def tag_create(body: TagIn):
        with lock:
            cat = open_catalog()
            try:
                problem = name_problem(body.name, body.parent, read_tags(cat.conn))
                if problem:
                    raise HTTPException(400, problem)
                row = {"id": new_tag_id(), "parent": body.parent, "name": body.name.strip(), "deleted": 0}
                write_tag(cat, row)
                state.undo.push(UndoEntry(f"하위 분류 '{row['name']}' 만들기", "tag", tag_id=row["id"]))
            finally:
                cat.close()
        return {"id": row["id"], **undo_info()}

    @app.post("/api/tags/{tag_id}/rename")
    def tag_rename(tag_id: str, body: NameIn):
        with lock:
            cat = open_catalog()
            try:
                tag = get_tag(cat, tag_id)
                problem = name_problem(body.name, tag["parent"], read_tags(cat.conn), exclude_id=tag_id)
                if problem:
                    raise HTTPException(400, problem)
                write_tag(cat, {**tag, "name": body.name.strip()})
                state.undo.push(UndoEntry(f"'{tag['name']}' → '{body.name.strip()}' 이름 바꾸기", "tag",
                                          tag_before=tag, tag_id=tag_id))
            finally:
                cat.close()
        return {"id": tag_id, **undo_info()}

    @app.post("/api/tags/{tag_id}/delete")
    def tag_delete(tag_id: str):
        """하위 분류 지우기: 이름표만 없어진다. 사진과 상위 분류는 그대로 (PRD F12.6)."""
        with lock:
            cat = open_catalog()
            try:
                tag = get_tag(cat, tag_id)
                write_tag(cat, {**tag, "deleted": 1})
                state.undo.push(UndoEntry(f"하위 분류 '{tag['name']}' 지우기", "tag", tag_before=tag, tag_id=tag_id))
            finally:
                cat.close()
        return {"id": tag_id, **undo_info()}

    # ── 되돌리기 ──

    @app.get("/api/undo")
    def undo_get():
        return undo_info()

    @app.post("/api/undo")
    def undo_do():
        with lock:
            entry = state.undo.peek()
            if entry is None:
                raise HTTPException(404, "되돌릴 분류 변경이 없습니다")
            if entry.kind == "dates":  # 파일을 옮기는 일이라 뒤에서 도는 작업으로
                back = [Target(t.drive_id, t.sha, t.name, t.new, t.old, prefer=t.rel_before) for t in entry.dates]
                task = start_redate(back, f"되돌리기: {entry.label}", None)
                state.undo.pop()
                return {"undone": entry.label, "pending": [], "task": task, **undo_info()}
            cat = open_catalog()
            try:
                pending: list[str] = []
                if entry.kind == "files":
                    pending = write_files(cat, entry.files)
                else:
                    now = get_tag(cat, entry.tag_id, alive=False)
                    if entry.tag_before is None:  # 새로 만든 것 → 지움
                        write_tag(cat, {**now, "deleted": 1})
                    else:
                        before = entry.tag_before
                        if not before["deleted"]:
                            problem = name_problem(before["name"], before["parent"], read_tags(cat.conn), exclude_id=entry.tag_id)
                            if problem:
                                raise HTTPException(409, f"되돌릴 수 없습니다: {problem}")
                        write_tag(cat, {**now, "name": before["name"], "deleted": before["deleted"]})
                state.undo.pop()
            finally:
                cat.close()
        return {"undone": entry.label, "pending": pending, **undo_info()}

    # ── 날짜이동 ──

    def redate_plan(body: RedateIn):
        shas = resolve(body.sel)
        shift = Shift(**body.shift.model_dump()) if body.shift else None
        conn = read_catalog()
        try:
            return make_plan(conn, state.drives, shas, body.mode, shift, body.day), shift
        except RedateError as e:
            raise HTTPException(400, str(e)) from e
        finally:
            conn.close()

    def start_redate(targets: list[Target], label: str, undo_label: str | None) -> dict:
        """targets대로 옮기는 작업을 시작한다. undo_label이 있으면 끝난 뒤 되돌리기 기록을 남긴다."""

        def work(task, progress, should_stop):
            with state.lock:  # 가져오기·다시 맞추기와 겹치지 않게
                cat = open_catalog()
                try:
                    res = redate_apply(targets, state.drives, cat, progress, should_stop)
                finally:
                    cat.close()
            if undo_label and res.done:
                done_label = undo_label if len(res.done) == len(targets) else f"{undo_label} — 바뀐 것 {len(res.done):,}개"
                state.undo.push(UndoEntry(done_label, "dates", dates=res.done))
            state.save_copies_later()
            return {"label": label, "moved": res.moved, "updated": res.updated, "stopped": res.stopped,
                    "recovered": res.recovered, "errors": [{"name": n, "why": w} for n, w in res.errors],
                    "files": len(targets)}

        def after(_task, _status):
            state.refresh()
            state.start_thumbnails()

        try:
            return runner.start("redate", {"label": label, "files": len(targets)}, work, after).to_dict()
        except TaskBusy as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/api/redate/preview")
    def redate_preview(body: RedateIn):
        plan, _ = redate_plan(body)
        return plan_dict(plan)

    @app.post("/api/tasks/redate")
    def redate_start(body: RedateIn):
        plan, shift = redate_plan(body)
        if plan.bad_range:
            raise HTTPException(400, f"{plan.bad_range:,}개가 1900년 이전이나 미래 날짜가 됩니다. 값을 다시 확인해 주세요")
        if not plan.targets:
            raise HTTPException(400, "바뀌는 사진이 없습니다")
        label = redate_describe(body.mode, len(plan.targets), shift, body.day)
        return start_redate(plan.targets, label, label)

    # ── 내보내기 ──

    def export_plan(body: ExportIn):
        dest = Path((body.dest or "").strip().strip('"'))
        if not str(body.dest or "").strip():
            raise HTTPException(400, "받는 폴더를 고르세요")
        shas = resolve(body.sel)
        reason = forbidden_reason(dest, list(state.drives.values()), source_roots())
        conn = read_catalog()
        try:
            items, offline = collect(conn, shas, state.drives)
        finally:
            conn.close()
        return dest, items, offline, reason

    @app.post("/api/export/check")
    def export_check_route(body: ExportIn):
        dest, items, offline, reason = export_plan(body)
        return {**export_check(items, offline, dest), "error": reason}

    @app.post("/api/tasks/export")
    def export_start(body: ExportIn):
        dest, items, offline, reason = export_plan(body)
        if reason:
            raise HTTPException(400, reason)
        info = export_check(items, offline, dest)
        if not items:
            raise HTTPException(400, "내보낼 수 있는 사진이 없습니다 (보관 드라이브를 연결해 주세요)")
        if not info["enough"]:
            raise HTTPException(400, "받는 폴더의 디스크 공간이 모자랍니다")

        def work(task, progress, should_stop):
            if forbidden_reason(dest, list(state.drives.values()), source_roots()):  # 시작 직전 한 번 더
                raise ImportAbort("받는 폴더를 쓸 수 없습니다")
            result = export_run(items, dest, progress, should_stop)
            return {**result, "offline": dict(offline), "files": len(items)}

        try:
            task = runner.start("export", {"dest": str(dest), "files": len(items)}, work)
        except TaskBusy as e:
            raise HTTPException(409, str(e)) from e
        return task.to_dict()
