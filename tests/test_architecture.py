"""Clean Architecture dependency-direction enforcement tests for agent-suite-oss."""

from __future__ import annotations

import ast
from pathlib import Path

FORBIDDEN_BY_LAYER: dict[str, set[str]] = {
    "domain": {
        "application",
        "infrastructure",
        "interfaces",
        "fastapi",
        "starlette",
        "sqlite3",
        "httpx",
        "yaml",
        "mcp",
        "psycopg",
        "psycopg2",
    },
    "application": {
        "infrastructure",
        "interfaces",
        "fastapi",
        "starlette",
        "sqlite3",
        "httpx",
        "yaml",
        "mcp",
        "psycopg",
        "psycopg2",
    },
    "infrastructure": {
        "interfaces",
        "fastapi",
        "starlette",
    },
}


def _imported_parts(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"))
    parts: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom) and node.module:
            parts.update(node.module.split("."))
    return parts


def test_clean_architecture_layer_dependencies() -> None:
    packages_dir = Path(__file__).resolve().parent.parent / "packages"
    checked = 0

    for py_file in packages_dir.glob("core-*/src/core_*/**/*.py"):
        rel = py_file.relative_to(packages_dir)
        # Expect: core-<pkg>/src/core_<pkg>/<layer>/...
        if len(rel.parts) < 5:
            continue
        layer = rel.parts[3]
        forbidden = FORBIDDEN_BY_LAYER.get(layer)
        if forbidden is None:
            continue

        checked += 1
        imported = _imported_parts(py_file)
        violations = sorted(imported & forbidden)
        assert not violations, (
            f"Clean Architecture violation in {rel} (layer={layer}): "
            f"forbidden imports {violations}"
        )

    assert checked > 0
