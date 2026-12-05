# CLAUDE.md — 사진·동영상 시간순 정리 프로그램 (PhotoArchive)

이 파일은 Claude Code가 이 프로젝트에서 작업할 때 항상 따라야 할 기준이다.
상세 요구사항은 `docs/PRD.md`, 개발 순서는 `docs/PLAN.md`를 참고한다.
**현재 진행 상황과 다음 할 일은 `docs/NEXT.md`** — 세션을 시작하면 먼저 읽고, 작업을 멈출 때 갱신한다.

## 1. 프로젝트 한 줄 요약

스마트폰(안드로이드)·디지털카메라 SD카드·USB·외장하드의 사진·동영상을 등록된 **보관 드라이브**(여러 개, 순서대로 채움)로
복사·검증한 뒤 `연/연-월/연-월-일_시분초` 구조로 정리하고, 모든 보관 드라이브를 **하나의 시간순 타임라인**으로 보여주며,
**백업 드라이브**로 사본을 두고 정기 점검하는 **Windows용 PC 프로그램**. 규모는 **수만 장 이상**을 기준으로 설계한다.

## 2. 사용자와 소통 방식

- 사용자는 운동생리학 박사이며 개발은 AI 협업(바이브 코딩)으로 진행한다. **"박사님"**으로 호칭한다.
- 모든 설명과 커밋 메시지 본문은 **한국어**로 작성한다(코드 식별자·주석은 영어 허용, 주석은 한국어 권장).
- 처음 나오는 개념(예: EXIF, 해시, SQLite, FastAPI)은 세부 옵션부터 늘어놓지 말고
  **"무엇인지 → 왜 필요한지 → 최소 실습"** 순서로 먼저 쉽게 설명한다.
- 작업은 작은 단위로 나누고, 각 단위가 끝나면 **실제로 실행해 확인한 결과**를 보여준다.
- 되돌리기 어려운 작업(파일 삭제, 대량 이동, 보관 구조 변경)은 실행 전에 반드시 확인을 받는다.
- **개인정보 보호**: 이 저장소는 공개(GitHub `exercise-data/photo`)이다. 문서·코드·주석·커밋 메시지·테스트 샘플에
  사용자의 실명, 이메일, 실제 사진, 실제 폴더 경로(개인 이름이 들어간 경로 포함)를 넣지 않는다.
  사용자는 "박사님" 또는 "프로젝트 소유자"로만 표기한다. 커밋 작성자 정보(git user.name/email)도 push 전에 함께 확인한다.

## 3. 절대 원칙 (데이터 안전)

1. **원본은 절대 수정·이동·삭제하지 않는다.** 원본 드라이브는 읽기 전용으로 취급한다.
2. 가져오기는 항상 **복사 → 해시(SHA-256) 검증 → DB 기록** 순서. 검증 실패 시 복사본을 격리하고 원본은 그대로 둔다.
3. 복사는 임시 파일(`*.partial`)로 쓴 뒤 검증이 끝나면 최종 이름으로 바꾼다(중간에 끊겨도 깨진 파일이 남지 않게).
4. 보관·백업 드라이브의 기존 파일을 **덮어쓰지 않는다.** 이름이 겹치면 `_001`, `_002` 순번을 붙인다.
   백업은 보관 → 백업 한 방향 복사만 하며, 백업 드라이브의 파일을 지우지 않는다.
5. 모든 가져오기는 먼저 **미리보기(dry-run)** 로 "무엇이 어디로 갈지"를 보여줄 수 있어야 한다.
6. 테스트는 실제 사진이 아니라 `tests/fixtures/` 또는 사용자가 지정한 **소량 테스트 폴더**로 먼저 한다.
7. 파일 삭제 기능은 만들지 않는다(원본 정리는 사용자가 직접). 필요하면 "삭제 후보 목록" 출력까지만.
   점검에서 발견된 손상 파일도 지우지 않고 `.photoarchive/quarantine/`으로 격리한다(사용자 확인 후).
8. 드라이브는 드라이브 문자가 아니라 **`drive.json`의 drive_id**로 식별한다. 사용자가 명시적으로 등록하지 않은
   드라이브·폴더에는 `.photoarchive/`나 어떤 파일도 **자동으로 만들지 않는다**(SD카드를 보관 드라이브로 착각 방지).
9. 사진·동영상·DB·로그를 git에 커밋하지 않는다. 테스트 출력은 개발 폴더 밖(pytest 임시 폴더)에 만든다.

## 4. 기술 스택

