# tools/ — 외부 도구

이 폴더의 실행 파일(`*.exe`)은 git에 올리지 않는다.

프로그램은 외부 도구를 다음 순서로 찾는다 (`app/config.py`의 `find_tool`).

1. 이 폴더의 `exiftool.exe`, `ffmpeg.exe`, `ffprobe.exe` (배포 시 동봉)
2. PC에 설치되어 PATH에 등록된 것

## 개발 PC 설치 (winget)

```powershell
winget install --id OliverBetz.ExifTool --exact
winget install --id Gyan.FFmpeg --exact
```

설치 후 새 터미널에서 확인:

```powershell
exiftool -ver
ffmpeg -version
```
