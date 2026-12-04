"""화면에서 하는 관리 기능 API (Phase 5): 드라이브 등록·관리, 폴더 고르기, 가져오기·미리보기·기종 조사 작업, 설정.

되돌리기 어려운 일(드라이브 등록 = 드라이브에 .photoarchive 만들기, 가져오기 = 복사)은
화면에서 박사님이 확인 버튼을 누를 때만 실행된다. 경고가 있는 등록은 경고를 확인했다는 표시가 있어야 한다.
"""

from __future__ import annotations

import os
import shutil
import threading
import zoneinfo
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from app import __version__
from app import settings as app_settings
from app.catalog import connect, read_catalog
from app.config import app_data_dir, find_tool
from app.drives import (
    ROLE_KO,
    ROLES,
    DriveError,
    check_registration,
    drive_roots,
    label_problem,
    paths_overlap,
    read_drive,
    register_drive,
    rename_drive,
    volume_info,
)
from app.importer import ImportAbort, discard_job, list_unfinished, plan_sources, resume_import, start_import
from app.listing import UNBACKED_SQL
from app.scanner import analyze_folder
from app.survey import build_survey
from app.tasks import TaskBusy, paths_from, report_dict, survey_dict

if TYPE_CHECKING:
    from app.api import AppState
    from app.tasks import TaskRunner


# ── 요청 본문 ───────────────────────────────────────────


class PathIn(BaseModel):
    path: str
    role: str = "storage"


class RegisterIn(BaseModel):
    path: str
    role: str = "storage"
    label: str
    accept_warnings: bool = False
    activate: bool = False


class LabelIn(BaseModel):
    label: str


class SourcesIn(BaseModel):
    sources: list[str]
    label: str | None = None
    shift_minutes: int = 0
    preview_id: int | None = None


class JobIn(BaseModel):
    job_id: int | None = None


class PickIn(BaseModel):
    title: str = "폴더 선택"


# ── Windows 폴더 선택 창 (테스트에서 바꿔 끼운다) ───────────

_pick_lock = threading.Lock()


def pick_folder(title: str) -> str | None:
    """Windows 폴더 선택 창을 띄워 고른 경로를 돌려준다. 취소하면 None."""
    import tkinter
    from tkinter import filedialog

    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)  # 브라우저 창 앞에 뜨도록
    try:
        chosen = filedialog.askdirectory(parent=root, title=title, mustexist=True)
    finally:
        root.destroy()
    return str(Path(chosen)) if chosen else None


def _clean_path(text: str) -> Path:
    text = (text or "").strip().strip('"')
    if not text:
        raise HTTPException(400, "경로를 입력하세요")
    return Path(text)


def _usage(path: Path) -> dict:
    try:
        u = shutil.disk_usage(path)
        return {"total": u.total, "free": u.free}
    except OSError:
        return {"total": None, "free": None}


def _labels(exclude_id: str | None = None) -> list[str]:
    conn = read_catalog()
    try:
        return [r["label"] for r in conn.execute("SELECT drive_id, label FROM drives") if r["drive_id"] != exclude_id]
    finally:
        conn.close()


def _suggest_label(role: str) -> str:
    taken = {t.lower() for t in _labels()}
    n = 1
    while f"{ROLE_KO[role]}{n}".lower() in taken:
        n += 1
    return f"{ROLE_KO[role]}{n}"


