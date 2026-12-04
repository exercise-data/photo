"""메타데이터 읽기(ExifTool)와 촬영일시 결정 규칙.

규칙 요약 (CLAUDE.md 7절, PRD F3):
  1. 사진: EXIF DateTimeOriginal(+OffsetTimeOriginal) → CreateDate → XMP 날짜
  2. 동영상: 시간대가 함께 적힌 날짜(현지) → AVCHD/AVI 날짜(현지) → QuickTime 날짜(UTC → 현지 변환)
  3. 파일명 패턴
  4. 파일 수정일(mtime)
  5. 모두 실패 → unknown (_미확인날짜)

- 해외에서 찍어 시간대가 기록된 사진은 **찍은 곳의 시간**으로 정리한다 (PRD F3.8).
- 어떤 단서의 날짜가 비정상(1990년 이전·미래)이면 그 단서를 버리고 **다음 단서로 넘어가며**,
  그 사실을 notes에 남겨 검토 필터에서 찾을 수 있게 한다 (PRD F3.9).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import exiftool

from app.config import DEFAULT_TIMEZONE, find_tool

MIN_VALID_YEAR = 1990
FUTURE_TOLERANCE = timedelta(days=1)  # 카메라 시계 오차를 감안해 하루까지는 허용
BATCH_SIZE = 200  # ExifTool 한 번에 읽을 파일 수

# ExifTool에 요청할 태그 (그룹 이름이 붙어서 돌아옴. 예: "EXIF:DateTimeOriginal")
REQUESTED_TAGS = [
    "DateTimeOriginal", "CreateDate", "MediaCreateDate", "CreationDate", "CreationDateValue",
    "OffsetTimeOriginal", "OffsetTimeDigitized", "SubSecTimeOriginal",
    "Make", "Model", "Orientation", "ImageSize", "Duration", "MajorBrand",
]

EXIFTOOL_ARGS = [
    "-G",  # 태그 앞에 그룹 이름 (EXIF:, QuickTime:, H264: …)
    "-n",  # 사람이 읽기 좋게 바꾸지 않은 원래 값
    "-a",  # 같은 이름의 태그가 여러 그룹에 있으면 모두
    "-charset", "filename=utf8",  # 한글 파일명
    "-api", "largefilesupport=1",  # 4GB 넘는 동영상
]

# 동영상 QuickTime 날짜가 UTC가 아니라 **현지 시간**으로 기록되는 기종.
# 기종 조사 보고서(PRD F3.5)에서 9시간 의심이 나온 기종을 박사님 확인 후 여기에 추가한다.
# (제조사 정규식, 모델 정규식) — 대소문자 무시
VIDEO_LOCAL_TIME_MODELS: list[tuple[str, str]] = [
    # 고프로: 카메라에 맞춘 현지 시각을 그대로 기록 (2026-12 예전 외장하드 조사: HERO7 Black 동영상 9시간 의심, 박사님 확인)
    ("", r"\bHERO\d+"),
]

# 시계가 초기화된 채로 찍으면 EXIF에 이 날짜(0시 무렵)가 적히는 기종. 이 날짜의 사진은 날짜를 믿지 않고
# _미확인날짜로 보낸다 (파일 수정일은 복사한 날일 수 있어 쓰지 않음, 박사님 결정 2026-12-04).
# (제조사 정규식, 모델 정규식, 초기화 날짜 'YYYY-MM-DD') — 대소문자 무시
CAMERA_RESET_DATES: list[tuple[str, str, str]] = [
    ("LEICA", r"Digilux ?1\b", "2002-01-01"),  # 2026-12 조사: 8장이 2002-01-01 0시대 (실제는 2008년)
]

# 기종 정보가 동영상 안에 없어서 MP4 '형식 표시'(QuickTime MajorBrand)로 알아보는 현지 시간 기록 형식.
# MSNV: 소니 디지털카메라·핸디캠의 MP4 — 2026-12 WX50 실제 영상으로 확인
#       (CreateDate 16:37:40 = 촬영 시작, 파일 수정일 16:37:48 = 7초 영상 끝. 짝 THM 파일의 EXIF도 16:37:40)
VIDEO_LOCAL_TIME_BRANDS = {"MSNV": "소니 카메라 MP4"}


@dataclass(frozen=True)
class FilenamePattern:
    name: str
    regex: re.Pattern[str]
    utc: bool = False  # 파일명 시간이 UTC로 적히는 형식이면 True


# 위에서부터 순서대로 시도 (PRD F3.7)
FILENAME_PATTERNS = [
    # 구글 픽셀: PXL_20250612_101112345 — UTC로 기록되는 것으로 알려짐 (실제 샘플 확보 시 재확인)
    FilenamePattern("픽셀(UTC)", re.compile(r"^PXL_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", re.I), utc=True),
    # 일반: IMG_20250610_081500, VID_…, 삼성 20250611_191500, Screenshot_20250613-201000,
    #       KakaoTalk_20250613_201000123, 2025-06-13 20.10.00 등
    FilenamePattern(
        "날짜_시간",
        re.compile(r"(?<!\d)((?:19|20)\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[-_. T]?(\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})"),
    ),
]


@dataclass
class DateResult:
    taken_at: datetime | None  # 촬영 시각 (찍은 곳 기준 현지 시각, 시간대 정보 없음)
    taken_at_utc: datetime | None  # 같은 순간의 UTC (시간대 정보 있음)
    source: str  # exif / video_meta / filename / mtime / unknown
    subsec: str | None = None  # 같은 초 정렬용 (예: "55" → 0.55초)
    notes: list[str] = field(default_factory=list)


@dataclass
class MediaInfo:
    """촬영일시 외에 함께 뽑아 두는 정보 (보고서·DB·썸네일에서 사용)."""

    make: str | None = None
    model: str | None = None
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    orientation: int | None = None
    error: str | None = None


# ── ExifTool 읽기 ─────────────────────────────────────────


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


class MetadataReader:
    """ExifTool을 한 번 띄워 두고(-stay_open) 여러 파일을 묶음으로 읽는다.

    사용법:
        with MetadataReader() as reader:
            tags = reader.read([경로1, 경로2, ...])   # {경로: {태그: 값}}
    """

    def __init__(self, exiftool_path: Path | None = None):
        path = exiftool_path or find_tool("exiftool")
        if path is None:
            raise RuntimeError("ExifTool을 찾을 수 없습니다 (tools/ 폴더 또는 PATH)")
        self._et = exiftool.ExifToolHelper(
            executable=str(path), common_args=EXIFTOOL_ARGS, encoding="utf-8",
            check_execute=False, auto_start=False,
        )

    def __enter__(self) -> MetadataReader:
        self._et.run()
        return self

    def __exit__(self, *exc) -> None:
        self._et.terminate()

    def read(self, paths: list[Path], progress=None) -> dict[Path, dict]:
        result: dict[Path, dict] = {}
        by_norm = {_norm(p): p for p in paths}
        for start in range(0, len(paths), BATCH_SIZE):
            batch = paths[start : start + BATCH_SIZE]
            for d in self._read_batch(batch):
                original = by_norm.get(_norm(d.get("SourceFile", "")))
                if original is not None:
                    result[original] = d
            if progress:
                progress(min(start + BATCH_SIZE, len(paths)), len(paths))
        for p in paths:  # ExifTool이 아무 응답도 주지 않은 파일
            result.setdefault(p, {"_error": "메타데이터를 읽지 못함"})
        return result

    def _read_batch(self, batch: list[Path]) -> list[dict]:
        try:
            return self._et.get_tags([str(p) for p in batch], tags=REQUESTED_TAGS)
        except Exception:
            # 묶음 전체가 실패하면 한 개씩 다시 시도해서 문제 파일만 걸러낸다
            out = []
            for p in batch:
                try:
                    out += self._et.get_tags([str(p)], tags=REQUESTED_TAGS)
                except Exception as e:  # noqa: BLE001
                    out.append({"SourceFile": str(p), "_error": str(e)})
            return out


# ── 값 해석 도우미 ───────────────────────────────────────

_DT_RE = re.compile(
    r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?\s*(Z|[+-]\d{2}:?\d{2})?"
)
_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")


def parse_offset(value) -> timedelta | None:
    """'+09:00' → 9시간. 해석 불가면 None."""
    if value is None:
        return None
    m = _OFFSET_RE.match(str(value).strip())
    if not m:
        return None
    sign = 1 if m.group(1) == "+" else -1
    return sign * timedelta(hours=int(m.group(2)), minutes=int(m.group(3)))


def format_offset(offset: timedelta) -> str:
    """9시간 → '+09:00'."""
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)
    return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def parse_exif_datetime(value) -> tuple[datetime, timedelta | None, str | None] | None:
    """'2025:05:05 10:20:30[.123][+09:00]' → (시각, 시간대 차이, 소수 초). 비었거나 0이면 None."""
    if value is None:
        return None
    m = _DT_RE.match(str(value).strip())
    if not m:
        return None
    y, mo, d, h, mi, s = (int(x) for x in m.group(1, 2, 3, 4, 5, 6))
    if y == 0 or mo == 0 or d == 0:
        return None
    try:
        dt = datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None
    tz_part = m.group(8)
    offset = timedelta(0) if tz_part == "Z" else parse_offset(tz_part)
    return dt, offset, m.group(7)


def _first(tags: dict, *keys: str):
    for k in keys:
        v = tags.get(k)
        if v not in (None, ""):
            return v
    return None


def _first_suffix(tags: dict, suffix: str):
    """그룹과 상관없이 ':Make'처럼 끝나는 첫 태그 값."""
    for k, v in tags.items():
        if k.endswith(suffix) and v not in (None, ""):
            return v
    return None


def _strip_z(value):
    """'2008:11:06 10:51:15Z' → '2008:11:06 10:51:15' (UTC 표시를 떼고, 아래에서 UTC로 변환)."""
    return str(value)[:-1] if isinstance(value, str) and value.endswith("Z") else value


def is_valid(dt: datetime, now: datetime) -> bool:
    return dt.year >= MIN_VALID_YEAR and dt <= now + FUTURE_TOLERANCE


# AVCHD(.MTS) 동영상의 제조사는 번호로 기록된다 (ExifTool H264 표). 사진 EXIF와 같은 표기로 바꾼다.
H264_MAKERS = {0x0103: "Panasonic", 0x0108: "SONY", 0x1011: "Canon", 0x1104: "JVC"}


def camera_of(tags: dict) -> tuple[str | None, str | None]:
    """(제조사, 모델). 동영상의 번호식 제조사도 이름으로."""
    make, model = _first_suffix(tags, ":Make"), _first_suffix(tags, ":Model")
    if isinstance(make, int):
        make = H264_MAKERS.get(make, str(make))
    return (str(make).strip() if make is not None else None, str(model).strip() if model is not None else None)


def with_sidecar_camera(tags: dict, sidecar_tags: dict) -> dict:
    """동영상에 기종 정보가 없으면 짝 파일(.THM 미리보기 등 EXIF가 있는 파일)의 제조사·모델을 붙인다.

    예: WX50 MP4는 기종 정보가 없지만, 옆의 MAH04834.THM에 SONY DSC-WX50이 있다.
    """
    if _first_suffix(tags, ":Model") is not None:
        return tags
    make, model = camera_of(sidecar_tags)
    extra = {k: v for k, v in (("Sidecar:Make", make), ("Sidecar:Model", model)) if v}
    return {**tags, **extra}


def extract_info(tags: dict) -> MediaInfo:
    info = MediaInfo(error=tags.get("_error") or tags.get("ExifTool:Error"))
    info.make, info.model = camera_of(tags)
    size = _first_suffix(tags, ":ImageSize")
    if size:
        parts = re.split(r"[x ]", str(size).strip())
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            info.width, info.height = int(parts[0]), int(parts[1])
    dur = _first_suffix(tags, ":Duration")
    if isinstance(dur, (int, float)):
        info.duration_sec = float(dur)
    ori = _first_suffix(tags, ":Orientation")
    if isinstance(ori, int):
        info.orientation = ori
    return info


def _reset_date_of(make: str | None, model: str | None) -> str | None:
    for make_re, model_re, day in CAMERA_RESET_DATES:
        if re.search(make_re, make or "", re.I) and re.search(model_re, model or "", re.I):
            return day
    return None


def _video_local_time_model(make: str | None, model: str | None) -> bool:
    for make_re, model_re in VIDEO_LOCAL_TIME_MODELS:
        if re.search(make_re, make or "", re.I) and re.search(model_re, model or "", re.I):
            return True
    return False


# ── 촬영일시 결정 ────────────────────────────────────────


def determine_date(
    tags: dict,
    media_type: str,
    filename: str,
    mtime: float,
    tz_name: str = DEFAULT_TIMEZONE,
    now: datetime | None = None,
) -> DateResult:
    """한 파일의 촬영일시를 우선순위 규칙대로 결정한다.

    tags: ExifTool이 돌려준 태그 사전 (그룹 이름 포함, 예: "EXIF:DateTimeOriginal")
    media_type: photo / raw / video
    """
    tz = ZoneInfo(tz_name)
    now = now or datetime.now(tz).replace(tzinfo=None)
    notes: list[str] = []

    def from_local(dt: datetime, offset: timedelta | None) -> datetime:
        """찍은 곳 기준 시각 → UTC. 시간대 정보가 없으면 기본 시간대로 간주."""
        if offset is not None:
            return (dt - offset).replace(tzinfo=timezone.utc)
        return dt.replace(tzinfo=tz).astimezone(timezone.utc)

    def from_utc(dt: datetime) -> tuple[datetime, datetime]:
        utc = dt.replace(tzinfo=timezone.utc)
        return utc.astimezone(tz).replace(tzinfo=None), utc

    # 후보: (출처, 라벨, 값, 시간대 태그 값, 소수 초 값, 'local' 또는 'utc')
    candidates: list[tuple[str, str, object, object, object, str]] = []
    if media_type in ("photo", "raw"):
        candidates += [
            ("exif", "EXIF 촬영일시", tags.get("EXIF:DateTimeOriginal"), tags.get("EXIF:OffsetTimeOriginal"),
             tags.get("EXIF:SubSecTimeOriginal"), "local"),
            ("exif", "EXIF 생성일시", tags.get("EXIF:CreateDate"), tags.get("EXIF:OffsetTimeDigitized"), None, "local"),
            ("exif", "XMP 촬영일시", tags.get("XMP:DateTimeOriginal"), None, None, "local"),
            ("exif", "XMP 생성일시", tags.get("XMP:CreateDate"), None, None, "local"),
        ]
    else:
        make, model = camera_of(tags)
        brand = str(tags.get("QuickTime:MajorBrand") or "").strip()
        if _video_local_time_model(make, model):
            qt_kind, local_reason = "local_exception", f"{make} {model}".strip()
        elif brand in VIDEO_LOCAL_TIME_BRANDS:
            qt_kind, local_reason = "local_exception", f"{VIDEO_LOCAL_TIME_BRANDS[brand]}({brand})"
        else:
            qt_kind, local_reason = "utc", None
        candidates += [
            # 시간대가 함께 적힌 날짜 (아이폰 등)
            ("video_meta", "QuickTime 생성일시(시간대 포함)", tags.get("QuickTime:CreationDate"), None, None, "local"),
            ("video_meta", "소니 XML 생성일시", tags.get("XML:CreationDateValue"), None, None, "local"),
            # AVCHD(.MTS)·AVI는 현지 시간으로 기록 (PRD F3.6)
            ("video_meta", "AVCHD 촬영일시", tags.get("H264:DateTimeOriginal"), None, None, "local"),
            ("video_meta", "AVI 촬영일시", tags.get("RIFF:DateTimeOriginal"), None, None, "local"),
            # WMV(ASF): 끝에 Z가 붙은 UTC. 대개 동영상을 만든(인코딩한) 시각이다
            ("video_meta", "WMV 생성일시", _strip_z(tags.get("ASF:CreationDate")), None, None, "utc"),
            # 일반 MP4/MOV·옛 휴대폰 3GP(SKM·K3G): UTC (예외 기종은 현지)
            ("video_meta", "QuickTime 생성일시", tags.get("QuickTime:CreateDate"), None, None, qt_kind),
            ("video_meta", "QuickTime 미디어 생성일시", tags.get("QuickTime:MediaCreateDate"), None, None, qt_kind),
        ]

    for source, label, value, offset_value, subsec_value, kind in candidates:
        parsed = parse_exif_datetime(value)
        if parsed is None:
            continue
        dt, inline_offset, inline_subsec = parsed
        offset = parse_offset(offset_value) if offset_value is not None else inline_offset
        subsec = str(subsec_value) if subsec_value is not None else inline_subsec

        if kind == "utc" and offset is None:
            local, utc = from_utc(dt)
            note = f"{label} UTC → {tz_name} 변환"
        elif kind == "local_exception" and offset is None:
            local, utc = dt, from_local(dt, None)
            note = f"{label}: {local_reason}는 현지 시간 기록 → 변환하지 않음"
        else:
            local, utc = dt, from_local(dt, offset)
            note = None
        if not is_valid(local, now):
            notes.append(f"{label} 비정상({dt:%Y-%m-%d %H:%M:%S}) → 다음 단서 사용")
            continue
        reset_day = _reset_date_of(*camera_of(tags)) if source == "exif" else None
        if reset_day and f"{local:%Y-%m-%d}" == reset_day and local.hour == 0:
            notes.append(f"{label} {local:%Y-%m-%d %H:%M:%S}: 카메라 초기화 날짜 → 날짜 미확인으로 둠")
            return DateResult(None, None, "unknown", None, notes)
        if note:
            notes.append(note)
        if offset is not None and offset != tz.utcoffset(local):
            notes.append(f"찍은 곳 시간대(UTC{format_offset(offset)}) 기준 시각")
        return DateResult(local, utc, source, subsec, notes)

    # 3) 파일명 패턴
    stem = Path(filename).stem
    for pat in FILENAME_PATTERNS:
        m = pat.regex.search(stem)
        if not m:
            continue
        try:
            dt = datetime(*(int(x) for x in m.groups()))
        except ValueError:
            continue
        if pat.utc:
            local, utc = from_utc(dt)
        else:
            local, utc = dt, from_local(dt, None)
        if not is_valid(local, now):
            notes.append(f"파일명 날짜 비정상({dt:%Y-%m-%d %H:%M:%S}) → 다음 단서 사용")
            continue
        notes.append(f"파일명 형식: {pat.name}")
        return DateResult(local, utc, "filename", None, notes)

    # 4) 파일 수정일
    try:
        local = datetime.fromtimestamp(mtime, tz).replace(tzinfo=None)
    except (OSError, OverflowError, ValueError):
        local = None
    if local is not None:
        if is_valid(local, now):
            return DateResult(local, from_local(local, None), "mtime", None, notes)
        notes.append(f"수정일 비정상({local:%Y-%m-%d %H:%M:%S})")

    # 5) 미확인
    return DateResult(None, None, "unknown", None, notes)
