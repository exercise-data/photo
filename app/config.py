"""프로그램 설정과 외부 도구(ExifTool, FFmpeg) 위치 찾기."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

# 프로젝트 루트 (개발 시: 이 파일의 상위 폴더 / 배포 exe: 실행 파일 폴더)
if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parent.parent

TOOLS_DIR = PROJECT_ROOT / "tools"

# 기본 시간대 (설정 화면에서 변경 가능하게 할 예정, PRD F3.3)
DEFAULT_TIMEZONE = "Asia/Seoul"


def find_tool(name: str) -> Path | None:
    """외부 도구 실행 파일을 찾는다.

    1순위: 프로젝트의 tools/ 폴더 (배포 시 동봉)
    2순위: PC에 설치되어 PATH에 등록된 것 (개발 시 winget 설치본)
    못 찾으면 None.
    """
    local = TOOLS_DIR / f"{name}.exe"
    if local.is_file():
        return local
    found = shutil.which(name)
    return Path(found) if found else None
