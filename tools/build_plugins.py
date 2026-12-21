#!/usr/bin/env python3
"""
Deterministic single-source-of-truth builder for auto-refine native plugins.

Reads `core/` (`plugin.meta.json`, `skill_manifest.json`, `assets/`, `scripts/`,
`references/`, `prompts/`, `adapters/`) and generates per-skill sliced bundles:
  - `plugins/antigravity/`
  - `plugins/claude-code/`
  - `plugins/codex/`
  - `.claude-plugin/marketplace.json`
  - `.agents/plugins/marketplace.json`

Use `--check` in CI and unit tests to fail if any generated file or mode bit
has drifted from `core/`.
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
EXEC_MODE_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
SCRIPT_EXTENSIONS = (".py", ".mjs", ".sh")


def measure_skill_body_bytes(skill_md: str) -> int:
    """Measure UTF-8 byte length of a SKILL.md body excluding YAML frontmatter."""
    if skill_md.startswith("---\n"):
        parts = skill_md.split("---\n", 2)
        if len(parts) == 3:
            return len(parts[2].strip().encode("utf-8"))
    return len(skill_md.strip().encode("utf-8"))


def enforce_skill_body_budget(skill_md: str, label: str, max_bytes: int = SKILL_BODY_MAX_BYTES) -> int:
    """Fail closed when a rendered SKILL.md body exceeds the cross-platform byte ceiling."""
    body_bytes = measure_skill_body_bytes(skill_md)
    if body_bytes > max_bytes:
        raise ValueError(f"{label} body is {body_bytes} bytes, exceeding strict limit of {max_bytes} bytes")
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
    mode = os.stat(path).st_mode
    if executable:
        os.chmod(path, mode | EXEC_MODE_BITS)
    else:
        os.chmod(path, mode & ~EXEC_MODE_BITS)


def write_json(path: str, payload: dict[str, Any]) -> None:
    write_text(path, json.dumps(payload, indent=2) + "\n")


def copy_file_normalized(src_file: str, dst_file: str, executable: bool | None = None) -> None:
    os.makedirs(os.path.dirname(dst_file), exist_ok=True)
    shutil.copy2(src_file, dst_file)
    mode = os.stat(dst_file).st_mode
    should_exec = executable if executable is not None else os.path.basename(dst_file).endswith(SCRIPT_EXTENSIONS)
    if should_exec:
        os.chmod(dst_file, mode | EXEC_MODE_BITS)
    else:
        os.chmod(dst_file, mode & ~EXEC_MODE_BITS)


def copy_dir_files(src_dir: str, dst_dir: str, executable: bool | None = None) -> None:
    os.makedirs(dst_dir, exist_ok=True)
    for name in sorted(os.listdir(src_dir)):
        if name in ("__pycache__", ".DS_Store") or name.endswith(".pyc"):
            continue
        src = os.path.join(src_dir, name)
        dst = os.path.join(dst_dir, name)
        if os.path.isdir(src):
            copy_dir_files(src, dst, executable=executable)
        else:
            copy_file_normalized(src, dst, executable=executable)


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


def _populate_sliced_skill(
    *,
    skill_name: str,
    spec: dict[str, Any],
    skill_dir: str,
    adapter: dict[str, Any],
    meta: dict[str, Any],
) -> None:
    prompts_dir = os.path.join(CORE_DIR, "prompts")
    scripts_dir = os.path.join(CORE_DIR, "scripts")
    refs_dir = os.path.join(CORE_DIR, "references")
    probes_dir = os.path.join(CORE_DIR, "probes")

    tmpl_text = read_text(os.path.join(prompts_dir, str(spec["prompt"])))
    label = f"plugins/{adapter['platform']}/skills/{skill_name}/SKILL.md"
    skill_md = render_template(
        tmpl_text,
        {
            "SCRIPT_ROOT_NOTE": adapter["script_root_note"],
            "SCRIPT_PREFIX": adapter["script_prefix"],
            "ASK_USER_NOTE": adapter["ask_user_note"],
            "ASK_PICKER_NOTE": adapter["ask_picker_note"],
            "PAIRED_DISPATCH_BLOCK": adapter["paired_dispatch_block"],
            "AUDITOR_DISPATCH_BLOCK": adapter["auditor_dispatch_block"],
        },
        label,
    )
    enforce_skill_body_budget(skill_md, label)
    write_text(os.path.join(skill_dir, "SKILL.md"), skill_md)

    for ref_rel in spec.get("references") or []:
        src_ref = os.path.join(refs_dir, ref_rel)
        if not os.path.isfile(src_ref):
            raise FileNotFoundError(f"Manifest reference missing for skill '{skill_name}': {src_ref}")
        copy_file_normalized(src_ref, os.path.join(skill_dir, "references", ref_rel), executable=False)

    dst_scripts = os.path.join(skill_dir, "scripts")
    for script_rel in spec.get("scripts") or []:
        src_script = os.path.join(scripts_dir, script_rel)
        if not os.path.isfile(src_script):
            raise FileNotFoundError(f"Manifest script missing for skill '{skill_name}': {src_script}")
        copy_file_normalized(src_script, os.path.join(dst_scripts, script_rel), executable=True)

    packages = list(spec.get("packages") or [])
    if packages:
        src_pkg_root = os.path.join(scripts_dir, "_autorefine")
        dst_pkg_root = os.path.join(dst_scripts, "_autorefine")
        copy_file_normalized(os.path.join(src_pkg_root, "__init__.py"), os.path.join(dst_pkg_root, "__init__.py"), executable=False)
        write_json(
            os.path.join(dst_pkg_root, "adapter_runtime.json"),
            {
                "platform": adapter["platform"],
                "read_image_tool": adapter["raw_read_image_tool"],
            },
        )
        for subpkg in packages:
            src_sub = os.path.join(src_pkg_root, subpkg)
            if not os.path.isdir(src_sub):
                raise FileNotFoundError(f"Manifest package missing for skill '{skill_name}': {src_sub}")
            copy_dir_files(src_sub, os.path.join(dst_pkg_root, subpkg), executable=False)

        # Each Python entrypoint launches `_autorefine/cli/<name>.py`; copy only the ones this skill ships.
        src_cli = os.path.join(src_pkg_root, "cli")
        dst_cli = os.path.join(dst_pkg_root, "cli")
        copy_file_normalized(os.path.join(src_cli, "__init__.py"), os.path.join(dst_cli, "__init__.py"), executable=False)
        for script_rel in spec.get("scripts") or []:
            if "/" in script_rel or not script_rel.endswith(".py"):
                continue
            src_cli_module = os.path.join(src_cli, script_rel)
            if not os.path.isfile(src_cli_module):
                raise FileNotFoundError(f"CLI module missing for entrypoint '{script_rel}': {src_cli_module}")
            copy_file_normalized(src_cli_module, os.path.join(dst_cli, script_rel), executable=False)

    if spec.get("include_probes") and os.path.isdir(probes_dir):
        copy_dir_files(probes_dir, os.path.join(skill_dir, "probes"), executable=False)

    if adapter["platform"] == "codex":
        c_iface = spec.get("codex_interface") or {}
        if c_iface.get("from_plugin_meta"):
            d_name = meta["displayName"]
            s_desc = meta["shortDescription"]
            d_prompt = meta["suggestedPrompts"][0]
        else:
            d_name = c_iface["display_name"]
            s_desc = c_iface["short_description"]
            d_prompt = c_iface["default_prompt"]
        write_text(
            os.path.join(skill_dir, "agents", "openai.yaml"),
            "\n".join(
                [
                    "interface:",
                    f'  display_name: "{d_name}"',
                    f'  short_description: "{s_desc}"',
                    f'  default_prompt: "{d_prompt}"',
                    "",
                ]
            ),
        )


def build_into(target_root: str) -> None:
    meta = read_json(os.path.join(CORE_DIR, "plugin.meta.json"))
    manifest = read_json(os.path.join(CORE_DIR, "skill_manifest.json"))
    prompts_dir = os.path.join(CORE_DIR, "prompts")
    assets_dir = os.path.join(CORE_DIR, "assets")

    agent_specs: list[dict[str, str]] = list(manifest.get("agents") or [])
    skill_specs: dict[str, dict[str, Any]] = dict(manifest.get("skills") or {})

    def _render_agent_body(prompt_name: str, adapter: dict[str, Any], agent_name: str) -> str:
        raw = read_text(os.path.join(prompts_dir, prompt_name))
        return render_template(raw, {"READ_IMAGE_TOOL": adapter["read_image_tool"]}, f"{agent_name} ({adapter['platform']})")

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
    copy_file_normalized(os.path.join(assets_dir, "logo.svg"), os.path.join(agy_root, "assets", "logo.svg"), executable=False)
    for ag in agent_specs:
        ag_name = ag["name"]
        ag_fm = agy_adapter["agents"][ag_name]["frontmatter"]
        ag_body = _render_agent_body(ag["prompt"], agy_adapter, ag_name)
        write_text(os.path.join(agy_root, "agents", f"{ag_name}.md"), format_frontmatter(ag_fm) + ag_body)
    for sk_name, sk_spec in skill_specs.items():
        _populate_sliced_skill(
            skill_name=sk_name,
            spec=sk_spec,
            skill_dir=os.path.join(agy_root, "skills", sk_name),
            adapter=agy_adapter,
            meta=meta,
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
    copy_file_normalized(os.path.join(assets_dir, "icon.png"), os.path.join(cc_root, ".claude-plugin", "icon.png"), executable=False)
    for ag in agent_specs:
        ag_name = ag["name"]
        ag_fm = cc_adapter["agents"][ag_name]["frontmatter"]
        ag_body = _render_agent_body(ag["prompt"], cc_adapter, ag_name)
        write_text(os.path.join(cc_root, "agents", f"{ag_name}.md"), format_frontmatter(ag_fm) + ag_body)
    for sk_name, sk_spec in skill_specs.items():
        _populate_sliced_skill(
            skill_name=sk_name,
            spec=sk_spec,
            skill_dir=os.path.join(cc_root, "skills", sk_name),
            adapter=cc_adapter,
            meta=meta,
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
    copy_file_normalized(os.path.join(assets_dir, "icon.png"), os.path.join(codex_root, "assets", "icon.png"), executable=False)
    copy_file_normalized(os.path.join(assets_dir, "logo.svg"), os.path.join(codex_root, "assets", "logo.svg"), executable=False)

    for sk_name, sk_spec in skill_specs.items():
        _populate_sliced_skill(
            skill_name=sk_name,
            spec=sk_spec,
            skill_dir=os.path.join(codex_root, "skills", sk_name),
            adapter=codex_adapter,
            meta=meta,
        )

    codex_ar_refs = os.path.join(codex_root, "skills", "auto-refine", "references")
    for ag in agent_specs:
        ag_name = ag["name"]
        toml_meta = codex_adapter["agents"][ag_name]["toml"]
        ag_body = _render_agent_body(ag["prompt"], codex_adapter, ag_name)
        toml_content = "\n".join(
            [
                f'name = "{toml_escape_basic(toml_meta["name"])}"',
                f'description = "{toml_escape_basic(toml_meta["description"])}"',
                f'model_reasoning_effort = "{toml_escape_basic(toml_meta["model_reasoning_effort"])}"',
                f'sandbox_mode = "{toml_escape_basic(toml_meta["sandbox_mode"])}"',
                f"developer_instructions = {toml_escape_multiline(ag_body)}",
                "",
            ]
        )
        write_text(os.path.join(codex_root, "codex-agents", f"{ag_name}.toml"), toml_content)
        title = " ".join(part.capitalize() for part in ag_name.split("-"))
        write_text(os.path.join(codex_ar_refs, f"{ag_name}-prompt.md"), f"# {title} Subagent Prompt\n\n{ag_body}")

    # 4. Root Marketplace manifests
    write_json(
        os.path.join(target_root, ".claude-plugin", "marketplace.json"),
        {
            "name": meta["name"],
            "owner": {"name": meta["author"]["name"]},
            "description": meta["description"],
            "plugins": [{"name": meta["name"], "source": "./plugins/claude-code", "description": meta["description"]}],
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
                    "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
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
