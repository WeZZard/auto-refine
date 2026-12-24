"""Tests enforcing the single unified CLI entrypoint and explicit public function signatures."""

from __future__ import annotations

import ast
import importlib
import inspect
import os
import re
import unittest

from _autorefine import audit, capture, exploration_map, ledgers, primitives, report, session, slicer, work_queue
from tests.support.files import read_text
from tests.support.paths import AUTOREFINE_DIR, REPO_ROOT, SCRIPTS_DIR


def _top_level_script_files() -> list[str]:
    return sorted(
        fn
        for fn in os.listdir(SCRIPTS_DIR)
        if fn.endswith(".py") and os.path.isfile(os.path.join(SCRIPTS_DIR, fn))
    )


class EntrypointArchitectureTests(unittest.TestCase):
    def test_single_unified_cli_entrypoint(self) -> None:
        self.assertEqual(_top_level_script_files(), ["autorefine.py"])
        self.assertFalse(
            os.path.exists(os.path.join(AUTOREFINE_DIR, "cli")),
            "_autorefine/cli/ must not exist; CLI handlers belong inside their domain modules",
        )
        tree = ast.parse(read_text(os.path.join(SCRIPTS_DIR, "autorefine.py")), filename="autorefine.py")
        top_level_autorefine_imports = [
            node.lineno
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("_autorefine")
        ]
        self.assertEqual(
            top_level_autorefine_imports,
            [],
            "autorefine.py must lazy-import _autorefine modules inside dispatch branches so sliced skills work",
        )

    def test_public_module_functions_declare_explicit_parameters_without_kwargs_passthrough(self) -> None:
        violations: list[str] = []
        modules = (primitives, ledgers, work_queue, exploration_map, slicer, capture, session, audit, report)
        for mod in modules:
            for name, obj in inspect.getmembers(mod, inspect.isfunction):
                if name.startswith("_") or obj.__module__ != mod.__name__:
                    continue
                sig = inspect.signature(obj)
                if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()):
                    violations.append(f"{mod.__name__}.{name}{sig}")

        self.assertEqual(
            violations,
            [],
            "Public _autorefine module functions must expose explicit typed signatures instead of **kwargs:\n"
            + "\n".join(violations),
        )

    def test_release_workflow_references_existing_cli_flat_imports_and_pinned_python(self) -> None:
        workflow_path = os.path.join(REPO_ROOT, ".github", "workflows", "release-macos-recorder.yml")
        workflow = read_text(workflow_path)
        pinned_python = read_text(os.path.join(REPO_ROOT, ".python-version")).strip()

        # Every core/scripts/*.py invoked in the workflow must exist.
        referenced_scripts = sorted(set(re.findall(r"core/scripts/[A-Za-z0-9_./-]+\.py", workflow)))
        self.assertTrue(referenced_scripts, "Expected release workflow to invoke at least one core/scripts/*.py file")
        missing_scripts = [rel for rel in referenced_scripts if not os.path.isfile(os.path.join(REPO_ROOT, rel))]
        self.assertEqual(missing_scripts, [], f"Release workflow invokes missing script(s): {missing_scripts}")

        # Every `_autorefine` import inside inline Python blocks must resolve cleanly.
        import_matches = re.findall(
            r"from[ \t]+(_autorefine(?:\.[A-Za-z0-9_]+)*)[ \t]+import[ \t]+([A-Za-z0-9_, \t]+)",
            workflow,
        )
        self.assertTrue(import_matches, "Expected release workflow to import at least one _autorefine symbol")
        unresolved: list[str] = []
        for mod_name, raw_symbols in import_matches:
            try:
                mod = importlib.import_module(mod_name)
            except ModuleNotFoundError:
                unresolved.append(f"module {mod_name}")
                continue
            for sym in (s.strip() for s in raw_symbols.split(",") if s.strip()):
                if not hasattr(mod, sym):
                    unresolved.append(f"{mod_name}.{sym}")
        self.assertEqual(unresolved, [], f"Release workflow contains unresolved _autorefine imports: {unresolved}")

        # Workflow must establish the pinned Python runtime from .python-version.
        uses_pinned_python = (
            'python-version-file: ".python-version"' in workflow
            or "python-version-file: '.python-version'" in workflow
            or "python-version-file: .python-version" in workflow
            or f"python-version: '{pinned_python}'" in workflow
            or f'python-version: "{pinned_python}"' in workflow
        )
        self.assertTrue(
            uses_pinned_python,
            f"Release workflow must configure Python using .python-version ({pinned_python})",
        )


if __name__ == "__main__":
    unittest.main()
