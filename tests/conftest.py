"""pytest 공통 준비물.

- generated_samples: 가짜 샘플을 개발 폴더 밖 임시 폴더에 한 번 만들어 모든 테스트가 같이 쓴다.
- private_samples: 박사님 실제 샘플 폴더(tests/fixtures_private). 없으면 해당 테스트는 건너뛴다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_factory import Expected, build_fixtures

PRIVATE_DIR = Path(__file__).resolve().parent / "fixtures_private"


@pytest.fixture(autouse=True)
def isolated_app_home(tmp_path, monkeypatch) -> Path:
    """모든 테스트에 자동 적용되는 안전장치.

    - PC 쪽 프로그램 데이터(통합 목록·작업 기록)를 테스트마다 새 임시 폴더로 돌린다.
    - 드라이브 문자(C:, D:, E: …) 검색을 꺼서 박사님의 실제 보관·백업 드라이브를 절대 건드리지 않는다.
    """
    home = tmp_path / "pc_appdata"
    monkeypatch.setenv("PHOTOARCHIVE_HOME", str(home))
    monkeypatch.setenv("PHOTOARCHIVE_NO_DRIVE_SCAN", "1")
    return home


@pytest.fixture(scope="session")
def generated_samples(tmp_path_factory) -> tuple[Path, dict[str, Expected]]:
    root = tmp_path_factory.mktemp("samples")
    manifest = build_fixtures(root)
    return root, manifest


@pytest.fixture
def register(tmp_path):
    """테스트용 '드라이브'(임시 폴더)를 등록하는 함수. 사용: info = register("보관1")"""
    from app.catalog import connect
    from app.drives import register_drive

    def _register(label: str, role: str = "storage", activate: bool = False, path: Path | None = None):
        root = path or tmp_path / "drives" / label
        root.mkdir(parents=True, exist_ok=True)
        session = connect(extra_paths=[root])
        seq = 1 + sum(1 for d in session.catalog.list_drives() if d["role"] == role)
        session.catalog.close()
        info = register_drive(root, role, label, seq=seq)
        session = connect(extra_paths=[root])
        if role == "storage" and (activate or session.catalog.active_drive_id() is None):
            session.catalog.set_active(info.drive_id)
            session.save_copies()
        session.catalog.close()
        return info

    return _register


@pytest.fixture(scope="session")
def analyzed_samples(generated_samples):
    """가짜 샘플을 탐색·분석한 결과 (ExifTool을 한 번만 돌리려고 세션 공유)."""
    from app.scanner import analyze_folder

    root, manifest = generated_samples
    scan, analyzed = analyze_folder(root)
    return root, manifest, scan, {a.media.rel_path: a for a in analyzed}


@pytest.fixture(scope="session")
def private_samples() -> Path:
    if not PRIVATE_DIR.is_dir() or not any(PRIVATE_DIR.iterdir()):
        pytest.skip("개인 샘플 폴더(tests/fixtures_private)가 없어 건너뜀")
    return PRIVATE_DIR
