"""Phase 2: 통합 목록 — 사본 저장·복구·합치기 (PRD F5.4)."""

from __future__ import annotations

from app import drives as drives_mod
from app.catalog import Catalog, connect, drive_catalog_path, pc_catalog_path
from app.importer import start_import

NEW_COUNT = 18


def test_copies_saved_to_every_connected_drive(generated_samples, register):
    src, _ = generated_samples
    s1 = register("보관1")
    b1 = register("백업1", role="backup")
    start_import([src])
    for d in (s1, b1):
        copy = Catalog(drive_catalog_path(d.root))
        assert copy.count_files(s1.drive_id) == NEW_COUNT
        copy.close()


def test_pc_catalog_restored_from_drive_copy(generated_samples, register):
    """PC를 바꾸거나 PC의 통합 목록이 사라져도, 연결된 드라이브의 사본으로 되살린다."""
    src, _ = generated_samples
    s1 = register("보관1")
    s2 = register("보관2")  # 두 드라이브가 모두 연결된 동안 사본이 양쪽에 저장됨
    start_import([src])
    s1_path = s1.root
    s1_path.rename(s1_path.with_name("보관1_분리"))  # 보관1 분리
    pc_catalog_path().unlink()  # 새 PC 흉내
    for extra in pc_catalog_path().parent.glob("catalog.db-*"):
        extra.unlink()

    session = connect(extra_paths=[s2.root])
    try:
        assert session.catalog.count_files(s1.drive_id) == NEW_COUNT  # 보관1이 없어도 목록은 복구
        assert session.active_label() == "보관1"
        assert session.active_storage() is None
    finally:
        session.catalog.close()


def test_drive_rows_show_connection(register):
    s1 = register("보관1")
    register("백업1", role="backup")
    s1.root.rename(s1.root.with_name("x"))
    session = connect()
    rows = {r["label"]: r for r in session.drive_rows()}
    session.catalog.close()
    assert rows["보관1"]["connected"] is False and rows["보관1"]["active"] is True
    assert rows["백업1"]["connected"] is True


def test_cli_register_list_activate(tmp_path, capsys):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    assert drives_mod.main(["register", str(a), "--label", "보관1"]) == 0
    assert drives_mod.main(["register", str(b), "--label", "보관2"]) == 0
    out = capsys.readouterr().out
    assert "[현재 사용 중]" in out
    assert drives_mod.main(["activate", "보관2"]) == 0
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if line.startswith("보관2"))
    assert "[현재 사용 중]" in line
    # 이미 등록된 곳은 다시 등록 불가
    assert drives_mod.main(["register", str(a), "--label", "중복"]) == 1
