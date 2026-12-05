"""분류(개인·업무 + 하위 분류) — PRD F12.

무엇인가: 사진마다 '상위 분류'(개인 또는 업무) 하나와 그 아래 '하위 분류'(박사님이 만든 이름표) 여러 개를 DB에 붙인다.
파일과 폴더는 전혀 바뀌지 않는다.

저장 방식
- 하위 분류 목록(tags 표): id(고유 번호) · 상위 · 이름 · 바꾼 시각 · 지움 표시. 이름이 아니라 id로 연결하므로 이름을 바꿔도 깨지지 않는다.
  지우면 표에서 없애지 않고 deleted=1로 남긴다 → 되돌리기와 드라이브 간 동기화가 쉽다. 지운 분류는 화면·필터·개수에서 빠진다.
- 사진별 분류(files 표의 세 칸): category(personal/work), tags(",id1,id2," 꼴), class_at(마지막으로 바꾼 시각).
- 같은 내용이 PC 통합 목록과 각 보관 드라이브의 library.db에 함께 있다. 둘이 다르면 class_at(또는 updated_at)이
  더 나중인 쪽을 택한다. 연결되지 않은 드라이브의 사진을 바꾸면 통합 목록에만 먼저 적히고, 연결될 때 드라이브로 옮겨 적힌다.
- 기록할 때는 항상 "내 것이 더 오래됐을 때만 바꾼다"는 조건을 붙인다 → 늦게 도착한 옛 값이 새 값을 덮지 못한다.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

CATEGORIES = ("personal", "work")
CAT_KO = {"personal": "개인", "work": "업무"}
TAG_NAME_MAX = 30
TAG_ID_RE = re.compile(r"^[0-9a-f]{12}$")
UNDO_DEPTH = 20  # 되돌리기 기록 수 (PRD F12.9)

TAG_COLUMNS = ("id", "parent", "name", "updated_at", "deleted")


def stamp() -> str:
    """바꾼 시각. 문자열 비교로 앞뒤를 가릴 수 있게 길이가 일정한 형식 (마이크로초까지)."""
    return datetime.now().isoformat(timespec="microseconds")


def new_tag_id() -> str:
    return secrets.token_hex(6)


def split_tags(text: str | None) -> list[str]:
    return [x for x in (text or "").split(",") if x]


def join_tags(ids: Iterable[str]) -> str:
    ids = sorted(set(ids))
    return f",{','.join(ids)}," if ids else ""


def name_problem(name: str, parent: str, tags: dict[str, dict], exclude_id: str | None = None) -> str | None:
    """하위 분류 이름 규칙 (PRD F12.1): 비어 있지 않음, 30자 이하, 같은 상위 안에서 겹치지 않음."""
    if parent not in CATEGORIES:
        return "상위 분류는 개인 또는 업무입니다"
    name = (name or "").strip()
    if not name:
        return "이름을 입력하세요"
    if len(name) > TAG_NAME_MAX:
        return f"이름은 {TAG_NAME_MAX}자 이하로 해 주세요"
    if any(ord(c) < 32 for c in name):
        return "이름에 쓸 수 없는 글자가 있습니다"
    for t in tags.values():
        if t["id"] != exclude_id and not t["deleted"] and t["parent"] == parent and t["name"].casefold() == name.casefold():
            return f"'{CAT_KO[parent]}' 안에 같은 이름('{t['name']}')이 이미 있습니다"
    return None


# ── 표 읽기·합치기 (통합 목록과 library.db 공통) ─────────────


def read_tags(conn: sqlite3.Connection) -> dict[str, dict]:
    """지운 것 포함 전체 하위 분류. 표가 없는 예전 DB면 빈 사전."""
    try:
        rows = conn.execute(f"SELECT {', '.join(TAG_COLUMNS)} FROM tags").fetchall()
    except sqlite3.OperationalError:
        return {}
    return {r[0]: dict(zip(TAG_COLUMNS, tuple(r), strict=True)) for r in rows}


def live_tags(conn: sqlite3.Connection) -> dict[str, dict]:
    return {k: v for k, v in read_tags(conn).items() if not v["deleted"]}


def merge_tags(dst: sqlite3.Connection, rows: Iterable[dict]) -> int:
    """rows 중 dst에 없거나 dst보다 나중에 바뀐 것만 적는다. 호출하는 쪽의 트랜잭션 안에서 쓴다."""
    mine = read_tags(dst)
    n = 0
    for r in rows:
        m = mine.get(r["id"])
        if m is None or r["updated_at"] > m["updated_at"]:
            dst.execute(f"INSERT OR REPLACE INTO tags ({', '.join(TAG_COLUMNS)}) VALUES (?, ?, ?, ?, ?)",
                        [r[k] for k in TAG_COLUMNS])
            n += 1
    return n


def has_class_columns(conn: sqlite3.Connection) -> bool:
    return "class_at" in {r[1] for r in conn.execute("PRAGMA table_info(files)")}


def read_classes(conn: sqlite3.Connection, drive_id: str | None = None) -> dict[str, tuple[str, str, str]]:
    """rel_path → (category, tags, class_at). drive_id를 주면 통합 목록에서 그 드라이브 항목만."""
    if drive_id is None:
        rows = conn.execute("SELECT rel_path, category, tags, class_at FROM files")
    else:
        rows = conn.execute("SELECT rel_path, category, tags, class_at FROM files WHERE drive_id=?", (drive_id,))
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def merge_with_library(cat: sqlite3.Connection, drive_id: str, lib: sqlite3.Connection, push: bool = True) -> tuple[int, int]:
    """통합 목록 ↔ library.db 분류를 서로 맞춘다 (나중에 바뀐 쪽이 이김). 돌려주는 값: (가져온 수, 보낸 수).

    push=False(미리보기 등 드라이브에 쓰면 안 될 때)면 드라이브 쪽 값을 통합 목록으로 가져오기만 한다.
    """
    if not has_class_columns(lib):
        return 0, 0
    lib_tags, cat_tags = read_tags(lib), read_tags(cat)
    with cat:
        merge_tags(cat, lib_tags.values())
    if push:
        with lib:
            merge_tags(lib, cat_tags.values())
    mine, theirs = read_classes(cat, drive_id), read_classes(lib)
    pull = [(*v, drive_id, rel, v[2]) for rel, v in theirs.items() if rel in mine and v[2] > mine[rel][2]]
    send = [(*v, rel, v[2]) for rel, v in mine.items() if rel in theirs and v[2] > theirs[rel][2]]
    if pull:
        with cat:
            cat.executemany("UPDATE files SET category=?, tags=?, class_at=? WHERE drive_id=? AND rel_path=? AND class_at < ?", pull)
    if push and send:
        with lib:
            lib.executemany("UPDATE files SET category=?, tags=?, class_at=? WHERE rel_path=? AND class_at < ?", send)
    return len(pull), (len(send) if push else 0)


# ── 바꿀 내용 계산 ───────────────────────────────────────


@dataclass
class Change:
    """사진 1개(sha256)의 분류 변경. old_*는 되돌리기용."""

    sha: str
    old_cat: str
    old_tags: str
    new_cat: str
    new_tags: str


@dataclass
class Plan:
    changes: list[Change] = field(default_factory=list)
    files: int = 0          # 고른 사진 수
    dropped_files: int = 0  # 상위 분류가 바뀌어 하위 분류가 빠지는 사진 수
    dropped_tags: int = 0   # 빠지는 하위 분류 표시 수 (사진 수 × 분류 수)


def plan_change(current: dict[str, tuple[str, str]], tags: dict[str, dict], action: str,
                category: str | None = None, tag: str | None = None,
                add: list[str] | None = None, remove: list[str] | None = None) -> Plan:
    """current: sha → (category, tags). tags: 지금 살아 있는 하위 분류. action: apply / set_category / add_tag / remove_tag.

    - apply (타임라인 아래 막대의 [개인용]/[업무용] 목록에서 [적용]): 상위를 category로 하고, add는 붙이고 remove는 뺀다.
      add·remove에 없는 하위 분류(반쯤 표시 그대로 둔 것)는 손대지 않는다. 한 번의 적용 = 되돌리기 한 번.

    - set_category: 상위를 바꾸면 원래 상위의 하위 분류는 모두 빠진다 (PRD F12.2).
    - add_tag: 그 하위 분류의 상위로 바뀐다(다른 상위였으면 원래 하위 분류는 빠짐) + 하위 분류 붙이기.
    - remove_tag: 그 하위 분류만 뺀다. 상위는 그대로.
    지운 하위 분류의 흔적(id)은 바뀌는 김에 함께 정리한다(개수에는 넣지 않음).
    """
    add_ids: list[str] = []
    remove_ids: set[str] = set()
    if action == "apply":
        if category not in CATEGORIES:
            raise ValueError("상위 분류는 개인 또는 업무입니다")
        target = category
        add_ids = list(dict.fromkeys(add or []))
        remove_ids = set(remove or []) - set(add_ids)
        for i in [*add_ids, *remove_ids]:
            if i not in tags:
                raise ValueError("하위 분류를 찾을 수 없습니다 (지워졌을 수 있습니다)")
            if tags[i]["parent"] != target:
                raise ValueError(f"'{tags[i]['name']}'은(는) {CAT_KO[target]} 하위 분류가 아닙니다")
    elif action == "set_category":
        if category not in CATEGORIES:
            raise ValueError("상위 분류는 개인 또는 업무입니다")
        target = category
    elif action in ("add_tag", "remove_tag"):
        if tag not in tags:
            raise ValueError("하위 분류를 찾을 수 없습니다 (지워졌을 수 있습니다)")
        target = tags[tag]["parent"]
    else:
        raise ValueError(f"알 수 없는 동작: {action}")
    plan = Plan(files=len(current))
    for sha, (cat, tag_text) in current.items():
        ids = [i for i in split_tags(tag_text) if i in tags]  # 살아 있는 것만
        new_cat, new_ids = cat, ids
        if action == "remove_tag":
            new_ids = [i for i in ids if i != tag]
        else:
            if cat != target:
                new_cat, new_ids = target, []
                if ids:
                    plan.dropped_files += 1
                    plan.dropped_tags += len(ids)
            if action == "add_tag":
                new_ids = [*new_ids, tag]
            elif action == "apply":
                new_ids = [i for i in new_ids if i not in remove_ids] + add_ids
        new_text = join_tags(new_ids)
        if (new_cat, new_text) != (cat, tag_text):
            plan.changes.append(Change(sha, cat, tag_text, new_cat, new_text))
    return plan


def describe(action: str, n: int, category: str | None = None, tag: dict | None = None,
             added: list[str] | None = None, removed: list[str] | None = None) -> str:
    if action == "apply":
        parts = ([f"{', '.join(added)} 붙임"] if added else []) + ([f"{', '.join(removed)} 뺌"] if removed else [])
        return f"{n:,}개를 {CAT_KO[category]}용으로" + (f" ({' · '.join(parts)})" if parts else "")
    if action == "set_category":
        return f"{n:,}개를 {CAT_KO[category]}(으)로"
    label = f"{CAT_KO[tag['parent']]} › {tag['name']}"
    return f"{n:,}개에 '{label}' 붙이기" if action == "add_tag" else f"{n:,}개에서 '{label}' 빼기"


# ── 되돌리기 기록 ─────────────────────────────────────────


@dataclass
class UndoEntry:
    label: str
    kind: str                      # files / tag / dates
    files: list[tuple[str, str, str]] = field(default_factory=list)  # (sha, 원래 category, 원래 tags)
    tag_before: dict | None = None  # 하위 분류를 바꾸기 전 모습 (새로 만든 것이면 None)
    tag_id: str | None = None
    dates: list = field(default_factory=list)  # 날짜이동: app.redate.Target 목록 (되돌릴 때 old ↔ new)


class UndoStack:
    """바로 직전 변경부터 차례로 되돌린다 (최근 UNDO_DEPTH번까지, 프로그램을 끄면 비워짐)."""

    def __init__(self, depth: int = UNDO_DEPTH):
        self.depth = depth
        self.entries: list[UndoEntry] = []

    def push(self, entry: UndoEntry) -> None:
        self.entries.append(entry)
        del self.entries[:-self.depth]

    def peek(self) -> UndoEntry | None:
        return self.entries[-1] if self.entries else None

    def pop(self) -> UndoEntry | None:
        return self.entries.pop() if self.entries else None
