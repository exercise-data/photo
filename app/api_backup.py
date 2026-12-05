"""백업·점검 화면 API (Phase 6, PRD F9·F10)와 첫 화면 알림(F9.7·F10.5).

- 백업·점검·되살리기는 뒤에서 도는 작업(tasks.py)으로 실행한다. 한 번에 하나.
- 되살리기는 화면에서 박사님이 목록을 보고 확인 단추를 눌렀을 때만 실행된다.
- 개수·용량은 통합 목록으로 계산하므로 백업 드라이브가 빠져 있어도 보인다.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from app import settings as app_settings
from app.backup import BackupAbort, BackupReport, backup_db_path, run_backup, set_targets
from app.catalog import read_catalog
from app.db import library_path
from app.drives import free_space
from app.tasks import TaskBusy
from app.verify import STATUS_KO, VerifyReport, last_report, restorable, run_restore, run_verify

if TYPE_CHECKING:
    from app.api import AppState
    from app.tasks import TaskRunner

LIST_LIMIT = 500  # 화면에 보내는 문제 목록 최대 개수 (전체는 드라이브의 로그 파일에)


class BackupIn(BaseModel):
    backup_id: str


class TargetsIn(BaseModel):
    all: bool = True  # True = 모든 보관 드라이브 (나중에 등록하는 것 포함)
    storage_ids: list[str] = []


class VerifyIn(BaseModel):
    drive_id: str
    restart: bool = False


class RestoreIn(BaseModel):
    drive_id: str
    paths: list[str]


# ── 결과를 화면용 사전으로 ────────────────────────────────


def backup_dict(r: BackupReport) -> dict:
    return {
        "status": r.status, "backup_label": r.backup_label, "backup_root": str(r.backup_root),
        "copied": r.copied, "copied_bytes": sum(p.copied_bytes for p in r.parts), "free_bytes": r.free_bytes,
        "log_path": str(r.log_path) if r.log_path else None, "excluded": r.excluded, "notes": r.notes,
        "parts": [{
            "label": p.label, "connected": p.connected, "folder": p.folder, "files": p.files, "backed_up": p.backed_up,
            "pending": p.pending_main, "pending_bytes": p.pending_bytes, "copied": p.copied, "copied_bytes": p.copied_bytes,
            "moves": p.moves, "moved": p.moved,
            "only_in_backup": p.only_in_backup[:LIST_LIMIT], "only_in_backup_count": len(p.only_in_backup),
            "errors": [{"path": a, "why": b} for a, b in p.errors[:LIST_LIMIT]], "error_count": len(p.errors),
        } for p in r.parts],
    }


def verify_dict(r: VerifyReport) -> dict:
    return {
        "status": r.status, "drive_label": r.drive_label, "role": r.role, "total": r.total, "ok": r.ok,
        "restored": r.restored, "corrupt": r.count("corrupt"), "missing": r.count("missing"),
        "restorable": len(restorable(r)), "started_at": r.started_at[:19],
        "problems": [{"path": p.path, "status": p.status, "status_ko": STATUS_KO[p.status], "kind": p.kind,
                      "sources": p.sources} for p in r.problems[:LIST_LIMIT]],
        "problem_count": len(r.problems),
        "unregistered": r.unregistered[:200], "unregistered_count": len(r.unregistered),
        "log_path": str(r.log_path) if r.log_path else None,
    }


# ── 알림 (마지막 백업·점검이 오래됨) ─────────────────────


def months_since(iso: str | None, now: datetime | None = None) -> float | None:
    if not iso:
        return None
    try:
        then = datetime.fromisoformat(iso[:19])
    except ValueError:
        return None
    return ((now or datetime.now()) - then).days / 30.44


def reminders(conn: sqlite3.Connection, months: int, now: datetime | None = None) -> list[dict]:
    """첫 화면 알림. 사진이 있는 보관 드라이브가 있을 때만.

    - 백업 드라이브를 마지막으로 백업한 지 주기를 넘음 / 등록만 하고 아직 백업 안 함
    - 보관·백업 드라이브를 마지막으로 점검한 지 주기를 넘음 (점검한 적 없으면 등록일 기준)
    """
    if not conn.execute("SELECT 1 FROM files LIMIT 1").fetchone():
        return []
    drives = [dict(r) for r in conn.execute("SELECT * FROM drives ORDER BY role DESC, seq, label")]
    backups = {r[0]: r[1] for r in conn.execute("SELECT backup_id, last_backup_at FROM backup_info")}
    checks = {r[0]: r[1] for r in conn.execute("SELECT drive_id, last_verified_at FROM verify_info")}
    out = []
    for d in drives:
        if d["role"] == "backup":
            age = months_since(backups.get(d["drive_id"]), now)
            if age is None:
                out.append({"kind": "backup", "drive_id": d["drive_id"], "label": d["label"], "months": None,
                            "text": f"{d['label']}에 아직 백업하지 않았습니다"})
            elif age >= months:
                out.append({"kind": "backup", "drive_id": d["drive_id"], "label": d["label"], "months": int(age),
                            "text": f"{d['label']}에 마지막으로 백업한 지 {int(age)}개월 지났습니다"})
        last = checks.get(d["drive_id"])
        age = months_since(last or d["created_at"], now)
        if age is not None and age >= months:
            text = (f"{d['label']}을(를) 마지막으로 점검한 지 {int(age)}개월 지났습니다" if last
                    else f"{d['label']}을(를) 등록한 뒤 아직 한 번도 점검하지 않았습니다")
            out.append({"kind": "verify", "drive_id": d["drive_id"], "label": d["label"], "months": int(age), "text": text})
    return out


def read_targets(conn: sqlite3.Connection) -> dict[str, list[str] | None]:
    """통합 목록에 적힌 백업 드라이브별 백업 대상 (None = 전체)."""
    try:
        return {r[0]: (json.loads(r[1]) if r[1] else None)
                for r in conn.execute("SELECT backup_id, targets FROM backup_info")}
    except sqlite3.OperationalError:  # 백업 대상 칸이 생기기 전 목록
        return {}


# ── 라우트 ───────────────────────────────────────────────


def _unfinished_verify(root: Path, role: str) -> bool:
    """그 드라이브에 끝나지 않은 점검이 있는지 (드라이브 DB의 표시를 읽기만)."""
    path = library_path(root) if role == "storage" else backup_db_path(root)
    if not path.is_file():
        return False
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            return conn.execute("SELECT 1 FROM meta WHERE key='verify_started_at'").fetchone() is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def add_backup_routes(app: FastAPI, state: AppState, runner: TaskRunner) -> None:
    def start(kind: str, params: dict, work, after=None):
        try:
            task = runner.start(kind, params, work, after)
        except TaskBusy as e:
            raise HTTPException(409, str(e)) from e
        return task.to_dict()

    def after_change(_task, _status) -> None:
        state.refresh()
        state.start_thumbnails()  # 되살린 파일의 썸네일 등

    def connected(drive_id: str, role: str):
        d = state.drives.get(drive_id)
        if d is None or d.role != role:
            raise HTTPException(409, "그 드라이브가 연결되어 있지 않습니다. 연결하면 몇 초 안에 자동으로 알아챕니다")
        return d

    @app.get("/api/backup/overview")
    def backup_overview():
        """백업 드라이브마다: 보관 드라이브별 백업된 개수·남은 개수·용량 (사이드카는 빼고 셈)."""
        conn = read_catalog()
        try:
            drives = [dict(r) for r in conn.execute("SELECT * FROM drives ORDER BY role DESC, seq, label")]
            totals = {r[0]: (r[1], r[2] or 0) for r in conn.execute(
                "SELECT drive_id, COUNT(*), SUM(file_size) FROM files GROUP BY drive_id")}
            last = {r[0]: r[1] for r in conn.execute("SELECT backup_id, last_backup_at FROM backup_info")}
            targets = read_targets(conn)
            backups = []
            for b in (d for d in drives if d["role"] == "backup"):
                done = {r[0]: (r[1], r[2] or 0) for r in conn.execute(
                    "SELECT f.drive_id, COUNT(*), SUM(f.file_size) FROM files f JOIN backups b ON b.backup_id=? "
                    "AND b.storage_id=f.drive_id AND b.rel_path=f.rel_path AND b.sha256=f.sha256 GROUP BY f.drive_id",
                    (b["drive_id"],))}
                info = state.drives.get(b["drive_id"])
                chosen = targets.get(b["drive_id"])
                parts = []
                for s in (d for d in drives if d["role"] == "storage"):
                    n, size = totals.get(s["drive_id"], (0, 0))
                    dn, dsize = done.get(s["drive_id"], (0, 0))
                    parts.append({"drive_id": s["drive_id"], "label": s["label"], "connected": s["drive_id"] in state.drives,
                                  "target": chosen is None or s["drive_id"] in chosen,
                                  "files": n, "backed_up": dn, "pending": n - dn, "pending_bytes": size - dsize})
                todo = [p for p in parts if p["target"]]
                backups.append({
                    "drive_id": b["drive_id"], "label": b["label"], "connected": info is not None,
                    "path": str(info.root) if info else b["last_path"], "free": free_space(info.root) if info else None,
                    "last_backup_at": last.get(b["drive_id"]), "parts": parts, "targets_all": chosen is None,
                    "pending": sum(p["pending"] for p in todo if p["connected"]),
                    "pending_bytes": sum(p["pending_bytes"] for p in todo if p["connected"]),
                    "waiting": sum(p["pending"] for p in todo if not p["connected"]),
                })
        finally:
            conn.close()
        return {"backups": backups, "has_storage": any(d["role"] == "storage" for d in drives)}

    @app.post("/api/tasks/backup")
    def task_backup(body: BackupIn):
        connected(body.backup_id, "backup")

        def work(task, progress, should_stop):
            with state.lock:  # 백업하는 동안 통합 목록·드라이브 사본은 백업만 쓴다
                report = run_backup(body.backup_id, progress=lambda *a: progress("backup", *a),
                                    should_stop=should_stop, extra_paths=state.extra_paths)
            return backup_dict(report)

        return start("backup", body.model_dump(), work, after_change)

    @app.post("/api/backup/{backup_id}/targets")
    def backup_targets(backup_id: str, body: TargetsIn):
        """백업 대상 보관 드라이브 정하기 (PRD F9.1). 백업 드라이브가 연결되어 있어야 한다 (그 드라이브에 기록)."""
        connected(backup_id, "backup")
        if runner.running:
            raise HTTPException(409, "다른 작업이 진행 중입니다. 끝난 뒤에 바꾸세요")
        with state.lock:
            try:
                got = set_targets(backup_id, None if body.all else body.storage_ids, state.extra_paths)
            except BackupAbort as e:
                raise HTTPException(400, str(e)) from e
        state.refresh()
        return {"targets": got}

    @app.get("/api/verify/overview")
    def verify_overview():
        conn = read_catalog()
        try:
            drives = [dict(r) for r in conn.execute("SELECT * FROM drives ORDER BY role DESC, seq, label")]
            files = dict(conn.execute("SELECT drive_id, COUNT(*) FROM files GROUP BY drive_id").fetchall())
            copies = dict(conn.execute("SELECT backup_id, COUNT(*) FROM backups GROUP BY backup_id").fetchall())
            checks = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT * FROM verify_info")}
        finally:
            conn.close()
        out = []
        for d in drives:
            info = state.drives.get(d["drive_id"])
            at, summary = checks.get(d["drive_id"], (None, None))
            out.append({"drive_id": d["drive_id"], "label": d["label"], "role": d["role"], "connected": info is not None,
                        "files": files.get(d["drive_id"], 0) if d["role"] == "storage" else copies.get(d["drive_id"], 0),
                        "last_verified_at": at, "summary": summary,
                        "unfinished": bool(info) and _unfinished_verify(info.root, d["role"])})
        return {"drives": out}

    @app.post("/api/tasks/verify")
    def task_verify(body: VerifyIn):
        d = state.drives.get(body.drive_id)
        if d is None:
            raise HTTPException(409, "그 드라이브가 연결되어 있지 않습니다")

        def work(task, progress, should_stop):
            with state.lock:
                report = run_verify(body.drive_id, restart=body.restart, progress=lambda *a: progress("verify", *a),
                                    should_stop=should_stop, extra_paths=state.extra_paths)
            return verify_dict(report)

        return start("verify", {**body.model_dump(), "label": d.label}, work, after_change)

    @app.get("/api/verify/{drive_id}/report")
    def verify_report(drive_id: str):
        if drive_id not in state.drives:
            raise HTTPException(409, "그 드라이브가 연결되어 있지 않습니다")
        if runner.running:
            raise HTTPException(409, "다른 작업이 진행 중입니다. 끝난 뒤에 다시 보세요")
        return verify_dict(last_report(drive_id, state.extra_paths))

    @app.post("/api/tasks/restore")
    def task_restore(body: RestoreIn):
        d = state.drives.get(body.drive_id)
        if d is None:
            raise HTTPException(409, "되살릴 드라이브가 연결되어 있지 않습니다")
        if not body.paths:
            raise HTTPException(400, "되살릴 파일을 고르세요")

        def work(task, progress, should_stop):
            with state.lock:
                res = run_restore(body.drive_id, body.paths, state.extra_paths, should_stop=should_stop,
                                  progress=lambda *a: progress("restore", *a))
            return {"drive_label": d.label, "restored": res.restored, "quarantined": res.quarantined,
                    "failed": [{"path": a, "why": b} for a, b in res.failed]}

        return start("restore", {"drive_id": body.drive_id, "label": d.label, "count": len(body.paths)}, work, after_change)


def status_reminders() -> list[dict]:
    """/api/status 에 붙이는 알림 목록."""
    conn = read_catalog()
    try:
        return reminders(conn, app_settings.load().reminder_months)
    finally:
        conn.close()