| 영역 | 선택 | 비고 |
|---|---|---|
| 언어 | Python 3.12+ | Windows 10/11 |
| 메타데이터 | **ExifTool** (외부 실행파일) + `PyExifTool` | 사진·동영상·HEIC·RAW 공통. `-stay_open` 모드로 일괄 처리 |
| DB | SQLite (`sqlite3` 표준 라이브러리, WAL 모드) | 드라이브 DB는 각 보관 드라이브 안, 통합 목록은 PC + 모든 드라이브에 사본 |
| 이미지 | Pillow, `pillow-heif` | HEIC 썸네일 |
| RAW 미리보기 | ExifTool `-PreviewImage` / `-JpgFromRaw` 추출 | rawpy는 사용하지 않음(의존성 최소화) |
| 동영상 썸네일 | FFmpeg (외부 실행파일) | 첫 프레임 또는 1초 지점 |
| 웹 서버 | FastAPI + Uvicorn | `127.0.0.1`에만 바인딩 |
| 화면 | 정적 HTML/CSS/바닐라 JS (빌드 도구 없음) | 가상 스크롤로 수만 장 처리 |
| 패키징 | PyInstaller (Phase 8) | ExifTool·FFmpeg 동봉 |
| 테스트 | pytest | |
| 의존성 관리 | `uv` 또는 `venv` + `requirements.txt` | |

새 라이브러리를 추가할 때는 이유를 한 줄로 설명하고 `requirements.txt`에 버전을 고정한다.

## 5. 폴더 구조

```
PhotoArchive/
├─ CLAUDE.md
├─ docs/
│  ├─ PRD.md
│  └─ PLAN.md
├─ app/
│  ├─ main.py            # 실행 진입점 (서버 시작 + 브라우저 열기)
│  ├─ config.py          # 설정 (시간대, 용량 경고 기준, 알림 주기 등)
│  ├─ drives.py          # 드라이브 신분증(drive.json) 등록·찾기·안전 검사
│  ├─ scanner.py         # 원본 폴더 탐색, 미디어 파일 판별
│  ├─ metadata.py        # ExifTool로 촬영일시 추출, 시간대 처리
│  ├─ survey.py          # 기종 조사 보고서 (읽기 전용)
│  ├─ importer.py        # 복사·검증·이름 결정·중복 처리, 이어하기
│  ├─ db.py              # 드라이브 DB(library.db) 스키마·쿼리
│  ├─ catalog.py         # 통합 목록(catalog.db) — 중복 판정, 드라이브 간 동기화·복구
│  ├─ backup.py          # 백업 드라이브로 한 방향 복사
│  ├─ verify.py          # 보관 상태 점검(해시 재검증), 격리·복원
│  ├─ thumbnails.py      # 썸네일 생성·캐시 (드라이브 + PC 캐시)
│  ├─ api.py             # FastAPI 라우트 (타임라인·그림·동영상)
│  ├─ api_manage.py      # 관리 화면 API (드라이브·폴더 선택·가져오기 작업·설정)
│  ├─ api_classify.py    # 분류·되돌리기·내보내기 API
│  ├─ api_backup.py      # 백업·점검·되살리기 API, 첫 화면 알림(마지막 백업·점검이 오래됨)
│  ├─ classify.py        # 분류(개인·업무 + 하위 분류) 규칙·동기화·되돌리기 기록
│  ├─ listing.py         # 타임라인 목록 조건(필터)·순서 (화면 목록과 '고른 범위' 풀이 공통)
│  ├─ export.py          # 내보내기 (고른 사진을 지정 폴더로 복사)
│  ├─ drive_writer.py    # 분류를 보관 드라이브에 뒤에서 기록 (외장하드를 기다리지 않게)
│  ├─ tasks.py           # 뒤에서 도는 작업 하나 + 진행률·일시정지·취소
│  ├─ settings.py        # 설정 (PC 데이터 폴더의 settings.json)
│  ├─ power.py           # 작업 중 절전 막기 (Windows SetThreadExecutionState)
│  ├─ redate.py          # 날짜이동 (고른 사진의 촬영일시 고치기 → 보관 드라이브 안에서 새 날짜 폴더로 이름 옮기기)
│  └─ static/            # index.html, app.js(타임라인), screens.js(가져오기·드라이브·설정·도움말), classify.js(고르기·분류·내보내기), backup.js(백업·점검), style.css
├─ tools/                # exiftool.exe, ffmpeg.exe (git에 올리지 않음, 설치 안내만)
├─ tests/
│  ├─ fixture_factory.py # 가짜 샘플 생성기 (테스트 때 개발 폴더 밖 임시 폴더에 생성, 기대 결과 포함)
│  ├─ conftest.py        # generated_samples / private_samples 준비물
│  ├─ fixtures/generated/ # 가짜 샘플을 저장소 안에 둬야 할 때만 사용 (git 허용 예외 폴더)
│  ├─ fixtures_private/  # 박사님 실제 샘플 (gitignore, 없으면 해당 테스트 skip)
│  └─ test_*.py
├─ requirements.txt
└─ README.md
```

