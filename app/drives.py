"""드라이브 신분증(drive.json): 등록·찾기·안전 검사 (PRD F1).

- 드라이브는 드라이브 문자(E:, F:)가 아니라 drive.json의 drive_id로 알아본다.
- 사용자가 명시적으로 등록할 때만 .photoarchive/ 를 만든다. 그 외에는 어떤 드라이브에도 쓰지 않는다.

명령줄:
    python -m app.drives register <경로> --role storage --label 보관1 [--activate] [--yes]
    python -m app.drives list
    python -m app.drives activate <이름 또는 drive_id>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import string
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from app import __version__
from app.config import APP_DIR_NAME, drive_letter_scan_enabled

DRIVE_FILE = "drive.json"
ROLES = ("storage", "backup")
ROLE_KO = {"storage": "보관", "backup": "백업"}

# 비어 있는지 볼 때 무시하는 시스템 항목
_SYSTEM_ENTRIES = {"$recycle.bin", "system volume information", APP_DIR_NAME}


@dataclass
class DriveInfo:
    drive_id: str
    role: str  # storage / backup
    label: str  # 예: 보관1
    seq: int
    created_at: str
    app_version: str = ""
    root: Path | None = None  # 지금 연결된 위치 (drive.json에는 저장하지 않음)

    def to_json(self) -> dict:
        d = asdict(self)
        d.pop("root")
        return d


@dataclass
class RegistrationCheck:
    errors: list[str]  # 하나라도 있으면 등록 불가
    warnings: list[str]  # 확인 후 진행 가능


class DriveError(Exception):
    pass


# ── Windows 드라이브 정보 ────────────────────────────────


def drive_roots() -> list[Path]:
    """연결된 드라이브 루트 목록 (이동식·고정·RAM 디스크만, CD·네트워크 제외)."""
    if sys.platform != "win32" or not drive_letter_scan_enabled():
        return []
    import ctypes

    k32 = ctypes.windll.kernel32
    # 빈 카드 리더 등을 확인할 때 "디스크를 넣으세요" 창이 뜨지 않게 (SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX)
    k32.SetErrorMode(0x0001 | 0x8000)
    mask = k32.GetLogicalDrives()
    roots = []
    for i, letter in enumerate(string.ascii_uppercase):
        if mask & (1 << i):
            root = f"{letter}:\\"
            if k32.GetDriveTypeW(root) in (2, 3, 6):  # 이동식, 고정, RAM
                roots.append(Path(root))
    return roots


def volume_info(path: Path) -> tuple[str | None, str | None]:
    """경로가 있는 드라이브의 (볼륨 이름, 파일 시스템 이름). 예: ("내 외장하드", "NTFS"). 모르면 None."""
    if sys.platform != "win32":
        return None, None
    import ctypes

    k32 = ctypes.windll.kernel32
    vol = ctypes.create_unicode_buffer(261)
    if not k32.GetVolumePathNameW(str(path), vol, 261):
        return None, None
    name = ctypes.create_unicode_buffer(261)
    fs = ctypes.create_unicode_buffer(261)
    if not k32.GetVolumeInformationW(vol.value, name, 261, None, None, None, fs, 261):
        return None, None
    return name.value or None, fs.value or None


def get_filesystem(path: Path) -> str | None:
    """경로가 있는 드라이브의 파일 시스템 이름 (NTFS, exFAT, FAT32 …). 모르면 None."""
    return volume_info(path)[1]


def free_space(path: Path) -> int:
    return shutil.disk_usage(path).free


def _set_hidden(path: Path) -> None:
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)  # FILE_ATTRIBUTE_HIDDEN


# ── 신분증 읽기·찾기 ─────────────────────────────────────


def drive_file(root: Path) -> Path:
    return Path(root) / APP_DIR_NAME / DRIVE_FILE


def read_drive(root: Path) -> DriveInfo | None:
    """root에 신분증이 있으면 읽어서 돌려준다. 없거나 깨졌으면 None."""
    f = drive_file(root)
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return DriveInfo(
            drive_id=data["drive_id"], role=data["role"], label=data["label"], seq=int(data.get("seq", 0)),
            created_at=data.get("created_at", ""), app_version=data.get("app_version", ""), root=Path(root),
        )
    except (OSError, ValueError, KeyError):
        return None


# 응답하지 않는 드라이브 (외장하드가 USB 문제로 멈추면 파일 읽기가 몇 분씩 끝나지 않는다. 2026-12 실제로 겪음).
# 신분증 읽기를 따로 돌려 PROBE_SECONDS 안에 끝나지 않으면 이번에는 '연결 안 됨'으로 치고 나머지 드라이브로 계속한다.
# 멈춘 읽기가 아직 끝나지 않았으면 그 드라이브는 다시 기다리지 않고 바로 건너뛴다(멈춘 읽기를 쌓지 않음).
PROBE_SECONDS = 5.0
_probe_lock = threading.Lock()
_stuck: dict[str, threading.Thread] = {}  # 루트(normcase) → 아직 끝나지 않은 신분증 읽기


def unresponsive_roots() -> list[str]:
    """지금 응답하지 않는(신분증 읽기가 끝나지 않은) 드라이브 루트들."""
    with _probe_lock:
        for key, t in list(_stuck.items()):
            if not t.is_alive():
                del _stuck[key]
        return sorted(_stuck)


def _probe(roots: list[Path], timeout: float) -> dict[str, DriveInfo | None]:
    """여러 루트의 신분증을 동시에 읽는다. timeout 안에 끝나지 않은 루트는 결과에서 빠지고 '응답 없음'으로 남는다."""
    results: dict[str, DriveInfo | None] = {}
    threads: dict[str, threading.Thread] = {}
    with _probe_lock:
        for root in roots:
            key = os.path.normcase(str(root))
            old = _stuck.get(key)
            if old is not None and old.is_alive():
                continue  # 지난번 읽기가 아직 멈춰 있음 → 이번에도 건너뜀
            _stuck.pop(key, None)

            def work(r=root, k=key):
                results[k] = read_drive(r)

            t = threading.Thread(target=work, name=f"probe {root}", daemon=True)
            threads[key] = t
            t.start()
    deadline = time.monotonic() + timeout
    for key, t in threads.items():
        t.join(max(0.0, deadline - time.monotonic()))
        if t.is_alive():
            with _probe_lock:
                _stuck[key] = t
    return results


def find_drives(extra_paths: list[Path] | tuple = (), timeout: float | None = None) -> list[DriveInfo]:
    """연결된 드라이브 루트 + 추가 경로(통합 목록에 기록된 마지막 위치 등)에서 신분증을 찾는다.

    같은 drive_id가 여러 곳에서 보이면 처음 찾은 것만 쓴다(드라이브 문자 순 → 추가 경로 순).
    응답하지 않는 드라이브는 건너뛴다 (unresponsive_roots()로 알 수 있음).
    """
    roots: list[Path] = []
    seen: set[str] = set()
    for root in [*drive_roots(), *(Path(p) for p in extra_paths)]:
        key = os.path.normcase(str(root))
        if key not in seen:
            seen.add(key)
            roots.append(root)
    results = _probe(roots, PROBE_SECONDS if timeout is None else timeout)
    found: dict[str, DriveInfo] = {}
    for root in roots:
        info = results.get(os.path.normcase(str(root)))
        if info and info.drive_id not in found:
            found[info.drive_id] = info
    return list(found.values())


def _registered_parent(path: Path) -> Path | None:
    """path의 상위 폴더 중 이미 등록된 드라이브가 있으면 그 위치."""
    for parent in path.resolve().parents:
        if drive_file(parent).is_file():
            return parent
    return None


def _inside_git_repo(path: Path) -> bool:
    p = path.resolve()
    return any((q / ".git").exists() for q in (p, *p.parents))


def paths_overlap(a: Path, b: Path) -> bool:
    """두 경로가 같거나 한쪽이 다른 쪽 안에 있으면 True."""
    ra, rb = Path(a).resolve(), Path(b).resolve()
    return ra == rb or ra in rb.parents or rb in ra.parents


# ── 등록 ────────────────────────────────────────────────


def check_registration(root: Path, role: str) -> RegistrationCheck:
    """등록 전 안전 검사 (PRD F1.3·F1.4)."""
    root = Path(root)
    errors: list[str] = []
    warnings: list[str] = []
    if role not in ROLES:
        errors.append(f"역할은 {ROLES} 중 하나여야 합니다: {role}")
    if not root.is_dir():
        errors.append(f"폴더가 없습니다: {root}")
        return RegistrationCheck(errors, warnings)

    existing = read_drive(root)
    if existing:
        errors.append(f"이미 '{existing.label}'({ROLE_KO.get(existing.role, existing.role)}용)으로 등록된 위치입니다")
    parent = _registered_parent(root)
    if parent:
        errors.append(f"이미 등록된 드라이브({parent}) 안의 폴더는 등록할 수 없습니다")
    if _inside_git_repo(root):
        errors.append("개발 폴더(git 저장소) 안에는 보관·백업 위치를 만들 수 없습니다")

    entries = [e for e in root.iterdir() if e.name.lower() not in _SYSTEM_ENTRIES]
    if any(e.name.upper() == "DCIM" for e in entries):
        warnings.append("DCIM 폴더가 있습니다. 카메라나 SD카드처럼 보입니다")
    if entries:
        warnings.append(f"비어 있지 않습니다 (항목 {len(entries)}개). 기존 파일은 그대로 두고 함께 씁니다")
    fs = get_filesystem(root)
    if fs and fs.upper() in ("FAT32", "FAT", "EXFAT"):
        msg = f"파일 시스템이 {fs}입니다. NTFS를 권장합니다 (전원 차단에 강함)"
        if fs.upper() in ("FAT32", "FAT"):
            msg += ". FAT32는 4GB 넘는 동영상을 저장할 수 없습니다"
        warnings.append(msg)
    return RegistrationCheck(errors, warnings)


LABEL_FORBIDDEN = set(r'\/:*?"<>|')


def label_problem(label: str, taken: list[str]) -> str | None:
    """드라이브 이름 검사. 백업 폴더 이름에도 쓰이므로 파일 이름에 못 쓰는 글자는 안 된다. 문제 없으면 None."""
    label = label.strip()
    if not label:
        return "이름을 입력하세요"
    if len(label) > 30:
        return "이름은 30자 이하로 해 주세요"
    if any(c in LABEL_FORBIDDEN for c in label) or label.endswith("."):
        return r'이름에 \ / : * ? " < > | 는 쓸 수 없습니다'
    if label.lower() in (t.lower() for t in taken):
        return f"'{label}'은(는) 이미 다른 드라이브의 이름입니다"
    return None


def _write_drive_file(root: Path, info: DriveInfo) -> None:
    app_dir = Path(root) / APP_DIR_NAME
    tmp = app_dir / (DRIVE_FILE + ".partial")
    tmp.write_text(json.dumps(info.to_json(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, drive_file(root))


def rename_drive(root: Path, label: str) -> DriveInfo:
    """연결된 드라이브의 신분증 이름만 바꾼다 (drive_id·역할은 그대로)."""
    info = read_drive(root)
    if info is None:
        raise DriveError(f"등록된 드라이브가 아닙니다: {root}")
    info.label = label.strip()
    _write_drive_file(root, info)
    return info


def register_drive(root: Path, role: str, label: str, seq: int = 0, accept_warnings: bool = False) -> DriveInfo:
    """신분증을 만들어 드라이브를 등록한다. 검사 오류가 있거나 경고를 수락하지 않으면 DriveError."""
    root = Path(root)
    check = check_registration(root, role)
    if check.errors:
        raise DriveError("등록할 수 없습니다:\n- " + "\n- ".join(check.errors))
    if check.warnings and not accept_warnings:
        raise DriveError("확인이 필요합니다:\n- " + "\n- ".join(check.warnings))

    info = DriveInfo(
        drive_id=str(uuid.uuid4()), role=role, label=label, seq=seq,
        created_at=datetime.now().isoformat(timespec="seconds"), app_version=__version__, root=root,
    )
    app_dir = root / APP_DIR_NAME
    app_dir.mkdir(exist_ok=True)
    _set_hidden(app_dir)
    _write_drive_file(root, info)
    return info


# ── 명령줄 ───────────────────────────────────────────────


def _print_drives(rows) -> None:
    if not rows:
        print("등록된 드라이브가 없습니다.")
        return
    for r in rows:
        state = "● 연결됨" if r["connected"] else "○ 미연결"
        active = "  [현재 사용 중]" if r["active"] else ""
        print(f"{r['label']:8} {ROLE_KO.get(r['role'], r['role'])}  {state}  {r['path'] or '-'}  ({r['drive_id'][:8]}){active}")


def main(argv: list[str] | None = None) -> int:
    from app.catalog import connect

    parser = argparse.ArgumentParser(prog="python -m app.drives", description="보관·백업 드라이브 관리")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_reg = sub.add_parser("register", help="드라이브(또는 폴더)를 등록")
    p_reg.add_argument("path", type=Path)
    p_reg.add_argument("--role", choices=ROLES, default="storage")
    p_reg.add_argument("--label", required=True, help="예: 보관1, 백업1")
    p_reg.add_argument("--activate", action="store_true", help="새 사진을 이 보관 드라이브에 넣도록 '현재 사용 중'으로 지정")
    p_reg.add_argument("--yes", action="store_true", help="경고를 확인했고 진행합니다")
    sub.add_parser("list", help="등록된 드라이브 목록")
    p_act = sub.add_parser("activate", help="'현재 사용 중' 보관 드라이브 변경")
    p_act.add_argument("name", help="이름(label) 또는 drive_id 앞부분")
    args = parser.parse_args(argv)

    if args.cmd == "register":
        check = check_registration(args.path, args.role)
        for e in check.errors:
            print(f"[불가] {e}")
        if check.errors:
            return 1
        for w in check.warnings:
            print(f"[경고] {w}")
        if check.warnings and not args.yes:
            print("경고를 확인했다면 --yes 를 붙여 다시 실행하세요.")
            return 1
        session = connect(extra_paths=[args.path])
        seq = 1 + max((d["seq"] for d in session.catalog.list_drives() if d["role"] == args.role), default=0)
        info = register_drive(args.path, args.role, args.label, seq=seq, accept_warnings=True)
        session = connect(extra_paths=[args.path])
        if args.role == "storage" and (args.activate or session.catalog.active_drive_id() is None):
            session.catalog.set_active(info.drive_id)
            session.save_copies()
        print(f"등록 완료: {info.label} ({ROLE_KO[info.role]}용, {info.drive_id[:8]}) → {args.path}")
        _print_drives(session.drive_rows())
        return 0

    session = connect()
    if args.cmd == "list":
        _print_drives(session.drive_rows())
        return 0
    if args.cmd == "activate":
        row = session.catalog.find_drive(args.name)
        if row is None or row["role"] != "storage":
            print(f"보관 드라이브를 찾을 수 없습니다: {args.name}")
            return 1
        session.catalog.set_active(row["drive_id"])
        session.save_copies()
        print(f"'{row['label']}'을(를) 현재 사용 중 보관 드라이브로 지정했습니다.")
        _print_drives(session.drive_rows())
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
