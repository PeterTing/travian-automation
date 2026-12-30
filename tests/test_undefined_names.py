"""Guard against names used in a module but bound nowhere in it.

A missing module import (for example `math` used where only `_math` was imported locally)
raises NameError only when that code path runs, which silently disabled the catapult phase.
This check is file-scoped and conservative: a name counts as bound if any import, definition,
assignment, argument, loop/with/except target or global in the same file binds it.
"""
from __future__ import annotations

import ast
import builtins
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("travian", "scripts")
IMPLICIT = {"__file__", "__name__", "__doc__", "__spec__", "__package__", "__builtins__", "__path__", "__loader__"}


def _bound_names(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    out.add("*")
                out.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, ast.arg):
            out.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            out.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            out.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            out.update(node.names)
        elif isinstance(node, ast.MatchAs) and node.name:
            out.add(node.name)
        elif isinstance(node, ast.MatchStar) and node.name:
            out.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            out.add(node.rest)
    return out


def undefined_names(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bound = _bound_names(tree)
    if "*" in bound:
        return []
    known = bound | set(dir(builtins)) | IMPLICIT
    return sorted(
        (node.lineno, node.id)
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in known
    )


class UndefinedNamesTest(unittest.TestCase):
    def test_every_loaded_name_is_bound_in_its_module(self):
        problems = []
        for package in PACKAGES:
            base = ROOT / package
            if not base.exists():
                continue
            for path in sorted(base.rglob("*.py")):
                for line, name in undefined_names(path):
                    problems.append(f"{path.relative_to(ROOT)}:{line}: {name}")
        self.assertEqual(problems, [], "names used but never bound:\n" + "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
