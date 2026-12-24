"""Tests enforcing the single unified CLI entrypoint and explicit public function signatures."""

from __future__ import annotations

import ast
import inspect
import os
import unittest

from _autorefine import audit, capture, exploration_map, ledgers, primitives, report, session, slicer, work_queue
from tests.support.files import read_text
from tests.support.paths import AUTOREFINE_DIR, SCRIPTS_DIR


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


if __name__ == "__main__":
    unittest.main()
