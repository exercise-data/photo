"""설정 저장 (PRD F8.2). PC 프로그램 데이터 폴더의 settings.json.

설정 파일이 없거나 값이 이상하면 기본값을 쓴다 (프로그램이 설정 때문에 멈추지 않게).
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import DEFAULT_TIMEZONE, LOW_SPACE_WARNING_BYTES, app_data_dir

SETTINGS_FILE = "settings.json"


@dataclass
class Settings:
    timezone: str = DEFAULT_TIMEZONE  # 시간대 정보가 없는 촬영일시를 해석하는 기준 (F3.3)
    default_order: str = "asc"  # 타임라인 기본 정렬: asc(오래된 순) / desc(최신 순)
    low_space_gb: int = LOW_SPACE_WARNING_BYTES // 1024**3  # 보관 드라이브 남은 용량 경고 기준 (F1.7)
    reminder_months: int = 6  # 백업·점검 알림 주기 (Phase 6에서 사용)

    @property
    def low_space_bytes(self) -> int:
        return self.low_space_gb * 1024**3


def settings_path() -> Path:
    return app_data_dir() / SETTINGS_FILE


def validate(data: dict) -> Settings:
    """화면에서 받은 값 검사. 잘못된 값이면 ValueError(한국어 설명)."""
    s = Settings()
    known = {f.name for f in fields(Settings)}
    for key, value in data.items():
        if key in known:
            setattr(s, key, value)
    try:
        ZoneInfo(str(s.timezone))
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"알 수 없는 시간대입니다: {s.timezone} (예: Asia/Seoul)") from e
    if s.default_order not in ("asc", "desc"):
        raise ValueError("정렬은 오래된 순(asc) 또는 최신 순(desc)이어야 합니다")
    try:
        s.low_space_gb = int(s.low_space_gb)
        s.reminder_months = int(s.reminder_months)
    except (TypeError, ValueError) as e:
        raise ValueError("용량 경고 기준과 알림 주기는 숫자여야 합니다") from e
    if not 0 <= s.low_space_gb <= 100_000:
        raise ValueError("용량 경고 기준은 0~100000 GB 사이여야 합니다")
    if not 1 <= s.reminder_months <= 60:
        raise ValueError("알림 주기는 1~60개월 사이여야 합니다")
    return s


def load() -> Settings:
    path = settings_path()
    try:
        return validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, AttributeError):
        return Settings()


def save(s: Settings) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(json.dumps(asdict(s), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
