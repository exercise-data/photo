"""작업 중 절전 막기: 작업이 도는 동안에만 절전을 막고, 끝나면(성공·오류·취소 모두) 원래대로 돌린다."""

from __future__ import annotations

import sys
import threading

import pytest

from app import power
from app.power import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, keep_awake
from app.tasks import TaskRunner

AWAKE = ES_CONTINUOUS | ES_SYSTEM_REQUIRED


@pytest.fixture
def calls(monkeypatch):
    """Windows에 보낸 요청을 (스레드 이름, 값)으로 기록한다."""
    got: list[tuple[str, int]] = []

    def fake(flags: int) -> bool:
        got.append((threading.current_thread().name, flags))
        return True

    monkeypatch.setattr(power, "_set_state", fake)
    return got


def test_keep_awake_requests_and_releases(calls):
    with keep_awake() as ok:
        assert ok and calls == [("MainThread", AWAKE)]
    assert calls[-1] == ("MainThread", ES_CONTINUOUS)


def test_released_even_when_work_fails(calls):
    with pytest.raises(RuntimeError):
        with keep_awake():
            raise RuntimeError("작업 오류")
    assert [f for _, f in calls] == [AWAKE, ES_CONTINUOUS]


def test_nothing_to_release_when_request_refused(monkeypatch):
    got = []
    monkeypatch.setattr(power, "_set_state", lambda f: got.append(f) or False)
    with keep_awake() as ok:
        assert ok is False
    assert got == [AWAKE]  # 받아들여지지 않았으면 되돌릴 것도 없음


def wait_done(runner: TaskRunner) -> None:
    runner.thread.join(5)  # 작업 스레드가 완전히 끝날 때까지 (절전 막기를 푸는 것까지)
    assert not runner.thread.is_alive(), "작업이 끝나지 않음"


@pytest.mark.parametrize("outcome", ["done", "error", "cancelled"])
def test_task_runner_keeps_awake_only_while_running(calls, outcome):
    runner = TaskRunner()
    seen_during: list = []
    after_seen: list = []

    def work(task, progress, should_stop):
        seen_during.extend(calls)
        if outcome == "error":
            raise RuntimeError("예상하지 못한 오류")
        if outcome == "cancelled":
            runner.cancel()
        return {}

    def after(task, status):
        after_seen.extend(calls)  # 마무리(목록 정리) 중에도 아직 막혀 있음

    runner.start("backup", {}, work, after)
    wait_done(runner)
    assert runner.task.status == outcome
    assert seen_during == [("task-backup", AWAKE)]  # 작업 스레드에서 요청
    assert after_seen == [("task-backup", AWAKE)]
    assert calls == [("task-backup", AWAKE), ("task-backup", ES_CONTINUOUS)]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 전용")
def test_real_windows_call_is_accepted():
    with keep_awake() as ok:
        assert ok is True
