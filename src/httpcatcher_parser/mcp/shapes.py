"""Value-free JSON structure collected while projecting a body."""

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field

from .errors import ToolError


class IntegerText(str):
    """Retain the spelling of a JSON integer for the existing reference function."""


class NumberText(str):
    """Retain precision and distinguish a JSON number from a quoted value."""


def invalid_constant(_: str):
    raise ValueError("Non-standard JSON number")


def member(parent: str, key: str) -> str:
    if key.isascii() and key.isidentifier():
        return f"{parent}.{key}"
    return f"{parent}[{json.dumps(key)}]"


def canonical_path(path: str) -> str:
    """The presence index folds array elements together and has no expression language."""
    if path.startswith(("[", ".")):
        path = "$" + path
    elif not path.startswith("$"):
        path = "$." + path
    path = path.replace("[]", "[*]")
    if not re.fullmatch(
        r'\$(?:\.[A-Za-z_][A-Za-z0-9_]*|\[\*\]|\["(?:[A-Za-z_][A-Za-z0-9_.-]*|\[key:[0-9a-f]{32}\])"\])*',
        path,
    ):
        raise ToolError("Expected a public field path such as $.items[*].name")
    # Apply the same identifier rule at lookup as when constructing the index.
    return re.sub(r'\["([A-Za-z_][A-Za-z0-9_]*)"\]', r".\1", path)


@dataclass(slots=True)
class FieldInfo:
    parent: str
    types: set[str] = field(default_factory=set)
    occurrences: int = 0
    protected: bool = False
    present_in: int = 0
    last_object: int = 0


class Shape:
    def __init__(self):
        self.fields: dict[str, FieldInfo] = {}
        self.objects: Counter[str] = Counter()

    def add(self, path: str, parent: str, kind: str, protected: bool = False) -> None:
        info = self.fields.get(path)
        if info is None:
            info = self.fields[path] = FieldInfo(parent)
        # Multiple properties of the same name count once per parent for optionality.
        parent_number = self.objects[parent]
        if parent_number > info.last_object:
            info.present_in += 1
            info.last_object = parent_number
        info.occurrences += 1
        info.types.add(kind)
        info.protected |= protected
        if kind == "object":
            self.objects[path] += 1


class ShapeIndex:
    """Intern public paths once per file transaction. Never reuse IDs after rollback."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.ids: dict[str, int] = {}

    def _id(self, path: str) -> int:
        if path not in self.ids:
            self.db.execute("INSERT OR IGNORE INTO json_paths(path) VALUES(?)", (path,))
            self.ids[path] = self.db.execute(
                "SELECT id FROM json_paths WHERE path=?", (path,)
            ).fetchone()[0]
        return self.ids[path]

    def save(self, request_id: int, shapes: dict[str, Shape]) -> None:
        for side, shape in shapes.items():
            self.db.executemany(
                "INSERT INTO json_fields VALUES (?,?,?,?,?,?,?)",
                (
                    (
                        request_id,
                        side,
                        self._id(path),
                        ",".join(sorted(info.types)),
                        info.occurrences,
                        info.protected,
                        info.present_in < shape.objects[info.parent],
                    )
                    for path, info in shape.fields.items()
                ),
            )
