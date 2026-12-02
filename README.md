# PhotoArchive

스마트폰·디지털카메라·외장하드에 흩어진 사진과 동영상을 보관 드라이브로 안전하게 복사·검증하고,
`연/연-월/연-월-일_시분초` 구조로 정리해 시간순 타임라인으로 보여주는 Windows용 프로그램입니다.

> 개발 중입니다. 요구사항은 [docs/PRD.md](docs/PRD.md), 개발 계획은 [docs/PLAN.md](docs/PLAN.md)를 참고하세요.

## 개발 환경

```powershell
py -3.13 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
pytest -q
```

외부 도구(ExifTool, FFmpeg) 설치는 [tools/README.md](tools/README.md)를 참고하세요.

## 사용 (현재 단계: 명령 + 타임라인 화면)

```powershell
python -m app.drives register <보관 드라이브 경로> --label 보관1   # 보관 드라이브 등록
python -m app.importer --src <원본 폴더> --dry-run                  # 미리보기 (아무것도 쓰지 않음)
python -m app.importer --src <원본 폴더>                            # 가져오기 (복사 → 검증 → 정리)
python -m app.main                                                   # 타임라인 화면 (브라우저가 열림)
```

화면은 이 PC 안에서만 열리는 주소(`http://127.0.0.1:8765`)로 뜨며, 인터넷이나 다른 기기에서는 접속할 수 없습니다.
