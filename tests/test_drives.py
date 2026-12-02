"""Phase 2: 드라이브 신분증 등록·찾기·안전 검사 (PRD F1)."""

from __future__ import annotations

import json

import pytest

from app import drives
from app.drives import DriveError, check_registration, drive_roots, find_drives, read_drive, register_drive


def test_register_creates_id_file(tmp_path):
    root = tmp_path / "usb"
    root.mkdir()
    info = register_drive(root, "storage", "보관1", seq=1)
    data = json.loads((root / ".photoarchive" / "drive.json").read_text(encoding="utf-8"))
    assert data["drive_id"] == info.drive_id and data["label"] == "보관1" and data["role"] == "storage"
    assert read_drive(root).drive_id == info.drive_id


def test_same_drive_found_after_letter_change(tmp_path):
    """드라이브 문자(위치)가 바뀌어도 같은 drive_id로 알아본다."""
    old = tmp_path / "E_drive"
    old.mkdir()
    info = register_drive(old, "storage", "보관1")
    new = tmp_path / "F_drive"
    old.rename(new)
    found = find_drives([old, new])
    assert [(d.drive_id, d.root) for d in found] == [(info.drive_id, new)]


def test_drive_letter_scan_disabled_in_tests():
    assert drive_roots() == []  # 실제 C:, D:, E: … 는 테스트에서 절대 보지 않는다


def test_refuses_already_registered_and_nested(tmp_path):
    root = tmp_path / "usb"
    root.mkdir()
    register_drive(root, "storage", "보관1")
    assert any("이미" in e for e in check_registration(root, "backup").errors)  # 역할 겸용 불가
    inner = root / "sub"
    inner.mkdir()
    assert any("안의 폴더" in e for e in check_registration(inner, "storage").errors)


def test_refuses_git_repo(tmp_path):
    repo = tmp_path / "dev"
    (repo / ".git").mkdir(parents=True)
    (repo / "archive").mkdir()
    assert any("git" in e for e in check_registration(repo / "archive", "storage").errors)


def test_warnings_need_confirmation(tmp_path, monkeypatch):
    card = tmp_path / "sdcard"
    (card / "DCIM").mkdir(parents=True)
    monkeypatch.setattr(drives, "get_filesystem", lambda p: "exFAT")
    check = check_registration(card, "storage")
    assert not check.errors
    assert any("DCIM" in w for w in check.warnings)
    assert any("exFAT" in w for w in check.warnings)
    assert any("비어 있지 않습니다" in w for w in check.warnings)
    with pytest.raises(DriveError):
        register_drive(card, "storage", "보관1")
    assert not (card / ".photoarchive").exists()  # 확인 없이는 아무것도 만들지 않음
    register_drive(card, "storage", "보관1", accept_warnings=True)
    assert read_drive(card) is not None


def test_fat32_warning_mentions_4gb(tmp_path, monkeypatch):
    root = tmp_path / "old_usb"
    root.mkdir()
    monkeypatch.setattr(drives, "get_filesystem", lambda p: "FAT32")
    assert any("4GB" in w for w in check_registration(root, "storage").warnings)
