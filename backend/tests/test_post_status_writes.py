"""ADR 0007 in one place: only `posts/lifecycle.py` changes a Post's status.

A status changes through `PostStore.move` or `deliver`, so three scans hold the rule: only the
store assigns `.status`, only the lifecycle uses `.move` or `.deliver` (the maker calls the
lifecycle's own `deliver`), and only the database store touches the `posts` table's model. The
last one reads the whole app; the others are scoped to Post by directory, not by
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
DB_STORE = APP / "posts" / "db_store.py"
MODELS = APP / "db" / "models.py"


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
    """Every `<expr>.move`, called or passed around, and every `_store.deliver`."""
    return [
        node.lineno
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Attribute) and (node.attr == "move" or is_store_deliver(node))
    ]


def is_store_deliver(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "deliver"
        and "store" in ast.unparse(node.value)
    )


def row_uses(path: Path) -> list[int]:
    """Every use of the `posts` model: an update of it could set a status."""
    return [
        node.lineno
        for node in ast.walk(ast.parse(path.read_text()))
        if (isinstance(node, ast.Name) and node.id == "PostRow")
        or (isinstance(node, ast.Attribute) and node.attr == "PostRow")
        or (isinstance(node, ast.ImportFrom) and any(n.name == "PostRow" for n in node.names))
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
    # The stores use their own: the database one passes a video's moves on to the one in memory
    stores = tuple(f"{path.relative_to(APP)}:" for path in (STORE, DB_STORE))
    uses = offenders(move_uses, LIFECYCLE)

    assert [use for use in uses if not use.startswith(stores)] == []


def test_no_module_but_the_database_store_uses_the_posts_model() -> None:
    users = [path for path in APP.rglob("*.py") if path != MODELS and row_uses(path)]

    assert users == [DB_STORE]


def test_the_scans_see_the_writes_they_allow() -> None:
    assert status_writes(STORE), "the scan would pass on any module if it saw no writes"
    assert move_uses(LIFECYCLE), "the scan would pass on any module if it saw no moves"
    assert any(map(is_store_deliver, ast.walk(ast.parse(LIFECYCLE.read_text()))))
