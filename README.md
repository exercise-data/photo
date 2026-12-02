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

## 사용

```powershell
python -m app.main      # 프로그램 실행 (브라우저가 열림, 끄려면 Ctrl+C)
```

1. **드라이브** 화면: 사진을 정리해 넣을 외장하드를 보관 드라이브로 등록
2. **가져오기** 화면: SD카드·사진 폴더 고르기 → 미리보기 → 가져오기 시작 (진행률·일시정지·취소·이어하기)
3. **타임라인** 화면: 모든 보관 드라이브의 사진·동영상을 찍은 순서대로 보기

폰 사진은 먼저 PC로 복사한 뒤 가져옵니다 (화면의 **도움말** 참고).
명령줄로도 같은 일을 할 수 있습니다: `python -m app.drives`, `python -m app.importer`, `python -m app.thumbnails` (`--help`로 사용법).

화면은 이 PC 안에서만 열리는 주소(`http://127.0.0.1:8765`)로 뜨며, 인터넷이나 다른 기기에서는 접속할 수 없습니다.
