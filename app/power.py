"""작업 중 절전 막기.

왜 필요한가: 가져오기·백업·점검은 몇 시간씩 걸린다. 그동안 PC가 절전(대기) 모드로 들어가면 외장하드 연결이
끊겨 작업이 멈춘다. 작업이 도는 동안에만 Windows에 "지금 일하는 중이니 잠들지 말라"고 알리고, 끝나면 원래대로 돌린다.

- 화면 끄기는 막지 않는다 (화면이 꺼져도 작업은 계속됨).
- 노트북 덮개를 닫거나 사용자가 직접 절전을 고르면 Windows가 그 지시를 따른다 (이 요청으로 막을 수 없음).
- Windows가 아니거나 요청이 실패해도 작업은 그대로 한다 (절전 막기는 보조 장치).
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_state(flags: int) -> bool:
    """Windows SetThreadExecutionState. 이 요청은 부른 스레드에 붙는다 (스레드가 끝나면 저절로 풀림)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception:
        return False


@contextmanager
def keep_awake() -> Iterator[bool]:
    """with 블록 동안 PC가 절전 모드로 들어가지 않게 한다. 요청이 받아들여졌으면 True."""
    ok = _set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    try:
        yield ok
    finally:
        if ok:
            _set_state(ES_CONTINUOUS)  # 원래대로
