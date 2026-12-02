"""Phase 0: 개발 환경 확인 테스트."""

import subprocess
import sys

import pytest

from app.config import find_tool

# 서브프로세스 실행 시 검은 창이 뜨지 않게 (CLAUDE.md 9절)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_python_version():
    assert sys.version_info >= (3, 12), "Python 3.12 이상이 필요합니다"


def test_libraries_importable():
    import exiftool  # noqa: F401  (PyExifTool)
    import fastapi  # noqa: F401
    import PIL  # noqa: F401
    import pillow_heif  # noqa: F401


@pytest.mark.parametrize("tool, args", [("exiftool", ["-ver"]), ("ffmpeg", ["-version"])])
def test_external_tool_runs(tool, args):
    path = find_tool(tool)
    assert path is not None, f"{tool}을(를) 찾을 수 없습니다 (tools/ 또는 PATH)"
    result = subprocess.run(
        [str(path), *args], capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW
    )
    assert result.returncode == 0
    assert result.stdout.strip()
