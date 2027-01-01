"""Tests enforcing the flat module layout and acyclic dependency ranks across _autorefine."""

from __future__ import annotations

import ast
import os
import unittest

from tests.support.files import read_text
from tests.support.paths import AUTOREFINE_DIR, REPO_ROOT, SCRIPTS_DIR

LAYER_RANK: dict[str, int] = {
    "primitives": 0,       # Shared file I/O, locking, hashing, time, slugs, image checks, and path boundaries.
    "ledgers": 1,          # defects.json ledger and plain-language behavior text validation.
    "work_queue": 1,       # Machine-local FIFO test queue and per-target merge queue.
    "worktrees": 1,        # Identify and reserve the working directory of each active writer.
    "task_registry": 1,    # In-memory ownership, submission and journey history rules.
    "exploration_map": 2,  # exploration_map.json v3 single-root state graph, embedded behaviors, and status guards.
    "slicer": 2,           # RunManifestStore, capture integrity checks, decoded frame table, and slicing.
    "capture": 3,          # iOS/macOS probe builds, doctor diagnostics, recording, and workspace staging.
    "session": 3,          # Project config, brief, source locking, guidelines, capabilities, baselines, and pacing.
    "audit": 4,            # Blind observer/judge prompt generation, frame staging, and verdict reconciliation.
    "report": 4,           # Versioned offline HTML/Markdown report builder, HTTP Range hub, and session finalization.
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


def _iter_autorefine_targets(tree: ast.AST) -> list[tuple[int, str]]:
    """Extract `(lineno, module_name)` for every `_autorefine.<module>` import in `tree`."""
    targets: list[tuple[int, str]] = []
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
            elif level == 1:
                if node.module:
                    targets.append((node.lineno, node.module.split(".")[0]))
                else:
                    for alias in node.names:
                        targets.append((node.lineno, alias.name))
    return targets


class LayerArchitectureTests(unittest.TestCase):
    def test_autorefine_is_flat_and_every_module_is_ranked(self) -> None:
        unexpected_dirs: list[str] = []
        python_in_static: list[str] = []
        found_modules: set[str] = set()

        for entry in sorted(os.listdir(AUTOREFINE_DIR)):
            if entry == "__pycache__" or entry == "adapter_runtime.json":
                continue
            full = os.path.join(AUTOREFINE_DIR, entry)
            if os.path.isdir(full):
                if entry in STATIC_ASSET_DIRS:
                    python_in_static.extend(os.path.relpath(p, REPO_ROOT) for p in _iter_py_files(full))
                else:
                    unexpected_dirs.append(entry)
            elif entry.endswith(".py") and entry != "__init__.py":
                found_modules.add(os.path.splitext(entry)[0])

        self.assertEqual(python_in_static, [], f"Static asset folder must contain no Python: {python_in_static}")
        self.assertEqual(unexpected_dirs, [], f"Nested subpackages are forbidden in flat _autorefine: {unexpected_dirs}")
        self.assertEqual(found_modules, set(LAYER_RANK), f"_autorefine modules must match LAYER_RANK")

    def test_cross_module_imports_follow_layer_ranks(self) -> None:
        unknown_imports: list[str] = []
        rank_violations: list[str] = []

        for py_path in _iter_py_files(AUTOREFINE_DIR):
            rel = os.path.relpath(py_path, REPO_ROOT)
            stem = os.path.splitext(os.path.basename(py_path))[0]
            src_mod = None if stem == "__init__" else stem
            tree = ast.parse(read_text(py_path), filename=rel)

            for lineno, dst_mod in _iter_autorefine_targets(tree):
                if dst_mod in STATIC_ASSET_DIRS:
                    continue
                if dst_mod not in LAYER_RANK:
                    unknown_imports.append(f"{rel}:{lineno} imports unknown module '_autorefine.{dst_mod}'")
                    continue
                if src_mod is None:
                    rank_violations.append(f"{rel}:{lineno} (_autorefine.__init__ -> {dst_mod})")
                elif dst_mod != src_mod and LAYER_RANK[dst_mod] >= LAYER_RANK[src_mod]:
                    rank_violations.append(
                        f"{rel}:{lineno} ({src_mod}[rank {LAYER_RANK[src_mod]}] -> "
                        f"{dst_mod}[rank {LAYER_RANK[dst_mod]}])"
                    )

        self.assertEqual(unknown_imports, [], f"Unknown _autorefine modules: {unknown_imports}")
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
