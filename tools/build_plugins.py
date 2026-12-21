#!/usr/bin/env python3
"""
Deterministic single-source-of-truth builder for auto-refine native plugins.

Reads `core/` (`plugin.meta.json`, `assets/`, `scripts/`, `references/`,
`prompts/`, `adapters/`) and generates:
  - `plugins/antigravity/`
  - `plugins/claude-code/`
  - `plugins/codex/`
  - `.claude-plugin/marketplace.json`
  - `.agents/plugins/marketplace.json`

Use `--check` in CI and unit tests to fail if any generated file has drifted
from `core/`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from typing import Any

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CORE_DIR = os.path.join(REPO_ROOT, "core")

PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")
SKILL_BODY_MAX_BYTES = 24000


def measure_skill_body_bytes(skill_md: str) -> int:
    """Measure UTF-8 byte length of a SKILL.md body excluding YAML frontmatter."""
    if skill_md.startswith("---\n"):
        parts = skill_md.split("---\n", 2)
        if len(parts) == 3:
            return len(parts[2].strip().encode("utf-8"))
    return len(skill_md.strip().encode("utf-8"))


def enforce_skill_body_budget(
    skill_md: str,
    label: str,
    max_bytes: int = SKILL_BODY_MAX_BYTES,
) -> int:
    """Fail closed when a rendered SKILL.md body exceeds the cross-platform byte ceiling."""
    body_bytes = measure_skill_body_bytes(skill_md)
    if body_bytes > max_bytes:
        raise ValueError(
            f"{label} body is {body_bytes} bytes, exceeding strict limit of {max_bytes} bytes"
        )
    return body_bytes


def read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def read_json(path: str) -> dict[str, Any]:
    return json.loads(read_text(path))


def write_text(path: str, content: str, executable: bool = False) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    if executable:
        mode = os.stat(path).st_mode
        os.chmod(path, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def write_json(path: str, payload: dict[str, Any]) -> None:
    write_text(path, json.dumps(payload, indent=2) + "\n")


EXEC_MODE_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
SCRIPT_EXTENSIONS = (".py", ".mjs", ".sh")


def copy_dir_files(src_dir: str, dst_dir: str, executable: bool = False) -> None:
    os.makedirs(dst_dir, exist_ok=True)
    for name in sorted(os.listdir(src_dir)):
        if name in ("__pycache__", ".DS_Store") or name.endswith(".pyc"):
            continue
        src = os.path.join(src_dir, name)
        dst = os.path.join(dst_dir, name)
        if os.path.isdir(src):
            copy_dir_files(src, dst, executable=executable)
        else:
            shutil.copy2(src, dst)
            mode = os.stat(dst).st_mode
            if executable or name.endswith(SCRIPT_EXTENSIONS):
                os.chmod(dst, mode | EXEC_MODE_BITS)
            else:
                os.chmod(dst, mode & ~EXEC_MODE_BITS)


def render_template(template_text: str, mapping: dict[str, str], label: str) -> str:
    rendered = template_text
    for key, val in mapping.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", val)
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unreplaced template placeholders in {label}: {sorted(set(leftover))}")
    return rendered


def format_frontmatter(fields: dict[str, Any]) -> str:
    lines = ["---"]
    for key, val in fields.items():
        if isinstance(val, bool):
            lines.append(f"{key}: {'true' if val else 'false'}")
        elif isinstance(val, str):
            if len(val) > 78:
                lines.append(f"{key}: >-")
                lines.append("  " + " ".join(val.split()))
            else:
                lines.append(f"{key}: {val}")
        else:
            lines.append(f"{key}: {json.dumps(val)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n"


def toml_escape_basic(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def toml_escape_multiline(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    return f'"""\n{escaped.rstrip()}\n"""'


def build_into(target_root: str) -> None:
    meta = read_json(os.path.join(CORE_DIR, "plugin.meta.json"))
    skill_tmpl = read_text(os.path.join(CORE_DIR, "prompts", "auto-refine.skill.md"))
    capture_tmpl_path = os.path.join(CORE_DIR, "prompts", "ui-capture.skill.md")
    capture_tmpl = read_text(capture_tmpl_path) if os.path.isfile(capture_tmpl_path) else None
    preflight_tmpl = read_text(os.path.join(CORE_DIR, "prompts", "preflight.skill.md"))
    auditor_tmpl = read_text(os.path.join(CORE_DIR, "prompts", "visual-auditor.body.md"))

    scripts_dir = os.path.join(CORE_DIR, "scripts")
    refs_dir = os.path.join(CORE_DIR, "references")
    assets_dir = os.path.join(CORE_DIR, "assets")
    probes_dir = os.path.join(CORE_DIR, "probes")

    def render_skill_text(tmpl: str, adapter: dict[str, Any], label: str) -> str:
        return render_template(
            tmpl,
            {
                "SCRIPT_ROOT_NOTE": adapter["script_root_note"],
                "SCRIPT_PREFIX": adapter["script_prefix"],
                "ASK_USER_NOTE": adapter["ask_user_note"],
                "ASK_PICKER_NOTE": adapter["ask_picker_note"],
                "AUDITOR_DISPATCH_BLOCK": adapter["auditor_dispatch_block"],
            },
            label,
        )

    def populate_skill_dir(skill_dir: str, skill_md: str, label: str) -> None:
        enforce_skill_body_budget(skill_md, label)
        write_text(os.path.join(skill_dir, "SKILL.md"), skill_md)
        copy_dir_files(refs_dir, os.path.join(skill_dir, "references"))
        copy_dir_files(scripts_dir, os.path.join(skill_dir, "scripts"))
        if os.path.isdir(probes_dir):
            copy_dir_files(probes_dir, os.path.join(skill_dir, "probes"))

    def render_skill(adapter: dict[str, Any]) -> str:
        return render_skill_text(skill_tmpl, adapter, f"skill auto-refine ({adapter['platform']})")

    def render_capture_skill(adapter: dict[str, Any]) -> str:
        assert capture_tmpl is not None
        return render_skill_text(capture_tmpl, adapter, f"skill ui-capture ({adapter['platform']})")

    def render_preflight_skill(adapter: dict[str, Any]) -> str:
        return render_skill_text(preflight_tmpl, adapter, f"skill preflight ({adapter['platform']})")

    def render_auditor_body(adapter: dict[str, Any]) -> str:
        return render_template(
            auditor_tmpl,
            {"READ_IMAGE_TOOL": adapter["read_image_tool"]},
            f"auditor ({adapter['platform']})",
        )

    # 1. Antigravity plugin
    agy_adapter = read_json(os.path.join(CORE_DIR, "adapters", "antigravity.json"))
    agy_root = os.path.join(target_root, "plugins", "antigravity")
    write_json(
        os.path.join(agy_root, ".antigravity-plugin", "plugin.json"),
        {
            "name": meta["name"],
            "displayName": meta["displayName"],
            "version": meta["version"],
            "description": meta["description"],
            "logo": "assets/logo.svg",
            "author": meta["author"],
            "homepage": meta["homepage"],
            "repository": meta["repository"],
            "license": meta["license"],
            "keywords": meta["keywords"],
            "suggestedPrompts": meta["suggestedPrompts"],
        },
    )
    os.makedirs(os.path.join(agy_root, "assets"), exist_ok=True)
    shutil.copy2(os.path.join(assets_dir, "logo.svg"), os.path.join(agy_root, "assets", "logo.svg"))
    write_text(
        os.path.join(agy_root, "agents", "visual-auditor.md"),
        format_frontmatter(agy_adapter["auditor_frontmatter"]) + render_auditor_body(agy_adapter),
    )
    agy_skill = os.path.join(agy_root, "skills", "auto-refine")
    populate_skill_dir(agy_skill, render_skill(agy_adapter), "plugins/antigravity/skills/auto-refine/SKILL.md")
    populate_skill_dir(
        os.path.join(agy_root, "skills", "preflight"),
        render_preflight_skill(agy_adapter),
        "plugins/antigravity/skills/preflight/SKILL.md",
    )
    if capture_tmpl is not None:
        populate_skill_dir(
            os.path.join(agy_root, "skills", "ui-capture"),
            render_capture_skill(agy_adapter),
            "plugins/antigravity/skills/ui-capture/SKILL.md",
        )

    # 2. Claude Code plugin
    cc_adapter = read_json(os.path.join(CORE_DIR, "adapters", "claude-code.json"))
    cc_root = os.path.join(target_root, "plugins", "claude-code")
    write_json(
        os.path.join(cc_root, ".claude-plugin", "plugin.json"),
        {
            "name": meta["name"],
            "version": meta["version"],
            "description": meta["description"],
            "author": meta["author"],
            "homepage": meta["homepage"],
            "repository": meta["repository"],
            "license": meta["license"],
            "keywords": meta["keywords"],
        },
    )
    shutil.copy2(
        os.path.join(assets_dir, "icon.png"),
        os.path.join(cc_root, ".claude-plugin", "icon.png"),
    )
    write_text(
        os.path.join(cc_root, "agents", "visual-auditor.md"),
        format_frontmatter(cc_adapter["auditor_frontmatter"]) + render_auditor_body(cc_adapter),
    )
    cc_skill = os.path.join(cc_root, "skills", "auto-refine")
    populate_skill_dir(cc_skill, render_skill(cc_adapter), "plugins/claude-code/skills/auto-refine/SKILL.md")
    populate_skill_dir(
        os.path.join(cc_root, "skills", "preflight"),
        render_preflight_skill(cc_adapter),
        "plugins/claude-code/skills/preflight/SKILL.md",
    )
    if capture_tmpl is not None:
        populate_skill_dir(
            os.path.join(cc_root, "skills", "ui-capture"),
            render_capture_skill(cc_adapter),
            "plugins/claude-code/skills/ui-capture/SKILL.md",
        )

    # 3. OpenAI Codex plugin
    codex_adapter = read_json(os.path.join(CORE_DIR, "adapters", "codex.json"))
    codex_root = os.path.join(target_root, "plugins", "codex")
    write_json(
        os.path.join(codex_root, ".codex-plugin", "plugin.json"),
        {
            "name": meta["name"],
            "version": meta["version"],
            "description": meta["description"],
            "author": meta["author"],
            "homepage": meta["homepage"],
            "repository": meta["repository"],
            "license": meta["license"],
            "keywords": meta["keywords"],
            "skills": "./skills/",
            "interface": {
                "displayName": meta["displayName"],
                "shortDescription": meta["shortDescription"],
                "longDescription": meta["longDescription"],
                "developerName": meta["author"]["name"],
                "category": meta["category"],
                "capabilities": ["Interactive", "Read", "Write"],
                "websiteURL": meta["homepage"],
                "defaultPrompt": meta["suggestedPrompts"],
                "brandColor": meta["brandColor"],
                "composerIcon": "./assets/logo.svg",
                "logo": "./assets/icon.png",
            },
        },
    )
    os.makedirs(os.path.join(codex_root, "assets"), exist_ok=True)
    shutil.copy2(os.path.join(assets_dir, "icon.png"), os.path.join(codex_root, "assets", "icon.png"))
    shutil.copy2(os.path.join(assets_dir, "logo.svg"), os.path.join(codex_root, "assets", "logo.svg"))

    codex_auditor_body = render_auditor_body(codex_adapter)
    toml_meta = codex_adapter["auditor_toml"]
    toml_content = "\n".join(
        [
            f'name = "{toml_escape_basic(toml_meta["name"])}"',
            f'description = "{toml_escape_basic(toml_meta["description"])}"',
            f'model_reasoning_effort = "{toml_escape_basic(toml_meta["model_reasoning_effort"])}"',
            f'sandbox_mode = "{toml_escape_basic(toml_meta["sandbox_mode"])}"',
            f"developer_instructions = {toml_escape_multiline(codex_auditor_body)}",
            "",
        ]
    )
    write_text(os.path.join(codex_root, "codex-agents", "visual-auditor.toml"), toml_content)

    codex_skill = os.path.join(codex_root, "skills", "auto-refine")
    populate_skill_dir(codex_skill, render_skill(codex_adapter), "plugins/codex/skills/auto-refine/SKILL.md")
    write_text(
        os.path.join(codex_skill, "agents", "openai.yaml"),
        "\n".join(
            [
                "interface:",
                f'  display_name: "{meta["displayName"]}"',
                f'  short_description: "{meta["shortDescription"]}"',
                f'  default_prompt: "{meta["suggestedPrompts"][0]}"',
                "",
            ]
        ),
    )
    write_text(
        os.path.join(codex_skill, "references", "visual-auditor-prompt.md"),
        "# Visual Auditor Subagent Prompt\n\n" + codex_auditor_body,
    )
    codex_preflight_skill = os.path.join(codex_root, "skills", "preflight")
    populate_skill_dir(
        codex_preflight_skill,
        render_preflight_skill(codex_adapter),
        "plugins/codex/skills/preflight/SKILL.md",
    )
    write_text(
        os.path.join(codex_preflight_skill, "agents", "openai.yaml"),
        "\n".join(
            [
                "interface:",
                '  display_name: "Preflight"',
                '  short_description: "Detect and initialize the test execution environment before auto-refine records."',
                '  default_prompt: "Check and prepare the test execution environment for auto-refine."',
                "",
            ]
        ),
    )
    if capture_tmpl is not None:
        codex_capture_skill = os.path.join(codex_root, "skills", "ui-capture")
        populate_skill_dir(
            codex_capture_skill,
            render_capture_skill(codex_adapter),
            "plugins/codex/skills/ui-capture/SKILL.md",
        )
        write_text(
            os.path.join(codex_capture_skill, "agents", "openai.yaml"),
            "\n".join(
                [
                    "interface:",
                    '  display_name: "UI Capture"',
                    '  short_description: "Run UI tests with synchronized video capture and runtime probe instrumentation."',
                    '  default_prompt: "Execute UI tests with probe instrumentation and write synchronized run artifacts."',
                    "",
                ]
            ),
        )

    # 4. Root Marketplace manifests
    write_json(
        os.path.join(target_root, ".claude-plugin", "marketplace.json"),
        {
            "name": meta["name"],
            "owner": {"name": meta["author"]["name"]},
            "description": meta["description"],
            "plugins": [
                {
                    "name": meta["name"],
                    "source": "./plugins/claude-code",
                    "description": meta["description"],
                }
            ],
        },
    )
    write_json(
        os.path.join(target_root, ".agents", "plugins", "marketplace.json"),
        {
            "name": meta["name"],
            "interface": {"displayName": meta["displayName"]},
            "plugins": [
                {
                    "name": meta["name"],
                    "source": {"source": "local", "path": "./plugins/codex"},
                    "policy": {
                        "installation": "AVAILABLE",
                        "authentication": "ON_INSTALL",
                    },
                    "category": meta["category"],
                }
            ],
        },
    )


def collect_managed_files(root: str) -> dict[str, tuple[bytes, bool]]:
    managed_rel_paths = [
        os.path.join("plugins"),
        os.path.join(".claude-plugin", "marketplace.json"),
        os.path.join(".agents", "plugins", "marketplace.json"),
    ]
    files: dict[str, tuple[bytes, bool]] = {}
    for rel in managed_rel_paths:
        full = os.path.join(root, rel)
        if os.path.isfile(full):
            is_exec = bool(os.stat(full).st_mode & EXEC_MODE_BITS)
            with open(full, "rb") as fh:
                files[rel] = (fh.read(), is_exec)
        elif os.path.isdir(full):
            for dirpath, _, filenames in os.walk(full):
                for fn in filenames:
                    if fn == ".DS_Store" or "__pycache__" in dirpath:
                        continue
                    fp = os.path.join(dirpath, fn)
                    rel_fp = os.path.relpath(fp, root)
                    is_exec = bool(os.stat(fp).st_mode & EXEC_MODE_BITS)
                    with open(fp, "rb") as fh:
                        files[rel_fp] = (fh.read(), is_exec)
    return files


def check_drift(repo_root: str) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        build_into(tmp)
        expected = collect_managed_files(tmp)
        actual = collect_managed_files(repo_root)

    diffs: list[str] = []
    for path in sorted(set(expected) | set(actual)):
        if path not in actual:
            diffs.append(f"MISSING: {path}")
        elif path not in expected:
            diffs.append(f"EXTRA:   {path}")
        elif expected[path][0] != actual[path][0]:
            diffs.append(f"DRIFT:   {path}")
        elif expected[path][1] != actual[path][1]:
            diffs.append(
                f"MODE:    {path} (expected executable={expected[path][1]}, got executable={actual[path][1]})"
            )
    return diffs


def apply_build(repo_root: str) -> None:
    plugins_dir = os.path.join(repo_root, "plugins")
    if os.path.exists(plugins_dir):
        shutil.rmtree(plugins_dir)
    build_into(repo_root)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build or drift-check native auto-refine plugins.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify committed plugin outputs match core/ without modifying the repo.",
    )
    args = parser.parse_args()

    if args.check:
        diffs = check_drift(REPO_ROOT)
        if diffs:
            print("Plugin build drift detected:\n" + "\n".join(diffs), file=sys.stderr)
            return 1
        print("OK: all generated plugins and marketplace manifests match core/.")
        return 0

    apply_build(REPO_ROOT)
    print("Generated plugins/antigravity, plugins/claude-code, plugins/codex, and root marketplaces.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
