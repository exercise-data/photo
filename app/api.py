"""로컬 웹 서버: 통합 타임라인 화면과 그 화면이 쓰는 API (PRD F7, F8.1).

- 127.0.0.1에만 열린다 → 이 PC에서만 접속 가능 (같은 와이파이의 다른 기기·인터넷에서는 불가).
- 다른 웹사이트가 이 서버를 몰래 부르지 못하게: 주소(Host) 검사 + 버튼 동작(POST)은 전용 머리글이 있어야 실행.
- 보관된 파일은 읽기만 한다. 브라우저가 못 여는 사진(HEIC·RAW·TIFF)의 크게 보기용 그림은 PC 캐시에 만든다.
- 목록은 통합 목록(catalog.db) 기준이라 연결되지 않은 보관 드라이브의 사진도 보인다 (PC 썸네일 캐시).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import __version__
from app.api_backup import add_backup_routes, status_reminders
from app.api_classify import add_classify_routes
from app.api_manage import add_manage_routes
from app.catalog import Catalog, connect, pc_catalog_path, read_catalog
from app.config import app_data_dir, find_tool
from app.classify import UndoStack, live_tags, split_tags
from app.drive_writer import DriveWriter
from app.drives import DriveInfo, find_drives, unresponsive_roots
from app.listing import ListFilter, page
from app.db import get_job, open_jobs
from app.tasks import Task, TaskRunner
from app.thumbnails import ThumbnailError, ThumbnailMaker, drive_thumb_path, generate_for_drive, pc_thumb_path

STATIC_DIR = Path(__file__).resolve().parent / "static"
VIEW_LONG_SIDE = 1600  # 브라우저가 못 여는 사진을 크게 볼 때 변환 크기
POST_HEADER = "X-PhotoArchive"  # 화면(app.js)만 붙이는 머리글. 다른 사이트는 붙일 수 없다(브라우저가 막음)
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
COPY_DELAY = 20  # 분류를 바꾼 뒤 드라이브의 통합 목록 사본을 새로 저장하기까지 기다리는 초 (잇단 변경을 한 번에)

# 브라우저가 그대로 보여주는 형식 (그 밖의 사진은 변환, 동영상은 기본 플레이어로)
BROWSER_IMAGE = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
                 ".webp": "image/webp", ".bmp": "image/bmp"}
BROWSER_VIDEO = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".3gp": "video/mp4"}
OTHER_MEDIA = {".mts": "video/mp2t", ".m2ts": "video/mp2t", ".avi": "video/x-msvideo", ".mkv": "video/x-matroska",
               ".wmv": "video/x-ms-wmv", ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".skm": "video/3gpp", ".k3g": "video/3gpp"}

ITEM_COLUMNS = "sha256, drive_id, taken_at, media_type, date_source, duration_sec, category, tags"


# ── 탐색기·기본 프로그램 열기 (테스트에서 바꿔 끼운다) ────────


def open_in_explorer(path: Path) -> None:
    subprocess.Popen(["explorer", "/select,", str(path)])


def open_default(path: Path) -> None:
    os.startfile(path)  # type: ignore[attr-defined]  (Windows 전용)


# ── 프로그램 상태 ───────────────────────────────────────


class AppState:
    """연결된 드라이브 목록과 뒤에서 도는 썸네일 작업 상태."""

    def __init__(self, extra_paths: list[Path] | tuple = ()):
        self.extra_paths = [Path(p) for p in extra_paths]
        # 통합 목록·드라이브 사본 쓰기는 한 번에 하나만. 가져오기 작업은 끝날 때까지 이 잠금을 쥐고 있다.
        self.lock = threading.Lock()
        self.convert_lock = threading.Lock()
        self.drives: dict[str, DriveInfo] = {}
        self.known_paths: list[Path] = []
        self.version = 0  # 목록이 바뀔 때마다 1씩 → 화면이 다시 불러온다
        self.thumbs = {"running": False, "drive": None, "done": 0, "total": 0, "failed": 0}
        self.stop = threading.Event()
        self._thumb_lock = threading.Lock()
        self._thumb_running = False
        self._thumb_again = False
        self.undo = UndoStack()  # 분류 되돌리기 기록 (프로그램을 끄면 비워짐)
        self.writer = DriveWriter(lambda: self.drives)  # 보관 드라이브에 분류를 뒤에서 적는 일꾼
        self._copies_timer: threading.Timer | None = None
        self._copies_lock = threading.Lock()
        self.copies_dirty = False

    # 분류를 바꾸면 연결된 드라이브의 통합 목록 사본도 새로 저장한다 (잠시 모았다가 한 번에)
    def save_copies_later(self, delay: float = COPY_DELAY) -> None:
        with self._copies_lock:
            self.copies_dirty = True
            if self._copies_timer is not None:
                self._copies_timer.cancel()
            self._copies_timer = threading.Timer(delay, self.save_copies_now)
            self._copies_timer.daemon = True
            self._copies_timer.start()

    def save_copies_now(self, wait: float = 0) -> bool:
        """다른 작업(가져오기 등)이 통합 목록을 쓰는 중이면 나중에 다시 (가져오기가 끝날 때도 사본을 저장한다)."""
        if not self.copies_dirty:
            return True
        got = self.lock.acquire(timeout=wait) if wait else self.lock.acquire(blocking=False)
        if not got:
            self.save_copies_later()
            return False
        try:
            self.copies_dirty = False
            cat = Catalog(pc_catalog_path())
            try:
                for d in list(self.drives.values()):
                    try:
                        cat.save_copy(d.root)
                    except (OSError, sqlite3.Error):
                        pass  # 그 사이 뺀 드라이브: 다음 연결 때 저장
            finally:
                cat.close()
        finally:
            self.lock.release()
        return True

    # 드라이브 찾기 + 통합 목록 맞추기 (연결된 드라이브에 사본 저장)
    def refresh(self, blocking: bool = True) -> bool:
        """blocking=False면 다른 작업이 통합 목록을 쓰는 중일 때 기다리지 않고 False."""
        if not self.lock.acquire(blocking=blocking):
            return False
        try:
            self.refresh_locked()
        finally:
            self.lock.release()
        return True

    def refresh_locked(self) -> None:
        """이미 self.lock을 쥔 상태에서 부른다."""
        session = connect(self.extra_paths)
        try:
            self.drives = {d.drive_id: d for d in session.drives}
            self.known_paths = session.catalog.known_paths()
        finally:
            session.catalog.close()
        self.version += 1

    def check_drives(self) -> bool:
        """드라이브를 꽂거나 뺐는지 가볍게 확인하고, 바뀌었으면 목록을 다시 맞춘다. 가져오기 중에는 건너뜀."""
        if self.lock.locked():
            return False
        now = {d.drive_id for d in find_drives([*self.known_paths, *self.extra_paths])}
        if now == set(self.drives) or not self.refresh(blocking=False):
            return False
        self.start_thumbnails()
        return True

    def storage_drives(self) -> list[DriveInfo]:
        return [d for d in self.drives.values() if d.role == "storage"]

    # 썸네일 만들기 (뒤에서, PRD F6.4). 도는 중에 다시 요청되면(새로 가져옴 등) 한 번 더 돈다.
    def start_thumbnails(self) -> None:
        with self._thumb_lock:
            if self._thumb_running:
                self._thumb_again = True
                return
            self._thumb_running = True
        threading.Thread(target=self._thumb_loop, name="thumbnails", daemon=True).start()

    def _thumb_loop(self) -> None:
        while True:
            self.run_thumbnails()
            with self._thumb_lock:
                if self._thumb_again and not self.stop.is_set():
                    self._thumb_again = False
                    continue
                self._thumb_running = False
                return

    def wait_thumbnails(self, timeout: float = 60) -> None:
        """(테스트용) 썸네일 작업이 끝날 때까지 기다린다."""
        end = time.time() + timeout
        while self._thumb_running and time.time() < end:
            time.sleep(0.05)

    def run_thumbnails(self) -> None:
        """연결된 보관 드라이브를 한 바퀴 돌며 아직 없는 썸네일을 만든다."""
        changed = False
        self.thumbs["failed"] = 0
        try:
            for drive in self.storage_drives():
                if self.stop.is_set():
                    break
                self.thumbs.update(running=True, drive=drive.label, done=0, total=0)

                def progress(done: int, total: int, _name: str) -> None:
                    self.thumbs.update(done=done, total=total)

                report = generate_for_drive(drive, progress=progress, should_stop=self.stop.is_set)
                self.thumbs["failed"] += len(report.failed)
                changed = changed or report.made > 0
            if changed and not self.stop.is_set():
                self.refresh()  # 동영상 길이·해상도가 보충됐을 수 있으므로 통합 목록 다시 맞추기
        except Exception:  # 드라이브를 갑자기 뺀 경우 등: 다음 연결 때 이어서 만든다
            traceback.print_exc()
        finally:
            self.thumbs["running"] = False


# ── 통합 목록 읽기 ───────────────────────────────────────


def _check_sha(sha: str) -> str:
    if not SHA_RE.match(sha):
        raise HTTPException(404, "잘못된 항목 번호")
    return sha


# ── 다시 연결 알림 ──────────────────────────────────────

# 드라이브가 빠져 멈춘 작업의 결과 상태 (가져오기·백업·점검)
DRIVE_LOST = ("storage_missing", "source_missing", "backup_missing", "drive_missing")
RESUME_KO = {
    "import": "멈췄던 가져오기를 [이어하기]로 남은 것부터 이어서 할 수 있습니다",
    "resume": "멈췄던 가져오기를 [이어하기]로 남은 것부터 이어서 할 수 있습니다",
    "backup": "백업을 다시 시작하면 남은 것만 복사합니다",
    "verify": "점검을 다시 시작하면 멈춘 곳부터 이어서 합니다",
}


def _source_roots(job_id) -> list[str]:
    if not job_id:
        return []
    jobs = open_jobs(app_data_dir())
    try:
        job = get_job(jobs, job_id)
        return json.loads(job["source_roots"]) if job else []
    finally:
        jobs.close()


def reconnect_hint(task: Task | None, running: bool, drives: dict[str, DriveInfo]) -> dict | None:
    """드라이브가 빠져 멈춘 작업이 있고, 그 뒤에 빠졌던 드라이브(또는 원본 폴더)가 다시 보이면 알림.

    자동으로 이어하지는 않는다 (연결이 불안정할 때 저절로 이어지면 오히려 위험). 다음 작업을 시작하면 사라진다.
    """
    if task is None or running or task.drives_at_end is None or not isinstance(task.result, dict):
        return None
    status = task.result.get("status")
    if status not in DRIVE_LOST or task.kind not in RESUME_KO:
        return None
    back = [d.label for i, d in drives.items() if i not in task.drives_at_end]
    if status == "source_missing":
        roots = _source_roots(task.result.get("job_id"))
        if roots and all(Path(r).is_dir() for r in roots):
            back.append("원본 폴더")
    if not back:
        return None
    return {"task_id": task.id, "kind": task.kind, "job_id": task.result.get("job_id"), "labels": back,
            "text": f"{', '.join(back)}이(가) 다시 연결되었습니다. {RESUME_KO[task.kind]}"}


# ── 앱 ──────────────────────────────────────────────────


def create_app(extra_paths: list[Path] | tuple = (), background: bool = True) -> FastAPI:
    """background=False(테스트)면 시작할 때 썸네일 작업을 돌리지 않는다."""
    state = AppState(extra_paths)
    runner = TaskRunner()

    def remember_drives(_task: Task) -> None:  # 작업이 끝날 때 연결돼 있던 드라이브 → 나중에 '다시 연결됨' 알림
        state.check_drives()
        _task.drives_at_end = set(state.drives)

    runner.on_finish = remember_drives

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        state.refresh()
        if background:
            state.start_thumbnails()
        yield
        state.stop.set()
        if state._copies_timer is not None:
            state._copies_timer.cancel()
        state.writer.close(timeout=20)  # 드라이브에 아직 못 적은 분류를 마저 적고 닫기
        state.save_copies_now(wait=5)  # 아직 저장 못 한 분류 변경을 드라이브 사본에도
        runner.cancel()  # 가져오기 중이면 파일 사이에서 안전하게 멈춤 (이어하기 가능)
        if runner.thread is not None:
            runner.thread.join(timeout=30)  # 지금 복사 중인 파일까지 마무리할 시간

    app = FastAPI(title="PhotoArchive", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.photo = state
    app.state.runner = runner
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def post_guard(request: Request, call_next):
        if request.method == "POST" and request.headers.get(POST_HEADER) != "1":
            return JSONResponse({"detail": "허용되지 않은 요청"}, status_code=403)
        return await call_next(request)

    def locate(sha: str) -> dict:
        """sha256으로 항목을 찾는다. 같은 파일이 여러 드라이브에 있으면 연결된 쪽을 쓴다."""
        conn = read_catalog()
        try:
            rows = conn.execute(
                "SELECT f.*, COALESCE(d.label, substr(f.drive_id, 1, 8)) AS drive_label "
                "FROM files f LEFT JOIN drives d ON d.drive_id = f.drive_id WHERE f.sha256 = ?",
                (_check_sha(sha),),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            raise HTTPException(404, "통합 목록에 없는 항목")
        rows = sorted(rows, key=lambda r: r["drive_id"] not in state.drives)
        item = dict(rows[0])
        drive = state.drives.get(item["drive_id"])
        item["connected"] = drive is not None
        item["path"] = drive.root / item["rel_path"] if drive else None
        return item

    def need_file(item: dict) -> Path:
        if item["path"] is None:
            raise HTTPException(409, f"{item['drive_label']} 드라이브가 연결되어 있지 않습니다. {item['drive_label']} 드라이브를 연결해 주세요.")
        if not item["path"].is_file():
            raise HTTPException(410, "보관 드라이브에서 파일을 찾을 수 없습니다 (점검이 필요합니다)")
        return item["path"]

    # ── 목록 ──

    @app.get("/api/days")
    def days(order: str = Query("asc", pattern="^(asc|desc)$"), type: str | None = None, review: bool = False,
             drive: str | None = None, cat: str | None = None, tags: str | None = None, unbacked: bool = False):
        """날짜별 개수 (화면 배치·연/월 탐색 막대용). 날짜를 모르는 항목은 day=null로 맨 끝."""
        where, args = ListFilter.parse(type, review, drive, cat, tags, unbacked).where()
        direction = "DESC" if order == "desc" else ""
        conn = read_catalog()
        try:
            rows = conn.execute(
                f"SELECT substr(taken_at, 1, 10) AS day, COUNT(*) AS n FROM files{where} "
                f"GROUP BY day ORDER BY day IS NULL, day {direction}",
                args,
            ).fetchall()
        finally:
            conn.close()
        return {"days": [{"day": r["day"], "n": r["n"]} for r in rows], "total": sum(r["n"] for r in rows),
                "version": state.version}

    @app.get("/api/items")
    def items(offset: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=1000),
              order: str = Query("asc", pattern="^(asc|desc)$"), type: str | None = None, review: bool = False,
              drive: str | None = None, cat: str | None = None, tags: str | None = None, unbacked: bool = False):
        conn = read_catalog()
        try:
            rows = page(conn, ListFilter.parse(type, review, drive, cat, tags, unbacked), order, offset, limit, ITEM_COLUMNS)
            alive = set(live_tags(conn))
        finally:
            conn.close()
        return {"offset": offset, "items": [
            {"id": r["sha256"], "drive_id": r["drive_id"], "taken_at": r["taken_at"], "media_type": r["media_type"],
             "date_source": r["date_source"], "duration_sec": r["duration_sec"], "category": r["category"],
             "tags": [t for t in split_tags(r["tags"]) if t in alive]} for r in rows
        ]}

    @app.get("/api/item/{sha}")
    def item(sha: str):
        it = locate(sha)
        ext = Path(it["rel_path"]).suffix.lower()
        conn = read_catalog()
        try:
            tags = live_tags(conn)
            backups = [{"label": r[0], "at": r[1]} for r in conn.execute(
                "SELECT COALESCE(d.label, substr(b.backup_id, 1, 8)), b.backed_at FROM backups b "
                "LEFT JOIN drives d ON d.drive_id = b.backup_id "
                "WHERE b.storage_id=? AND b.rel_path=? AND b.sha256=? ORDER BY d.seq, d.label",
                (it["drive_id"], it["rel_path"], it["sha256"]))]
        finally:
            conn.close()
        return {
            "backups": backups,
            "category": it["category"],
            "tags": [{"id": t, "name": tags[t]["name"], "parent": tags[t]["parent"]}
                     for t in split_tags(it["tags"]) if t in tags],
            "id": it["sha256"], "taken_at": it["taken_at"], "media_type": it["media_type"],
            "date_source": it["date_source"], "date_notes": it["date_notes"], "original_name": it["original_name"],
            "camera": " ".join(x for x in (it["camera_make"], it["camera_model"]) if x) or None,
            "width": it["width"], "height": it["height"], "duration_sec": it["duration_sec"], "file_size": it["file_size"],
            "drive_id": it["drive_id"], "drive_label": it["drive_label"], "connected": it["connected"],
            "rel_path": it["rel_path"], "playable": ext in BROWSER_VIDEO,
        }

    @app.get("/api/status")
    def status():
        """드라이브 연결 상태(꽂거나 빼면 자동 반영), 썸네일 작업 진행, 외부 도구 설치 여부."""
        state.check_drives()
        conn = read_catalog()
        try:
            drives = [dict(r) for r in conn.execute("SELECT * FROM drives ORDER BY role DESC, seq, label")]
            counts = dict(conn.execute("SELECT drive_id, COUNT(*) FROM files GROUP BY drive_id").fetchall())
            active = conn.execute("SELECT value FROM meta WHERE key='active_drive_id'").fetchone()
        finally:
            conn.close()
        stuck = set(unresponsive_roots())  # 응답 없는 드라이브: 마지막 위치가 그 루트인 등록 드라이브로 표시
        return {
            "version": state.version,
            "drives": [{"drive_id": d["drive_id"], "label": d["label"], "role": d["role"],
                        "connected": d["drive_id"] in state.drives, "files": counts.get(d["drive_id"], 0),
                        "active": active is not None and d["drive_id"] == active[0],
                        "unresponsive": d["drive_id"] not in state.drives and bool(d["last_path"])
                        and os.path.normcase(str(d["last_path"])) in stuck} for d in drives],
            "unresponsive": sorted(stuck),
            "thumbs": dict(state.thumbs),
            "tools": {name: find_tool(name) is not None for name in ("exiftool", "ffmpeg")},
            "task": runner.task.to_dict() if runner.task else None,
            "undo": (u.label if (u := state.undo.peek()) else None),
            "reminders": status_reminders(),  # 마지막 백업·점검이 오래된 드라이브 (Phase 6)
            "reconnect": reconnect_hint(runner.task, runner.running, state.drives),  # 빠졌던 드라이브가 다시 보임
        }

    @app.post("/api/refresh")
    def refresh():
        if not state.refresh(blocking=False):
            raise HTTPException(409, "가져오기 등 다른 작업 중입니다. 끝난 뒤에 다시 찾습니다")
        state.start_thumbnails()
        return {"version": state.version}

    # ── 그림·동영상 ──

    @app.get("/thumb/{sha}")
    def thumb(sha: str):
        """PC 캐시 → 보관 드라이브 순. 둘 다 없으면 404 (화면이 자리표시를 그린다)."""
        path = pc_thumb_path(_check_sha(sha))
        if not path.is_file():
            it = locate(sha)
            drive = state.drives.get(it["drive_id"])
            path = drive_thumb_path(drive.root, sha) if drive else None
            if path is None or not path.is_file():
                raise HTTPException(404, "썸네일 없음", headers={"Cache-Control": "no-store"})
        return FileResponse(path, media_type="image/webp", headers={"Cache-Control": "max-age=86400"})

    @app.get("/view/{sha}")
    def view(sha: str):
        """크게 보기용 사진. 브라우저가 여는 형식은 원본 그대로, 아니면 1600px로 변환(PC 캐시)."""
        it = locate(sha)
        if it["media_type"] == "video":
            raise HTTPException(400, "동영상은 /media 로 재생합니다")
        src = need_file(it)
        mime = BROWSER_IMAGE.get(src.suffix.lower())
        if mime:
            return FileResponse(src, media_type=mime)
        dest = app_data_dir() / "previews" / sha[:2] / sha[2:4] / f"{sha}.webp"
        with state.convert_lock:
            if not dest.is_file():
                try:
                    with ThumbnailMaker() as maker:
                        maker.make(src, it["media_type"], dest, it["orientation"], long_side=VIEW_LONG_SIDE)
                except ThumbnailError as e:
                    raise HTTPException(415, f"이 사진은 크게 볼 수 없습니다: {e}") from e
        return FileResponse(dest, media_type="image/webp")

    @app.get("/media/{sha}")
    def media(sha: str):
        """원본 파일 (동영상은 건너뛰며 보기 위한 Range 요청 지원)."""
        src = need_file(locate(sha))
        ext = src.suffix.lower()
        mime = BROWSER_VIDEO.get(ext) or BROWSER_IMAGE.get(ext) or OTHER_MEDIA.get(ext) or "application/octet-stream"
        return FileResponse(src, media_type=mime)

    @app.post("/api/open-in-explorer/{sha}")
    def explorer(sha: str):
        open_in_explorer(need_file(locate(sha)))
        return {"ok": True}

    @app.post("/api/open-default/{sha}")
    def default_app(sha: str):
        open_default(need_file(locate(sha)))
        return {"ok": True}

    add_manage_routes(app, state, runner)
    add_classify_routes(app, state, runner)
    add_backup_routes(app, state, runner)
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app
