"""로컬 웹 서버: 통합 타임라인 화면과 그 화면이 쓰는 API (PRD F7, F8.1).

- 127.0.0.1에만 열린다 → 이 PC에서만 접속 가능 (같은 와이파이의 다른 기기·인터넷에서는 불가).
- 다른 웹사이트가 이 서버를 몰래 부르지 못하게: 주소(Host) 검사 + 버튼 동작(POST)은 전용 머리글이 있어야 실행.
- 보관된 파일은 읽기만 한다. 브라우저가 못 여는 사진(HEIC·RAW·TIFF)의 크게 보기용 그림은 PC 캐시에 만든다.
- 목록은 통합 목록(catalog.db) 기준이라 연결되지 않은 보관 드라이브의 사진도 보인다 (PC 썸네일 캐시).
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import threading
import traceback
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import __version__
from app.catalog import connect, pc_catalog_path
from app.config import app_data_dir, find_tool
from app.drives import DriveInfo, find_drives
from app.thumbnails import ThumbnailError, ThumbnailMaker, drive_thumb_path, generate_for_drive, pc_thumb_path

STATIC_DIR = Path(__file__).resolve().parent / "static"
VIEW_LONG_SIDE = 1600  # 브라우저가 못 여는 사진을 크게 볼 때 변환 크기
POST_HEADER = "X-PhotoArchive"  # 화면(app.js)만 붙이는 머리글. 다른 사이트는 붙일 수 없다(브라우저가 막음)
SHA_RE = re.compile(r"^[0-9a-f]{64}$")

# 브라우저가 그대로 보여주는 형식 (그 밖의 사진은 변환, 동영상은 기본 플레이어로)
BROWSER_IMAGE = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
                 ".webp": "image/webp", ".bmp": "image/bmp"}
BROWSER_VIDEO = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".3gp": "video/mp4"}
OTHER_MEDIA = {".mts": "video/mp2t", ".m2ts": "video/mp2t", ".avi": "video/x-msvideo", ".mkv": "video/x-matroska"}

# 타임라인 순서: 날짜 있는 항목(색인 순서 그대로) → 맨 끝에 날짜 미확인 항목
ORDER_SQL = {
    "asc": "ORDER BY taken_at, rel_path, drive_id",
    "desc": "ORDER BY taken_at DESC, rel_path DESC, drive_id DESC",
}
UNDATED_ORDER_SQL = {"asc": "ORDER BY rel_path, drive_id", "desc": "ORDER BY rel_path DESC, drive_id DESC"}
ITEM_COLUMNS = "sha256, drive_id, taken_at, media_type, date_source, duration_sec"
REVIEW_SOURCES = ("mtime", "unknown")  # 날짜를 확인해 볼 필요가 있는 항목 (PRD F7.6)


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
        self.lock = threading.Lock()  # 통합 목록 쓰기(다시 맞추기)는 한 번에 하나만
        self.convert_lock = threading.Lock()
        self.drives: dict[str, DriveInfo] = {}
        self.known_paths: list[Path] = []
        self.version = 0  # 목록이 바뀔 때마다 1씩 → 화면이 다시 불러온다
        self.thumbs = {"running": False, "drive": None, "done": 0, "total": 0, "failed": 0}
        self.stop = threading.Event()
        self._worker: threading.Thread | None = None

    # 드라이브 찾기 + 통합 목록 맞추기 (연결된 드라이브에 사본 저장)
    def refresh(self) -> None:
        with self.lock:
            session = connect(self.extra_paths)
            try:
                self.drives = {d.drive_id: d for d in session.drives}
                self.known_paths = session.catalog.known_paths()
            finally:
                session.catalog.close()
            self.version += 1

    def check_drives(self) -> bool:
        """드라이브를 꽂거나 뺐는지 가볍게 확인하고, 바뀌었으면 목록을 다시 맞춘다."""
        now = {d.drive_id for d in find_drives([*self.known_paths, *self.extra_paths])}
        if now == set(self.drives):
            return False
        self.refresh()
        self.start_thumbnails()
        return True

    def storage_drives(self) -> list[DriveInfo]:
        return [d for d in self.drives.values() if d.role == "storage"]

    # 썸네일 만들기 (뒤에서, PRD F6.4)
    def start_thumbnails(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self.run_thumbnails, name="thumbnails", daemon=True)
        self._worker.start()

    def run_thumbnails(self) -> None:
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


def _read_catalog() -> sqlite3.Connection:
    conn = sqlite3.connect(pc_catalog_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _filters(type_: str | None, review: bool, drive: str | None, extra: str | None = None) -> tuple[str, list]:
    conds, args = ([extra] if extra else []), []
    if type_ == "photo":
        conds.append("media_type IN ('photo', 'raw')")
    elif type_ == "video":
        conds.append("media_type = 'video'")
    if review:
        conds.append(f"date_source IN ({', '.join('?' for _ in REVIEW_SOURCES)})")
        args += REVIEW_SOURCES
    if drive:
        conds.append("drive_id = ?")
        args.append(drive)
    return (" WHERE " + " AND ".join(conds) if conds else ""), args


def _check_sha(sha: str) -> str:
    if not SHA_RE.match(sha):
        raise HTTPException(404, "잘못된 항목 번호")
    return sha


# ── 앱 ──────────────────────────────────────────────────


def create_app(extra_paths: list[Path] | tuple = (), background: bool = True) -> FastAPI:
    """background=False(테스트)면 시작할 때 썸네일 작업을 돌리지 않는다."""
    state = AppState(extra_paths)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        state.refresh()
        if background:
            state.start_thumbnails()
        yield
        state.stop.set()

    app = FastAPI(title="PhotoArchive", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.photo = state
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def post_guard(request: Request, call_next):
        if request.method == "POST" and request.headers.get(POST_HEADER) != "1":
            return JSONResponse({"detail": "허용되지 않은 요청"}, status_code=403)
        return await call_next(request)

    def locate(sha: str) -> dict:
        """sha256으로 항목을 찾는다. 같은 파일이 여러 드라이브에 있으면 연결된 쪽을 쓴다."""
        conn = _read_catalog()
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
             drive: str | None = None):
        """날짜별 개수 (화면 배치·연/월 탐색 막대용). 날짜를 모르는 항목은 day=null로 맨 끝."""
        where, args = _filters(type, review, drive)
        direction = "DESC" if order == "desc" else ""
        conn = _read_catalog()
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
              drive: str | None = None):
        dated, args = _filters(type, review, drive, "taken_at IS NOT NULL")
        undated, _ = _filters(type, review, drive, "taken_at IS NULL")
        conn = _read_catalog()
        try:
            rows = conn.execute(
                f"SELECT {ITEM_COLUMNS} FROM files{dated} {ORDER_SQL[order]} LIMIT ? OFFSET ?", [*args, limit, offset]
            ).fetchall()
            if len(rows) < limit:  # 날짜 있는 항목이 끝나면 날짜 미확인 항목으로 이어서
                n_dated = conn.execute(f"SELECT COUNT(*) FROM files{dated}", args).fetchone()[0]
                rows += conn.execute(
                    f"SELECT {ITEM_COLUMNS} FROM files{undated} {UNDATED_ORDER_SQL[order]} LIMIT ? OFFSET ?",
                    [*args, limit - len(rows), max(0, offset - n_dated)],
                ).fetchall()
        finally:
            conn.close()
        return {"offset": offset, "items": [
            {"id": r["sha256"], "drive_id": r["drive_id"], "taken_at": r["taken_at"], "media_type": r["media_type"],
             "date_source": r["date_source"], "duration_sec": r["duration_sec"]} for r in rows
        ]}

    @app.get("/api/item/{sha}")
    def item(sha: str):
        it = locate(sha)
        ext = Path(it["rel_path"]).suffix.lower()
        return {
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
        conn = _read_catalog()
        try:
            drives = [dict(r) for r in conn.execute("SELECT * FROM drives ORDER BY role DESC, seq, label")]
            counts = dict(conn.execute("SELECT drive_id, COUNT(*) FROM files GROUP BY drive_id").fetchall())
            active = conn.execute("SELECT value FROM meta WHERE key='active_drive_id'").fetchone()
        finally:
            conn.close()
        return {
            "version": state.version,
            "drives": [{"drive_id": d["drive_id"], "label": d["label"], "role": d["role"],
                        "connected": d["drive_id"] in state.drives, "files": counts.get(d["drive_id"], 0),
                        "active": active is not None and d["drive_id"] == active[0]} for d in drives],
            "thumbs": dict(state.thumbs),
            "tools": {name: find_tool(name) is not None for name in ("exiftool", "ffmpeg")},
        }

    @app.post("/api/refresh")
    def refresh():
        state.refresh()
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

    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app
