"""뒤에서 도는 작업(미리보기·가져오기·이어하기·기종 조사)과 진행률 (PRD F4.6).

- 한 번에 작업 하나만 (디스크·ExifTool을 나눠 쓰지 않게).
- 화면은 GET /api/task 를 1초쯤마다 불러 진행률을 그린다 (폴링).
- 일시정지: 파일과 파일 사이에서 멈춰 기다린다. 취소: 복사 단계는 파일 사이에서 안전하게 멈추고(이어하기 가능),
  분석 단계는 바로 그만둔다(아직 아무것도 복사하지 않음).
"""

from __future__ import annotations

import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from app.importer import ImportAbort, ImportReport
from app.power import keep_awake
from app.survey import NO_MODEL, ModelSummary


# 파일과 파일 사이에서만 멈추는 단계 (should_stop으로 확인). 그 밖의 단계는 진행 알림 때 바로 멈춘다
SAFE_STOP_PHASES = ("copy", "backup", "verify", "restore", "redate")


def _abort_errors() -> tuple[type[Exception], ...]:
    """시작할 수 없는 상황(안내 문구를 그대로 화면에): 백업·점검 쪽 것은 순환 import를 피해 여기서 가져온다."""
    from app.backup import BackupAbort
    from app.verify import VerifyAbort

    return (BackupAbort, VerifyAbort)


class TaskCancelled(Exception):
    """분석 단계에서 취소됨 (아직 아무것도 복사하지 않은 상태)."""


class TaskBusy(Exception):
    pass


@dataclass
class Task:
    id: int
    kind: str  # survey / preview / import / resume / export / backup / verify / restore
    params: dict
    status: str = "running"  # running / paused / done / error / cancelled
    phase: str | None = None  # analyze / check / recheck / copy / backup / verify / restore / redate
    done: int = 0
    total: int = 0
    current: str = ""
    bytes_done: int = 0
    bytes_total: int = 0
    started_at: float = field(default_factory=time.time)
    phase_started_at: float = field(default_factory=time.time)
    paused_seconds: float = 0.0
    finished_at: float | None = None
    error: str | None = None
    result: dict | None = None
    finishing: bool = False  # 작업 본체는 끝나고 목록 정리(통합 목록 다시 맞추기 등) 중
    plan: tuple | None = field(default=None, repr=False)  # 미리보기 계획 (가져오기에서 다시 씀, 화면에 보내지 않음)
    drives_at_end: set[str] | None = field(default=None, repr=False)  # 끝났을 때 연결돼 있던 드라이브 (다시 연결 알림용)

    def eta_seconds(self) -> float | None:
        """남은 시간 추정: 지금까지 처리한 용량(없으면 개수)의 속도로 나머지를 처리한다고 보고 계산."""
        elapsed = time.time() - self.phase_started_at - self.paused_seconds
        if self.status != "running" or elapsed < 2:
            return None
        if self.bytes_total and self.bytes_done:
            return elapsed / self.bytes_done * (self.bytes_total - self.bytes_done)
        if self.total and self.done:
            return elapsed / self.done * (self.total - self.done)
        return None

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "status": self.status, "phase": self.phase, "params": self.params,
            "done": self.done, "total": self.total, "current": self.current,
            "bytes_done": self.bytes_done, "bytes_total": self.bytes_total,
            "elapsed": round((self.finished_at or time.time()) - self.started_at, 1),
            "eta": round(e) if (e := self.eta_seconds()) is not None else None,
            "error": self.error, "result": self.result, "finishing": self.finishing,
        }


