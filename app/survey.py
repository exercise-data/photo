"""기종 조사 보고서 (PRD F3.5) — 읽기 전용.

원본 폴더를 카메라 제조사·모델별로 묶어 파일 수, 형식, 날짜 출처, 날짜 범위, 의심 사항을 보여준다.
박사님이 이 보고서를 보고 예외가 필요한 기종을 확인하면 metadata.VIDEO_LOCAL_TIME_MODELS에 추가한다.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import DEFAULT_TIMEZONE
from app.scanner import AnalyzedFile, ScanResult

SOURCES = ("exif", "video_meta", "filename", "mtime", "unknown")
NO_MODEL = "(기종 정보 없음)"

SUSPECT_VIDEO_LOCAL = "동영상 시간대 의심 (현지 시간으로 기록된 듯: UTC 변환하면 수정일과 어긋남)"
SUSPECT_INVALID = "비정상 날짜 (1990년 이전·미래) → 다른 단서 사용"
SUSPECT_RESET = "카메라 초기화 날짜 의심 (1월 1일 0시 직후)"


@dataclass
class ModelSummary:
    name: str
    total: int = 0
    by_type: Counter = field(default_factory=Counter)
    by_source: Counter = field(default_factory=Counter)
    first: datetime | None = None
    last: datetime | None = None
    suspects: dict[str, list[str]] = field(default_factory=dict)  # 의심 종류 → 상대경로 목록


def model_name(make: str | None, model: str | None) -> str:
    make, model = (make or "").strip(), (model or "").strip()
    if not make and not model:
        return NO_MODEL
    if make and model.lower().startswith(make.lower()):
        return model  # "Canon" + "Canon PowerShot S95" → "Canon PowerShot S95"
    return f"{make} {model}".strip()


def is_video_local_time_suspect(a: AnalyzedFile, tz_name: str = DEFAULT_TIMEZONE) -> bool:
    """UTC로 보고 변환한 동영상인데, 변환 전 값이 오히려 파일 수정일과 맞으면 '현지 시간 기록' 의심.

    카메라가 파일을 닫은 시각(수정일)은 촬영 시작 + 영상 길이 근처이므로 그만큼 여유를 둔다.
    """
    d = a.date
    if d.source != "video_meta" or d.taken_at is None or d.taken_at_utc is None:
        return False
    if not any("UTC →" in n for n in d.notes):
        return False
    recorded = d.taken_at_utc.replace(tzinfo=None)  # 파일에 적혀 있던 값 그대로
    mtime_local = datetime.fromtimestamp(a.media.mtime, ZoneInfo(tz_name)).replace(tzinfo=None)
    tolerance = timedelta(minutes=10) + timedelta(seconds=a.info.duration_sec or 0)
    return abs(recorded - mtime_local) <= tolerance and abs(d.taken_at - mtime_local) > tolerance


def _is_reset_date(dt: datetime | None) -> bool:
    return dt is not None and dt.month == 1 and dt.day == 1 and dt.hour == 0 and dt.minute < 10


def build_survey(analyzed: list[AnalyzedFile], tz_name: str = DEFAULT_TIMEZONE) -> list[ModelSummary]:
    groups: dict[str, ModelSummary] = {}
    for a in analyzed:
        name = model_name(a.info.make, a.info.model)
        s = groups.setdefault(name, ModelSummary(name))
        s.total += 1
        s.by_type[a.media.media_type] += 1
        s.by_source[a.date.source] += 1
        t = a.date.taken_at
        if t:
            s.first = t if s.first is None else min(s.first, t)
            s.last = t if s.last is None else max(s.last, t)
        if is_video_local_time_suspect(a, tz_name):
            s.suspects.setdefault(SUSPECT_VIDEO_LOCAL, []).append(a.media.rel_path)
        if any("비정상" in n for n in a.date.notes):
            s.suspects.setdefault(SUSPECT_INVALID, []).append(a.media.rel_path)
        if _is_reset_date(t):
            s.suspects.setdefault(SUSPECT_RESET, []).append(a.media.rel_path)
    # 파일 많은 기종부터, 기종 정보 없음은 맨 뒤
    return sorted(groups.values(), key=lambda s: (s.name == NO_MODEL, -s.total, s.name))


# ── 출력 ─────────────────────────────────────────────────


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _width(text))


def format_survey(scan: ScanResult, summaries: list[ModelSummary]) -> str:
    total = sum(s.total for s in summaries)
    types = Counter()
    for s in summaries:
        types.update(s.by_type)
    lines = [
        f"기종 조사 보고서 — {scan.root}",
        f"미디어 {total}개 (사진 {types['photo']}, RAW {types['raw']}, 동영상 {types['video']})"
        f"  |  건너뜀 {len(scan.errors)}  |  짝 없는 사이드카 {len(scan.orphan_sidecars)}"
        f"  |  지원하지 않는 파일 {sum(scan.ignored.values())}",
        "",
    ]
    headers = ["기종", "파일", "사진", "RAW", "동영상", "EXIF", "영상", "파일명", "수정일", "미확인", "날짜 범위", "의심"]
    rows = []
    for s in summaries:
        span = f"{s.first:%Y-%m-%d} ~ {s.last:%Y-%m-%d}" if s.first else "-"
        n_suspect = sum(len(v) for v in s.suspects.values())
        rows.append([
            s.name, str(s.total), str(s.by_type["photo"]), str(s.by_type["raw"]), str(s.by_type["video"]),
            *(str(s.by_source[k]) for k in SOURCES), span, str(n_suspect) if n_suspect else "-",
        ])
    widths = [max(_width(h), *(_width(r[i]) for r in rows)) if rows else _width(h) for i, h in enumerate(headers)]
    lines.append("  ".join(_pad(h, w) for h, w in zip(headers, widths)))
    lines.append("  ".join("-" * w for w in widths))
    for r in rows:
        lines.append("  ".join(_pad(c, w) for c, w in zip(r, widths)))

    details = [(s.name, kind, paths) for s in summaries for kind, paths in s.suspects.items()]
    lines.append("")
    if details:
        lines.append("의심 사항")
        for name, kind, paths in details:
            lines.append(f"  · {name}: {kind} — {len(paths)}개")
            for p in paths[:3]:
                lines.append(f"      예) {p}")
    else:
        lines.append("의심 사항 없음")
    if scan.errors:
        lines.append("")
        lines.append("건너뛴 파일")
        for p, why in scan.errors[:20]:
            lines.append(f"  · {p.name}: {why}")
    return "\n".join(lines)