def add_manage_routes(app: FastAPI, state: AppState, runner: TaskRunner) -> None:
    def not_busy() -> None:
        if runner.running:
            raise HTTPException(409, "가져오기 등 다른 작업이 진행 중입니다. 끝난 뒤에 다시 시도하세요")

    # ── 설정 ──

    @app.get("/api/settings")
    def get_settings():
        return {**asdict(app_settings.load()), "timezones": sorted(zoneinfo.available_timezones()),
                "app_data": str(app_data_dir()), "version": __version__,
                "tools": {name: str(p) if (p := find_tool(name)) else None for name in ("exiftool", "ffmpeg", "ffprobe")}}

    @app.post("/api/settings")
    def save_settings(body: dict):
        try:
            s = app_settings.validate(body)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        app_settings.save(s)
        return asdict(s)

    # ── 드라이브 ──

    @app.get("/api/volumes")
    def volumes():
        """지금 연결된 드라이브(C:, D:, E: …) — 등록할 위치를 고르기 쉽게."""
        system = Path(os.environ.get("SystemDrive", "C:") + "\\")
        out = []
        for root in drive_roots():
            usage = _usage(root)
            if usage["total"] is None:  # 카드가 없는 카드 리더 등
                continue
            name, fs = volume_info(root)
            info = read_drive(root)
            out.append({
                "path": str(root), "name": name, "filesystem": fs, **usage, "system": root == system,
                "registered": info.label if info else None, "dcim": (root / "DCIM").is_dir(),
            })
        return {"volumes": out}

    @app.get("/api/drives")
    def drives():
        conn = read_catalog()
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM drives ORDER BY role DESC, seq, label")]
            counts = dict(conn.execute("SELECT drive_id, COUNT(*) FROM files GROUP BY drive_id").fetchall())
            active = conn.execute("SELECT value FROM meta WHERE key='active_drive_id'").fetchone()
            # 마지막 백업·점검 (PRD F8.4). 보관 드라이브는 '백업 안 된 사진 수'가 더 쓸모 있어 그것을 보인다
            last_backup = dict(conn.execute("SELECT backup_id, last_backup_at FROM backup_info").fetchall())
            checks = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT drive_id, last_verified_at, summary FROM verify_info")}
            unbacked = dict(conn.execute(f"SELECT drive_id, COUNT(*) FROM files WHERE {UNBACKED_SQL} GROUP BY drive_id").fetchall())
            copies = dict(conn.execute("SELECT backup_id, COUNT(*) FROM backups WHERE kind='main' GROUP BY backup_id").fetchall())
        finally:
            conn.close()
        has_backup = any(r["role"] == "backup" for r in rows)
        out = []
        for r in rows:
            d = state.drives.get(r["drive_id"])
            usage = _usage(d.root) if d else {"total": None, "free": None}
            out.append({
                "drive_id": r["drive_id"], "label": r["label"], "role": r["role"], "seq": r["seq"],
                "created_at": r["created_at"], "connected": d is not None,
                "path": str(d.root) if d else r["last_path"], "last_seen_at": r["last_seen_at"],
                "files": counts.get(r["drive_id"], 0), "active": active is not None and r["drive_id"] == active[0],
                "filesystem": volume_info(d.root)[1] if d else None, **usage,
                "last_verified_at": checks.get(r["drive_id"], (None, None))[0],
                "verify_summary": checks.get(r["drive_id"], (None, None))[1],
                "last_backup_at": last_backup.get(r["drive_id"]) if r["role"] == "backup" else None,
                "backup_copies": copies.get(r["drive_id"], 0) if r["role"] == "backup" else None,
                "unbacked": (unbacked.get(r["drive_id"], 0) if has_backup else None) if r["role"] == "storage" else None,
            })
        s = app_settings.load()
        return {"drives": out, "low_space_bytes": s.low_space_bytes}

    @app.post("/api/drives/check")
    def drive_check(body: PathIn):
        """등록 전 검사: 막는 이유(errors), 확인이 필요한 경고(warnings), 추천 이름."""
        if body.role not in ROLES:
            raise HTTPException(400, "역할은 보관(storage) 또는 백업(backup)입니다")
        path = _clean_path(body.path)
        check = check_registration(path, body.role)
        fs = volume_info(path)[1] if path.is_dir() else None
        return {"path": str(path), "errors": check.errors, "warnings": check.warnings, "filesystem": fs,
                "suggested_label": _suggest_label(body.role), **(_usage(path) if path.is_dir() else {})}

    @app.post("/api/drives/register")
    def drive_register(body: RegisterIn):
        not_busy()
        path = _clean_path(body.path)
        problem = label_problem(body.label, _labels())
        if problem:
            raise HTTPException(400, problem)
        with state.lock:
            conn = read_catalog()
            try:
                seq = 1 + max((r[0] for r in conn.execute("SELECT seq FROM drives WHERE role=?", (body.role,))
                               if r[0] is not None), default=0)
            finally:
                conn.close()
            try:
                info = register_drive(path, body.role, body.label.strip(), seq=seq, accept_warnings=body.accept_warnings)
            except DriveError as e:
                raise HTTPException(400, str(e)) from e
            session = connect(extra_paths=[path])
            try:
                if body.role == "storage" and (body.activate or session.catalog.active_drive_id() is None):
                    session.catalog.set_active(info.drive_id)
                session.save_copies()
                active = session.catalog.active_drive_id() == info.drive_id
            finally:
                session.catalog.close()
            state.refresh_locked()
        return {"drive_id": info.drive_id, "label": info.label, "role": info.role, "active": active}

    @app.post("/api/drives/{drive_id}/activate")
    def drive_activate(drive_id: str):
        not_busy()
        with state.lock:
            session = connect()
            try:
                row = next((d for d in session.catalog.list_drives() if d["drive_id"] == drive_id), None)
                if row is None or row["role"] != "storage":
                    raise HTTPException(404, "보관 드라이브를 찾을 수 없습니다")
                session.catalog.set_active(drive_id)
                session.save_copies()
            finally:
                session.catalog.close()
            state.refresh_locked()
        return {"active": drive_id}

    @app.post("/api/drives/{drive_id}/rename")
    def drive_rename(drive_id: str, body: LabelIn):
        not_busy()
        drive = state.drives.get(drive_id)
        if drive is None:
            raise HTTPException(409, "이름을 바꾸려면 그 드라이브를 연결해 주세요 (드라이브 안의 신분증도 함께 바꿉니다)")
        problem = label_problem(body.label, _labels(exclude_id=drive_id))
        if problem:
            raise HTTPException(400, problem)
        with state.lock:
            rename_drive(drive.root, body.label)
            state.refresh_locked()
        return {"drive_id": drive_id, "label": body.label.strip()}

    # ── 폴더 고르기 ──

    @app.post("/api/pick-folder")
    def pick(body: PickIn):
        if not _pick_lock.acquire(blocking=False):
            raise HTTPException(409, "폴더 선택 창이 이미 열려 있습니다 (작업 표시줄을 확인하세요)")
        try:
            return {"path": pick_folder(body.title)}
        finally:
            _pick_lock.release()

    # ── 작업 (미리보기·가져오기·이어하기·기종 조사) ──

    def check_sources(sources: list[Path]) -> None:
        for src in sources:
            if not src.is_dir():
                raise ImportAbort(f"원본 폴더가 없습니다: {src}")
            for d in state.drives.values():
                if paths_overlap(src, d.root):
                    raise ImportAbort(f"원본 폴더와 {d.label}({d.root})가 겹칩니다. 서로 다른 위치여야 합니다")

    def after_import(_task, _status) -> None:
        state.refresh()
        state.start_thumbnails()

    def start(kind: str, params: dict, work, after=None):
        try:
            task = runner.start(kind, params, work, after)
        except TaskBusy as e:
            raise HTTPException(409, str(e)) from e
        return task.to_dict()

    @app.get("/api/task")
    def task():
        return {"task": runner.task.to_dict() if runner.task else None}

    @app.post("/api/tasks/survey")
    def task_survey(body: SourcesIn):
        def work(task, progress, _should_stop):
            sources = paths_from(body.sources)
            check_sources(sources)
            tz = app_settings.load().timezone
            scans, analyzed = [], []
            for src in sources:
                scan, items = analyze_folder(src, tz, progress=lambda d, t, _s=src: progress("analyze", d, t, _s.name))
                scans.append(scan)
                analyzed += items
            return survey_dict(scans, build_survey(analyzed, tz))

        return start("survey", body.model_dump(), work)

    @app.post("/api/tasks/preview")
    def task_preview(body: SourcesIn):
        def work(task, progress, _should_stop):
            sources = paths_from(body.sources)
            check_sources(sources)
            plan = plan_sources(sources, app_settings.load().timezone, progress, body.shift_minutes)
            report = start_import(sources, body.label, dry_run=True, extra_paths=state.extra_paths,
                                  progress=progress, planned=plan)
            task.plan = plan
            return report_dict(report)

        return start("preview", body.model_dump(), work)

    @app.post("/api/tasks/import")
    def task_import(body: SourcesIn):
        not_busy()
        prev = runner.task
        params = body.model_dump()
        same = {k: params[k] for k in ("sources", "label", "shift_minutes")}
        planned = None
        if (body.preview_id is not None and prev is not None and prev.id == body.preview_id
                and prev.kind == "preview" and prev.status == "done"
                and {k: prev.params[k] for k in same} == same):
            planned = prev.plan  # 미리보기에서 읽은 파일 정보를 그대로 사용 (다시 읽지 않음)

        def work(task, progress, should_stop):
            sources = paths_from(body.sources)
            with state.lock:  # 가져오는 동안 통합 목록·드라이브 사본은 가져오기만 쓴다
                report = start_import(sources, body.label, False, state.extra_paths, app_settings.load().timezone,
                                      progress, should_stop, body.shift_minutes, planned)
            return report_dict(report)

        return start("import", params, work, after_import)

    @app.post("/api/tasks/resume")
    def task_resume(body: JobIn):
        def work(task, progress, should_stop):
            with state.lock:
                report = resume_import(body.job_id, state.extra_paths, progress, should_stop)
            return report_dict(report)

        return start("resume", body.model_dump(), work, after_import)

    @app.post("/api/task/pause")
    def task_pause():
        runner.pause()
        return {"ok": True}

    @app.post("/api/task/continue")
    def task_continue():
        runner.resume()
        return {"ok": True}

    @app.post("/api/task/cancel")
    def task_cancel():
        runner.cancel()
        return {"ok": True}

    @app.get("/api/jobs/unfinished")
    def jobs_unfinished():
        """끝나지 않은 가져오기 작업. 지금 이 프로그램에서 돌고 있는 작업이 있으면 빈 목록."""
        if runner.running and runner.task.kind in ("import", "resume"):
            return {"jobs": []}
        return {"jobs": list_unfinished()}

    @app.post("/api/jobs/{job_id}/discard")
    def jobs_discard(job_id: int):
        not_busy()
        try:
            discard_job(job_id)
        except ImportAbort as e:
            raise HTTPException(404, str(e)) from e
        return {"ok": True}