class TaskRunner:
    def __init__(self) -> None:
        self.task: Task | None = None
        self._next_id = 1
        self._pause = threading.Event()
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.on_finish: Callable[[Task], None] | None = None  # 작업이 끝날 때마다 (화면 서버가 드라이브 상태를 적어 둠)

    @property
    def running(self) -> bool:
        return self.task is not None and self.task.status in ("running", "paused")

    def start(self, kind: str, params: dict, work: Callable[[Task, Callable, Callable], dict],
              after: Callable[[Task, str], None] | None = None) -> Task:
        """work(task, progress, should_stop) → 결과 사전.

        after(task, 최종 상태)는 본체가 끝난 뒤(성공·실패 모두) 실행된다. 이것까지 끝나야 상태가 done 등으로 바뀌므로,
        화면이 '완료'를 보고 타임라인을 다시 불러올 때는 통합 목록이 이미 새것이다.
        """
        with self._lock:
            if self.running:
                raise TaskBusy("다른 작업이 진행 중입니다. 끝난 뒤에 다시 시도하세요")
            task = Task(self._next_id, kind, params)
            self._next_id += 1
            self._pause.clear()
            self._cancel.clear()
            self.task = task
        self.thread = threading.Thread(target=self._run, args=(task, work, after), name=f"task-{kind}", daemon=True)
        self.thread.start()
        return task

    def _wait_if_paused(self, task: Task) -> None:
        if not self._pause.is_set():
            return
        began = time.time()
        task.status = "paused"
        while self._pause.is_set() and not self._cancel.is_set():
            time.sleep(0.1)
        task.paused_seconds += time.time() - began
        task.status = "running"

    def _run(self, task: Task, work, after) -> None:
        with keep_awake():  # 작업(마무리 포함)이 도는 동안 PC가 절전 모드로 들어가지 않게
            self._run_body(task, work, after)

    def _run_body(self, task: Task, work, after) -> None:
        def progress(phase: str, done: int, total: int, name: str = "", size: int = 0, total_bytes: int = 0) -> None:
            if phase != task.phase:
                task.phase, task.phase_started_at, task.paused_seconds = phase, time.time(), 0.0
                task.bytes_done, task.bytes_total = 0, 0
            task.done, task.total, task.current = done, total, name
            if total_bytes:
                task.bytes_total = total_bytes
            task.bytes_done += size
            if phase not in SAFE_STOP_PHASES:  # 분석·확인 단계는 바로 멈춰도 안전 (아직 복사 전)
                self._wait_if_paused(task)
                if self._cancel.is_set():
                    raise TaskCancelled()

        def should_stop() -> bool:  # 복사 단계: 파일과 파일 사이에서만 확인
            self._wait_if_paused(task)
            return self._cancel.is_set()

        status = "done"
        try:
            task.result = work(task, progress, should_stop)
            status = "cancelled" if self._cancel.is_set() else "done"
        except TaskCancelled:
            status = "cancelled"
        except (ImportAbort, *_abort_errors()) as e:
            status, task.error = "error", str(e)
        except Exception as e:  # 예상하지 못한 오류: 화면에 알리고 서버는 계속
            traceback.print_exc()
            status, task.error = "error", f"예상하지 못한 오류: {e}"
        finally:
            task.finishing = True
            if after:
                try:
                    after(task, status)
                except Exception:
                    traceback.print_exc()
            if self.on_finish:
                try:
                    self.on_finish(task)
                except Exception:
                    traceback.print_exc()
            task.finished_at = time.time()
            task.finishing = False
            task.status = status

    def pause(self) -> None:
        if self.running:
            self._pause.set()

    def resume(self) -> None:
        self._pause.clear()

    def cancel(self) -> None:
        if self.running:
            self._cancel.set()
            self._pause.clear()


# ── 결과를 화면용 사전으로 ────────────────────────────────


def report_dict(r: ImportReport) -> dict:
    return {
        "dry_run": r.dry_run, "status": r.status, "storage_label": r.storage_label, "job_id": r.job_id,
        "total": r.total, "new": r.new, "new_bytes": r.new_bytes, "duplicates": dict(r.duplicates.most_common()),
        "duplicate_total": r.duplicate_total, "unknown_date": r.unknown_date, "remaining": r.remaining,
        "errors": [{"path": str(p), "why": why} for p, why in r.errors],
        "orphan_sidecars": [str(p) for p in r.orphan_sidecars],
        "samples": [{"source": str(a), "dest": str(b)} for a, b in r.samples],
        "warnings": list(r.warnings), "log_path": str(r.log_path) if r.log_path else None,
    }


def _fmt(dt: datetime | None) -> str | None:
    return f"{dt:%Y-%m-%d}" if dt else None


def survey_dict(scan_results: list, summaries: list[ModelSummary]) -> dict:
    return {
        "media": sum(len(s.media) for s in scan_results),
        "ignored": sum(sum(s.ignored.values()) for s in scan_results),
        "orphan_sidecars": sum(len(s.orphan_sidecars) for s in scan_results),
        "errors": [{"path": str(p), "why": why} for s in scan_results for p, why in s.errors],
        "models": [{
            "name": m.name, "unknown_model": m.name == NO_MODEL, "total": m.total,
            "photo": m.by_type.get("photo", 0), "raw": m.by_type.get("raw", 0), "video": m.by_type.get("video", 0),
            "sources": dict(m.by_source), "first": _fmt(m.first), "last": _fmt(m.last),
            "suspects": {k: v for k, v in m.suspects.items() if v},
        } for m in summaries],
    }


def paths_from(values: list[str]) -> list[Path]:
    out = []
    for v in values:
        v = (v or "").strip().strip('"')
        if v:
            out.append(Path(v))
    if not out:
        raise ImportAbort("원본 폴더를 하나 이상 고르세요")
    return out
