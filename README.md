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