## 6. 드라이브 구조 (확정 규칙)

보관 드라이브는 여러 개(보관1, 보관2 …)를 순서대로 채운다. 새 사진은 "현재 사용 중" 보관 드라이브 하나에만 들어간다.

```
<보관 드라이브>/
├─ 2026/
│  └─ 2026-12/
│     ├─ 2026-12-02_140312.jpg
│     ├─ 2026-12-02_140312_001.jpg   # 같은 초에 찍힌 두 번째 파일
│     └─ 2026-12-02_141005.mp4
├─ _미확인날짜/                        # 촬영일시를 전혀 알 수 없는 파일(파일 수정일도 비정상)
└─ .photoarchive/                     # 프로그램 전용 (숨김)
   ├─ drive.json                       # 드라이브 신분증 (drive_id, role=storage, label)
   ├─ library.db                       # 이 드라이브의 파일 목록 (기준 데이터, 점검 결과 포함)
   ├─ catalog.db                       # 통합 목록 사본 (모든 드라이브)
   ├─ thumbs/ab/cd/<sha256>.webp       # 썸네일 캐시
   ├─ quarantine/                      # 점검에서 발견된 손상 파일 격리
   └─ logs/import_YYYYMMDD_HHMMSS.log

<백업 드라이브>/
├─ 보관1_<drive_id 앞 8자>/YYYY/YYYY-MM/...   # 보관 드라이브와 같은 상대경로
├─ 보관2_<drive_id 앞 8자>/...
└─ .photoarchive/
   ├─ drive.json                       # role=backup
   ├─ backup.db                        # 이 백업 드라이브에 복사해 둔 파일 기록 (기준 데이터, 통합 목록 backups 표에 사본)
   ├─ catalog.db                       # 통합 목록 사본
   └─ logs/

<PC> %LOCALAPPDATA%\PhotoArchive\       # 테스트에서는 PHOTOARCHIVE_HOME 으로 임시 폴더 지정
├─ catalog.db                          # 통합 목록 (중복 판정·통합 타임라인의 기준)
├─ jobs.db                             # 가져오기 작업 진행 기록 (이어하기)
└─ thumbs/                             # 모든 보관 드라이브의 썸네일 사본 (미연결 드라이브 표시용)
```

- `_미확인날짜/` 안의 파일은 원본 이름 유지(확장자 소문자), 겹치면 `_001` (PRD F4.10).
- 테스트는 conftest의 자동 안전장치로 PC 데이터 폴더를 임시 폴더로 돌리고 드라이브 문자 검색을 끈다
  (`PHOTOARCHIVE_HOME`, `PHOTOARCHIVE_NO_DRIVE_SCAN=1`). 실제 보관·백업 드라이브를 테스트가 건드리지 않게 하기 위함.

- 파일명: `YYYY-MM-DD_HHMMSS[_NNN].<소문자 확장자>`. 원본 파일명은 DB에 보관한다.
- 보관 드라이브만 다른 PC에 꽂아도 그 드라이브의 사진이 열람되도록 DB·썸네일을 드라이브 안에 둔다.
- DB에는 **드라이브 기준 상대경로 + drive_id**만 저장한다(드라이브 문자가 바뀌어도 동작).
- 중복 판정은 **통합 목록** 기준(연결되지 않은 보관 드라이브 포함).

## 7. 촬영일시 결정 규칙 (중요)

우선순위대로 시도하고, 어떤 출처를 썼는지 `date_source` 컬럼에 기록한다.

1. 사진: `DateTimeOriginal` (+ `OffsetTimeOriginal` 있으면 반영) → `CreateDate`
   - 시간대가 기록된 해외 사진은 **찍은 곳의 시간**으로 정리하고, UTC는 `taken_at_utc`에 따로 둔다 (PRD F3.8).
2. 동영상: `QuickTime:CreateDate` / `MediaCreateDate` — **대부분 UTC로 저장되므로 현지 시간(기본 Asia/Seoul)으로 변환**.
   단, 일부 카메라는 현지 시간을 그대로 기록하므로 제조사별 예외를 `metadata.py`에 모아 관리한다.
