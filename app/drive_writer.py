"""보관 드라이브(library.db)에 분류를 '뒤에서' 적는 일꾼 (속도 개선, 2026-12-04).

왜 필요한가: 외장하드(HDD)는 DB를 열고 → 확실히 쓰고(fsync) → 닫으며 정리(체크포인트)하는 데 한 번에 수백 ms가 걸린다.
분류를 바꿀 때마다 이걸 기다리면 화면이 굼뜨다. 그래서
- 분류는 PC 통합 목록에 먼저 적고 화면에는 바로 응답한다 (통합 목록이 기준, 바꾼 시각 class_at 포함).
- 드라이브에는 이 일꾼이 순서대로 적는다. 연속으로 바꾸는 동안에는 DB를 열어 둔 채로 쓰고,
  잠시(IDLE_CLOSE초) 아무 일이 없으면 닫는다(닫을 때 드라이브의 DB 파일이 깔끔하게 정리됨).
- 드라이브에 적지 못해도(그 사이 뽑음 등) 잃는 것은 없다: 다음 연결 때 통합 목록 → 드라이브로 자동으로 옮겨 적는다
  (catalog.sync_from_library). 기록은 항상 "더 오래된 값만 바꾼다" 조건이라 늦게 적혀도 새 값을 덮지 않는다.
"""

from __future__ import annotations

import queue
import sqlite3
import threading
import traceback
from collections.abc import Callable

from app.classify import merge_tags
from app.db import open_library
from app.drives import DriveInfo

IDLE_CLOSE = 10.0  # 초. 이만큼 쉬면 열어 둔 드라이브 DB를 닫는다

FILES_SQL = "UPDATE files SET category=?, tags=?, class_at=? WHERE sha256=? AND class_at < ?"


class DriveWriter:
    def __init__(self, drives: Callable[[], dict[str, DriveInfo]]):
        self._drives = drives  # 지금 연결된 드라이브 (호출할 때마다 최신)
        self._q: queue.Queue = queue.Queue()
        self._conns: dict[str, sqlite3.Connection] = {}
        self._thread = threading.Thread(target=self._run, name="drive-writer", daemon=True)
        self._thread.start()

    def put(self, drive_id: str, tags: list[dict], params: list[tuple] | None = None) -> None:
        """drive_id의 library.db에 하위 분류 목록(tags)과 사진 분류(params: FILES_SQL 값 목록)를 적도록 맡긴다."""
        self._q.put((drive_id, tags, params or []))

    def flush(self, timeout: float = 30) -> bool:
        """맡긴 일이 모두 끝날 때까지 기다린다 (종료할 때·테스트용). 시간 안에 끝나면 True."""
        if not self._thread.is_alive():
            return self._q.empty()
        done = threading.Event()
        self._q.put(done)
        return done.wait(timeout)

    def close(self, timeout: float = 30) -> None:
        if not self._thread.is_alive():
            return
        self.flush(timeout)
        self._q.put(None)
        self._thread.join(timeout=5)

    # ── 일꾼 스레드 ──

    def _close_all(self) -> None:
        for conn in self._conns.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._conns.clear()

    def _conn(self, drive: DriveInfo) -> sqlite3.Connection:
        conn = self._conns.get(drive.drive_id)
        if conn is None:
            conn = open_library(drive.root, drive.drive_id, shared=True)
            self._conns[drive.drive_id] = conn
        return conn

    def _run(self) -> None:
        while True:
            try:
                job = self._q.get(timeout=IDLE_CLOSE)
            except queue.Empty:
                self._close_all()
                continue
            if job is None:
                self._close_all()
                return
            if isinstance(job, threading.Event):
                job.set()
                continue
            drive_id, tags, params = job
            drive = self._drives().get(drive_id)
            if drive is None or drive.role != "storage":
                continue  # 연결되면 통합 목록에서 옮겨 적는다
            try:
                conn = self._conn(drive)
                with conn:
                    merge_tags(conn, tags)
                    if params:
                        conn.executemany(FILES_SQL, params)
            except (OSError, sqlite3.Error):
                traceback.print_exc()
                old = self._conns.pop(drive_id, None)  # 다음 번에 새로 연다 (드라이브를 뺐다 꽂은 경우 등)
                if old is not None:
                    try:
                        old.close()
                    except sqlite3.Error:
                        pass
