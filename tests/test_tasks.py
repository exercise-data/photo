"""Phase 5: 뒤에서 도는 작업 관리자 (일시정지·취소·진행률·오류) — 가짜 작업으로 정확하게 확인."""

from __future__ import annotations

import time

import pytest

from app.importer import ImportAbort
from app.tasks import TaskBusy, TaskRunner


def wait(runner: TaskRunner, cond, timeout: float = 10) -> None:
    end = time.time() + timeout
    while not cond():
        if time.time() > end:
            raise TimeoutError(runner.task.to_dict())
        time.sleep(0.01)


def copy_like(n: int = 50, delay: float = 0.02):
    """복사 단계를 흉내 내는 가짜 작업: 파일마다 크기 10, 사이사이 멈춤 확인."""
    def work(task, progress, should_stop):
        progress("copy", 0, n, total_bytes=n * 10)
        for i in range(1, n + 1):
            if should_stop():
                return {"stopped_at": i - 1}
            time.sleep(delay)
            progress("copy", i, n, f"f{i}", 10)
        return {"stopped_at": n}
    return work


def test_progress_and_eta():
    r = TaskRunner()
    r.start("import", {}, copy_like(n=150, delay=0.02))
    wait(r, lambda: r.task.done >= 110)  # 2초 넘게 지나야 남은 시간을 계산한다
    d = r.task.to_dict()
    assert d["phase"] == "copy" and d["bytes_total"] == 1500 and d["bytes_done"] == d["done"] * 10
    assert d["eta"] is not None and d["eta"] >= 0
    wait(r, lambda: not r.running)
    assert r.task.status == "done" and r.task.result == {"stopped_at": 150}


def test_pause_continue_cancel():
    r = TaskRunner()
    after = []
    r.start("import", {}, copy_like(), after=lambda t, status: after.append((status, t.status, t.finishing)))
    wait(r, lambda: r.task.done >= 3)
    r.pause()
    wait(r, lambda: r.task.status == "paused")
    frozen = r.task.done
    time.sleep(0.2)
    assert r.task.done == frozen  # 멈춰 있는 동안 진행 없음
    r.resume()
    wait(r, lambda: r.task.done > frozen)
    r.cancel()
    wait(r, lambda: not r.running)
    assert r.task.status == "cancelled" and r.task.result["stopped_at"] < 50  # 파일 사이에서 멈춤
    assert after == [("cancelled", "running", True)]  # 마무리 단계가 끝나야 '취소됨'으로 바뀐다


def test_cancel_while_paused():
    r = TaskRunner()
    r.start("import", {}, copy_like())
    wait(r, lambda: r.task.done >= 1)
    r.pause()
    wait(r, lambda: r.task.status == "paused")
    r.cancel()
    wait(r, lambda: not r.running)
    assert r.task.status == "cancelled"


def test_cancel_during_analysis_stops_at_once():
    def work(task, progress, should_stop):
        for i in range(1, 1000):
            time.sleep(0.01)
            progress("analyze", i, 1000)
        return {"finished": True}

    r = TaskRunner()
    r.start("preview", {}, work)
    wait(r, lambda: r.task.done >= 2)
    r.cancel()
    wait(r, lambda: not r.running)
    assert r.task.status == "cancelled" and r.task.result is None and r.task.done < 1000


def test_one_task_at_a_time():
    r = TaskRunner()
    r.start("import", {}, copy_like())
    with pytest.raises(TaskBusy):
        r.start("preview", {}, copy_like())
    r.cancel()
    wait(r, lambda: not r.running)
    r.start("preview", {}, copy_like(n=2, delay=0))  # 끝나면 새 작업 가능
    wait(r, lambda: not r.running)
    assert r.task.kind == "preview" and r.task.status == "done"


def test_errors_are_reported():
    def abort(task, progress, should_stop):
        raise ImportAbort("등록된 보관 드라이브가 없습니다")

    def crash(task, progress, should_stop):
        raise RuntimeError("뜻밖의 문제")

    r = TaskRunner()
    r.start("import", {}, abort)
    wait(r, lambda: not r.running)
    assert (r.task.status, r.task.error) == ("error", "등록된 보관 드라이브가 없습니다")
    r.start("import", {}, crash)
    wait(r, lambda: not r.running)
    assert r.task.status == "error" and "뜻밖의 문제" in r.task.error
