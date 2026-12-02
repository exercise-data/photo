"""pytest 공통 준비물.

- generated_samples: 가짜 샘플을 개발 폴더 밖 임시 폴더에 한 번 만들어 모든 테스트가 같이 쓴다.
- private_samples: 박사님 실제 샘플 폴더(tests/fixtures_private). 없으면 해당 테스트는 건너뛴다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_factory import Expected, build_fixtures

PRIVATE_DIR = Path(__file__).resolve().parent / "fixtures_private"


@pytest.fixture(scope="session")
def generated_samples(tmp_path_factory) -> tuple[Path, dict[str, Expected]]:
    root = tmp_path_factory.mktemp("samples")
    manifest = build_fixtures(root)
    return root, manifest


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
