"""Tests enforcing thin CLI launcher scripts and matching _autorefine.cli modules."""

from __future__ import annotations

import ast
import inspect
import os
import unittest

from _autorefine import audit, capture, common, ledger, map as ar_map, report, session, workflows
from tests.support.files import read_text
from tests.support.paths import AUTOREFINE_DIR, SCRIPTS_DIR

MAX_ENTRYPOINT_LINES = 15


def _top_level_script_files() -> list[str]:
    return sorted(
        fn
        for fn in os.listdir(SCRIPTS_DIR)
        if fn.endswith(".py") and os.path.isfile(os.path.join(SCRIPTS_DIR, fn))
    )


def _cli_module_files() -> list[str]:
    cli_dir = os.path.join(AUTOREFINE_DIR, "cli")
    return sorted(
        fn
        for fn in os.listdir(cli_dir)
        if fn.endswith(".py") and fn != "__init__.py" and os.path.isfile(os.path.join(cli_dir, fn))
    )


class EntrypointArchitectureTests(unittest.TestCase):
    def test_top_level_scripts_are_thin_launchers(self) -> None:
        violations: list[str] = []

        for fn in _top_level_script_files():
            stem = os.path.splitext(fn)[0]
            path = os.path.join(SCRIPTS_DIR, fn)
            text = read_text(path)
            lines = text.splitlines()
            if len(lines) > MAX_ENTRYPOINT_LINES:
                violations.append(f"{fn} is {len(lines)} lines (> {MAX_ENTRYPOINT_LINES} limit)")

            tree = ast.parse(text, filename=fn)
            defined = [
                node.name
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            ]
            if defined:
                violations.append(f"{fn} defines functions or classes: {defined}")

            imports = [
                node
                for node in ast.walk(tree)
                if isinstance(node, (ast.Import, ast.ImportFrom))
            ]
            expected_module = f"_autorefine.cli.{stem}"
            is_single_valid_import = (
                len(imports) == 1
                and isinstance(imports[0], ast.ImportFrom)
                and (imports[0].level or 0) == 0
                and imports[0].module == expected_module
                and len(imports[0].names) == 1
                and imports[0].names[0].name == "main"
                and imports[0].names[0].asname is None
            )
            if not is_single_valid_import:
                violations.append(
                    f"{fn} must contain only 'from {expected_module} import main' as its sole import"
                )

        self.assertEqual(violations, [], f"Top-level entrypoint violations: {violations}")

    def test_cli_modules_match_top_level_scripts(self) -> None:
        self.assertEqual(_cli_module_files(), _top_level_script_files())

    def test_every_cli_module_defines_main(self) -> None:
        cli_dir = os.path.join(AUTOREFINE_DIR, "cli")
        missing_main: list[str] = []

        for fn in _cli_module_files():
            tree = ast.parse(read_text(os.path.join(cli_dir, fn)), filename=fn)
            has_main = any(
                isinstance(node, ast.FunctionDef) and node.name == "main"
                for node in tree.body
            )
            if not has_main:
                missing_main.append(fn)

        self.assertEqual(missing_main, [], f"_autorefine/cli modules missing main(): {missing_main}")

    def test_exported_package_functions_declare_explicit_parameters_without_kwargs_passthrough(self) -> None:
        violations: list[str] = []
        packages = (common, ledger, capture, ar_map, session, audit, report, workflows)
        for pkg in packages:
            for name in getattr(pkg, "__all__", ()):
                obj = getattr(pkg, name)
                if not (inspect.isfunction(obj) or inspect.ismethod(obj)):
                    continue
                sig = inspect.signature(obj)
                if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()):
                    violations.append(f"{pkg.__name__}.{name}{sig}")

        self.assertEqual(
            violations,
            [],
            "Exported package functions must expose explicit typed signatures instead of **kwargs:\n"
            + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
