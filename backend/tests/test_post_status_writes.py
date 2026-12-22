"""ADR 0007 in one place: only `posts/lifecycle.py` changes a Post's status.

A status changes through `PostStore.move`, so two scans hold the rule: only the store assigns
`.status`, and only the lifecycle calls `.move(`. Both are scoped to Post by directory, not by
name: they read every module under `app/posts` and `app/conversation` (where Posts are made,
approved and published). Other models' `status` (assets, Instagram accounts, jobs) live under
`api/`, `jobs/` and `instagram/`, which are not scanned. A `status=` keyword in a constructor call
(`Post(..., status=...)`) is a call, not an assignment, and passes.
"""

import ast
from collections.abc import Callable
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
SCANNED = ("posts", "conversation")
LIFECYCLE = APP / "posts" / "lifecycle.py"
STORE = APP / "posts" / "store.py"


def status_writes(path: Path) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(ast.parse(path.read_text())):
        match node:
            case ast.Assign(targets=targets):
                targets_written = targets
            case ast.AugAssign(target=target) | ast.AnnAssign(target=target):
                targets_written = [target]
            case _:
                continue
        lines += [
            node.lineno
            for target in targets_written
            if isinstance(target, ast.Attribute) and target.attr == "status"
        ]
    return lines


def move_uses(path: Path) -> list[int]:
    """Every `<expr>.move`, called or passed around."""
    return [
        node.lineno
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Attribute) and node.attr == "move"
    ]


def offenders(scan: Callable[[Path], list[int]], allowed: Path) -> list[str]:
    return [
        f"{path.relative_to(APP)}:{line}"
        for directory in SCANNED
        for path in sorted((APP / directory).rglob("*.py"))
        if path != allowed
        for line in scan(path)
    ]


def test_no_module_but_the_store_assigns_a_posts_status() -> None:
    assert offenders(status_writes, STORE) == []


def test_no_module_but_the_lifecycle_moves_a_post() -> None:
    assert offenders(move_uses, LIFECYCLE) == []


def test_the_scans_see_the_writes_they_allow() -> None:
    assert status_writes(STORE), "the scan would pass on any module if it saw no writes"
    assert move_uses(LIFECYCLE), "the scan would pass on any module if it saw no moves"
