"""Tests enforcing the layered dependency order across _autorefine subpackages."""

from __future__ import annotations

import ast
import os
import unittest

from tests.support.files import read_text
from tests.support.paths import AUTOREFINE_DIR, REPO_ROOT, SCRIPTS_DIR

LAYER_RANK: dict[str, int] = {
    "common": 0,  # Shared file I/O, hashing, time, slugs, image checks, and path boundaries.
    "ledger": 1,  # Behavior ledger and plain-language validation depending only on common.
    "capture": 1,  # Recording, probes, frame slicing, integrity checks, and work queues.
    "map": 2,  # Exploration map state and step-level interaction pair verdicts.
    "session": 3,  # Project config, brief, source locking, guidelines, capabilities, and pacing.
    "audit": 4,  # Single-app and paired audit job planning, prompts, and judge reconciliation.
    "report": 4,  # Offline HTML and Markdown comparison report builder and HTTP report server.
    "workflows": 5,  # Cross-domain orchestration such as session finalization and prototype re-sync.
    "cli": 6,  # Command-line argument parsing, sub-command dispatch, and JSON printing.
}

STATIC_ASSET_DIRS = frozenset({"templates"})


def _iter_py_files(root: str) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                found.append(os.path.join(dirpath, fn))
    return sorted(found)


def _iter_autorefine_targets(tree: ast.AST, rel_parts: list[str]) -> list[tuple[int, str]]:
    """Extract `(lineno, subpackage)` for every `_autorefine.<subpackage>` import in `tree`."""
    targets: list[tuple[int, str]] = []
    curr_pkg = ("_autorefine", *rel_parts[:-1])

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "_autorefine" and len(parts) >= 2:
                    targets.append((node.lineno, parts[1]))
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            if level == 0 and node.module:
                if node.module == "_autorefine":
                    for alias in node.names:
                        targets.append((node.lineno, alias.name))
                else:
                    parts = node.module.split(".")
                    if parts[0] == "_autorefine" and len(parts) >= 2:
                        targets.append((node.lineno, parts[1]))
            elif level > 0 and level <= len(curr_pkg):
                base = curr_pkg[: len(curr_pkg) - (level - 1)]
                if node.module:
                    full = (*base, *node.module.split("."))
                    if len(full) >= 2 and full[0] == "_autorefine":
                        targets.append((node.lineno, full[1]))
                elif base == ("_autorefine",):
                    for alias in node.names:
                        targets.append((node.lineno, alias.name))
                elif len(base) >= 2 and base[0] == "_autorefine":
                    targets.append((node.lineno, base[1]))

    return targets


class LayerArchitectureTests(unittest.TestCase):
    def test_autorefine_subpackages_are_all_ranked(self) -> None:
        unknown_dirs: list[str] = []
        python_in_static: list[str] = []

        for entry in sorted(os.listdir(AUTOREFINE_DIR)):
            if entry == "__pycache__":
                continue
            full = os.path.join(AUTOREFINE_DIR, entry)
            if not os.path.isdir(full):
                continue
            if entry in STATIC_ASSET_DIRS:
                python_in_static.extend(
                    os.path.relpath(p, REPO_ROOT) for p in _iter_py_files(full)
                )
            elif entry not in LAYER_RANK:
                unknown_dirs.append(entry)

        self.assertEqual(python_in_static, [], f"Static asset folder must contain no Python: {python_in_static}")
        self.assertEqual(unknown_dirs, [], f"Unranked _autorefine subpackages: {unknown_dirs}")

    def test_cross_package_imports_follow_layer_ranks(self) -> None:
        unknown_imports: list[str] = []
        rank_violations: list[str] = []

        for py_path in _iter_py_files(AUTOREFINE_DIR):
            rel = os.path.relpath(py_path, REPO_ROOT)
            rel_parts = os.path.relpath(py_path, AUTOREFINE_DIR).split(os.sep)
            tree = ast.parse(read_text(py_path), filename=rel)

            src_pkg: str | None = None
            if len(rel_parts) >= 2:
                src_pkg = rel_parts[0]
                if src_pkg not in LAYER_RANK:
                    unknown_imports.append(f"{rel} resides in unranked subpackage '{src_pkg}'")
                    continue

            for lineno, dst_pkg in _iter_autorefine_targets(tree, rel_parts):
                if dst_pkg in STATIC_ASSET_DIRS:
                    continue
                if dst_pkg not in LAYER_RANK:
                    unknown_imports.append(f"{rel}:{lineno} imports unknown subpackage '_autorefine.{dst_pkg}'")
                    continue
                if src_pkg is None:
                    rank_violations.append(f"{rel}:{lineno} (_autorefine.__init__ -> {dst_pkg})")
                elif dst_pkg != src_pkg and LAYER_RANK[dst_pkg] >= LAYER_RANK[src_pkg]:
                    rank_violations.append(
                        f"{rel}:{lineno} ({src_pkg}[rank {LAYER_RANK[src_pkg]}] -> "
                        f"{dst_pkg}[rank {LAYER_RANK[dst_pkg]}])"
                    )

        self.assertEqual(unknown_imports, [], f"Unknown _autorefine subpackages: {unknown_imports}")
        self.assertEqual(rank_violations, [], f"_autorefine layer violations: {rank_violations}")

    def test_scripts_do_not_import_importlib(self) -> None:
        violations: list[str] = []
        for py_path in _iter_py_files(SCRIPTS_DIR):
            rel = os.path.relpath(py_path, REPO_ROOT)
            tree = ast.parse(read_text(py_path), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "importlib" or alias.name.startswith("importlib."):
                            violations.append(f"{rel}:{node.lineno}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "importlib" or mod.startswith("importlib."):
                        violations.append(f"{rel}:{node.lineno}")

        self.assertEqual(violations, [], f"Forbidden importlib usage under core/scripts: {violations}")

    def test_scripts_do_not_import_top_level_entrypoints(self) -> None:
        entrypoint_names = {
            os.path.splitext(fn)[0]
            for fn in os.listdir(SCRIPTS_DIR)
            if fn.endswith(".py") and os.path.isfile(os.path.join(SCRIPTS_DIR, fn))
        }
        violations: list[str] = []

        for py_path in _iter_py_files(SCRIPTS_DIR):
            rel = os.path.relpath(py_path, REPO_ROOT)
            tree = ast.parse(read_text(py_path), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0] in entrypoint_names:
                            violations.append(f"{rel}:{node.lineno} imports '{alias.name}'")
                elif isinstance(node, ast.ImportFrom) and (node.level or 0) == 0 and node.module:
                    if node.module.split(".")[0] in entrypoint_names:
                        violations.append(f"{rel}:{node.lineno} imports '{node.module}'")

        self.assertEqual(violations, [], f"Forbidden top-level entrypoint imports: {violations}")


if __name__ == "__main__":
    unittest.main()