3. 파일명 패턴 (`IMG_20261202_140312.jpg`, `VID_20261202_...mp4`, `PXL_20261202_...` 등 안드로이드 형식, 삼성 `20261202_140312.jpg`)
4. 파일 수정일(mtime) — 최후 수단. `date_source='mtime'`으로 표시해 화면에서 구분.
5. 어떤 단서의 날짜가 1990년 이전·미래면 그 단서를 버리고 다음 단서로 넘어간다(기록은 남김, PRD F3.9).
   모든 단서가 실패하면 → `_미확인날짜/`

시간대 기본값은 설정에서 바꿀 수 있게 한다.

## 8. 성능 기준 (수만 장)

- 메타데이터는 파일 1개씩 ExifTool을 띄우지 말고 `-stay_open` 또는 배치(수백 개 단위)로 읽는다.
- 썸네일은 가져오기와 별도 작업으로, 백그라운드에서 점진적으로 만든다.
- 화면은 **가상 스크롤**(보이는 영역만 그림)과 페이지 단위 API(`?offset=&limit=`)를 쓴다.
- 해시는 스트리밍(1MB 청크)으로 계산한다.
- 가져오기 진행 상태를 DB에 기록해 **중단 후 이어하기**가 가능해야 한다.

## 9. Windows 주의사항

- 경로는 항상 `pathlib.Path`로 다룬다. 문자열 결합 금지.
- 한글 경로·파일명을 기본으로 가정하고 테스트한다. 로그·파일 입출력은 `encoding="utf-8"` 명시.
- 긴 경로(260자 초과) 가능성을 고려한다.
- 외장 드라이브는 FAT32/exFAT일 수 있다 → FAT32는 4GB 초과 파일 불가, 파일명 대소문자 구분 없음을 처리한다.
- 서브프로세스(ExifTool, FFmpeg) 호출 시 창이 뜨지 않게 `CREATE_NO_WINDOW` 사용.
- 안드로이드 폰(MTP)은 1단계에서 직접 접근하지 않는다. 사용자가 DCIM 폴더를 PC로 복사한 뒤 가져온다.

## 10. 명령어

```powershell
# 가상환경 (Python 3.13, PC에는 3.11도 함께 설치되어 있으므로 py -3.13 으로 지정)
py -3.13 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 실행
python -m app.main

# 테스트
pytest -q

# 외부 도구 확인 (개발 PC는 winget 설치본이 PATH에 있음, tools/ 에 exe가 있으면 그것을 우선 사용)
exiftool -ver
ffmpeg -version     # ffprobe도 함께 설치됨 (동영상 정보 보충)

# 화면에서 모두 할 수 있음 (Phase 5). 아래 명령은 확인·문제 해결용
python -m app.scanner <원본폴더> [--report]          # 촬영일시 표 / 기종 조사 보고서 (읽기 전용)
python -m app.drives register <경로> --label 보관1    # 드라이브 등록 (list / activate)
python -m app.importer --src <원본폴더> [--dry-run]   # 가져오기 (--resume 이어하기)
python -m app.thumbnails [--limit N]                 # 썸네일 만들기 (화면 실행 중에는 자동)
python -m app.backup [--to 백업1] [--dry-run]        # 백업 (보관 → 백업 한 방향, 이어하기 자동)
python -m app.backup [--to 백업1] --targets 보관1,보관2  # 백업 대상 정하기 (all = 전체, 기본)
python -m app.verify --drive 보관1 [--restore [--yes]]  # 점검 (읽기 전용) / 되살리기 (--yes로 확인)
python -m app.main [--no-browser] [--port 8765]      # 타임라인 화면 (Ctrl+C로 끄기)
```

- 개발 폴더가 있는 E: 드라이브는 **exFAT**이다. git의 소유권 검사 때문에 `safe.directory`에 이 폴더를 등록해 두었다.
- pre-commit hook은 `.githooks/`에 있고 `git config core.hooksPath .githooks`로 켠다(새로 clone하면 다시 실행).

## 11. 작업 규칙

- `docs/PLAN.md`의 Phase 순서를 따른다. 한 Phase가 끝나면 PLAN.md의 체크박스를 갱신하고 결과를 요약한다.
- 기능을 만들면 해당 테스트를 함께 작성하고 `pytest`가 통과한 뒤 다음으로 넘어간다.
- 실제 사용자 사진 폴더로 테스트하기 전에 반드시 사용자에게 경로를 확인받는다.
- 요구사항이 PRD와 충돌하거나 모호하면 추측하지 말고 질문한다.
- 커밋은 기능 단위로, 메시지는 `feat:`, `fix:`, `docs:`, `test:` 접두사 + 한국어 설명.
- `tools/*.exe`, `.venv/`, 테스트 출력물, 실제 사진은 `.gitignore`에 넣는다.
