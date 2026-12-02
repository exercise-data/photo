"""실행 진입점: 로컬 서버를 켜고 기본 브라우저로 타임라인 화면을 연다 (PRD F8.1).

    python -m app.main                 기본 주소 http://127.0.0.1:8765
    python -m app.main --port 9000     다른 번호
    python -m app.main --no-browser    브라우저를 자동으로 열지 않음

끄려면 이 창에서 Ctrl+C.
"""

from __future__ import annotations

import argparse
import socket
import sys
import threading
import time
import webbrowser

import uvicorn

from app.api import create_app

HOST = "127.0.0.1"  # 이 PC 안에서만 접속 가능 (바꾸지 말 것)
DEFAULT_PORT = 8765


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((HOST, port))
            return True
        except OSError:
            return False


def pick_port(preferred: int) -> int:
    """원하는 번호가 이미 쓰이고 있으면 비어 있는 번호를 아무거나 받는다."""
    if port_free(preferred):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.main", description="PhotoArchive 타임라인 화면 실행")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않음")
    args = parser.parse_args(argv)

    port = pick_port(args.port)
    url = f"http://{HOST}:{port}/"
    server = uvicorn.Server(uvicorn.Config(create_app(), host=HOST, port=port, log_level="warning"))

    def open_when_ready() -> None:
        for _ in range(300):  # 최대 30초 기다림 (처음 실행 때 통합 목록 맞추기)
            if server.started:
                webbrowser.open(url)
                return
            time.sleep(0.1)

    if not args.no_browser:
        threading.Thread(target=open_when_ready, daemon=True).start()
    print(f"PhotoArchive 화면: {url}   (끄려면 Ctrl+C)", flush=True)
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
