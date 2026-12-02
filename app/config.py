"""프로그램 설정과 외부 도구(ExifTool, FFmpeg) 위치 찾기."""

from __future__ import annotations

import os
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

# 드라이브 안의 프로그램 전용 폴더와 미확인 날짜 폴더 이름 (CLAUDE.md 6절)
APP_DIR_NAME = ".photoarchive"
UNKNOWN_DATE_DIR = "_미확인날짜"

# 썸네일: 긴 변 픽셀, WebP 품질 (PRD F6.1)
THUMB_LONG_SIDE = 400
THUMB_QUALITY = 80

# 보관 드라이브 남은 용량 경고 기준 (PRD F1.7, 설정에서 변경 예정)
LOW_SPACE_WARNING_BYTES = 50 * 1024**3
# 복사할 때 드라이브에 항상 남겨 둘 여유 공간 (DB·로그 기록용)
SPACE_MARGIN_BYTES = 200 * 1024**2


def app_data_dir() -> Path:
    """PC 쪽 프로그램 데이터 폴더 (통합 목록, 작업 기록, PC 썸네일 캐시).

    기본: %LOCALAPPDATA%\\PhotoArchive
    테스트에서는 환경변수 PHOTOARCHIVE_HOME 으로 임시 폴더를 지정해 실제 데이터를 건드리지 않는다.
    """
    override = os.environ.get("PHOTOARCHIVE_HOME")
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / "PhotoArchive"


def drive_letter_scan_enabled() -> bool:
    """연결된 드라이브(C:, D:, E: …)를 뒤져 보관 드라이브를 찾을지.

    테스트에서는 PHOTOARCHIVE_NO_DRIVE_SCAN=1 로 꺼서 실제 외장 드라이브를 절대 건드리지 않는다.
    """
    return os.environ.get("PHOTOARCHIVE_NO_DRIVE_SCAN") != "1"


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
