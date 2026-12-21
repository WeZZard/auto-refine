"""Internal session brief (`<session_dir>/brief.json`) persistence and chronological instructions."""

from __future__ import annotations

import os
from typing import Any

from _autorefine.common import load_json, save_json, slugify, utc_now_iso
from _autorefine.session.guidelines import guideline_matches_target
from _autorefine.session.source_lock import VALID_SOURCE_KINDS


def init_or_update_brief(
    brief_path: str,
    *,
    source_kind: str | None = None,
    source_platform: str | None = None,
    source_label: str | None = None,
    source_path: str | None = None,
    self_reference: bool | None = None,
    scenarios_path: str | None = None,
    instructions: list[str] | None = None,
    target_platform: str | None = None,
    target_version: str | None = None,
    ui_technology: str | None = None,
    target_label: str | None = None,
    project_path: str | None = None,
    created_from_scratch: bool | None = None,
    scenario_launch_template: str | None = None,
    named_references: list[dict[str, Any]] | None = None,
    previous_session_dir: str | None = None,
) -> dict[str, Any]:
    """Create or incrementally update `<session_dir>/brief.json` preserving instruction chronology."""
    now = utc_now_iso()
    existing: dict[str, Any] = load_json(brief_path) if os.path.isfile(brief_path) else {}

    prod_a: dict[str, Any] = dict(existing.get("product_a") or {})
    prev_a_sig = (prod_a.get("kind"), prod_a.get("platform"), prod_a.get("self_reference"))
    if self_reference is not None:
        prod_a["self_reference"] = bool(self_reference)
    elif "self_reference" not in prod_a:
        prod_a["self_reference"] = source_kind in (None, "app") and not source_path
    if source_kind:
        if source_kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"Invalid source_kind '{source_kind}'; expected one of {VALID_SOURCE_KINDS}")
        prod_a["kind"] = source_kind
    else:
        prod_a.setdefault("kind", "app" if prod_a.get("self_reference") else "html_wireframe")
    if source_platform is not None:
        prod_a["platform"] = source_platform.strip()
    if source_label is not None:
        prod_a["label"] = source_label.strip()
    else:
        prod_a.setdefault("label", "your app" if prod_a.get("self_reference") else "your wireframe")
    if source_path is not None:
        prod_a["source_path"] = os.path.abspath(source_path) if source_path.strip() else ""
    if scenarios_path is not None:
        prod_a["scenarios_path"] = os.path.abspath(scenarios_path) if scenarios_path.strip() else ""

    inst_list: list[dict[str, Any]] = [dict(item) for item in (existing.get("instructions") or []) if isinstance(item, dict)]
    for raw_q in instructions or []:
        q = str(raw_q)
        if q.strip():
            inst_list.append({"sequence": len(inst_list) + 1, "quote": q, "added_at": now})

    prev_target = dict(existing.get("product_b_target") or {})
    prev_b_sig = (
        str(prev_target.get("platform") or "").strip(),
        str(prev_target.get("version") or "").strip(),
        str(prev_target.get("ui_technology") or "").strip(),
    )

    target_b: dict[str, Any] = dict(prev_target)
    platform_changed = (
        target_platform is not None
        and bool(prev_target.get("platform"))
        and slugify(target_platform, "") != slugify(str(prev_target.get("platform") or ""), "")
    )
    if target_platform is not None:
        target_b["platform"] = target_platform.strip()
    else:
        target_b.setdefault("platform", "")
    if target_version is not None:
        target_b["version"] = target_version.strip()
    elif platform_changed:
        target_b["version"] = ""
    else:
        target_b.setdefault("version", "")
    if ui_technology is not None:
        target_b["ui_technology"] = ui_technology.strip()
    elif platform_changed:
        target_b["ui_technology"] = ""
    else:
        target_b.setdefault("ui_technology", "")
    if target_label is not None:
        target_b["label"] = target_label.strip()
    else:
        target_b.setdefault("label", "your app")

    new_b_sig = (target_b["platform"], target_b["version"], target_b["ui_technology"])
    target_changed = bool(any(prev_b_sig) and prev_b_sig != new_b_sig)
    source_changed = bool(existing and prev_a_sig != (prod_a.get("kind"), prod_a.get("platform"), prod_a.get("self_reference")))

    guidelines_list = [g for g in (existing.get("guidelines") or []) if isinstance(g, dict)]
    if target_changed:
        guidelines_list = [g for g in guidelines_list if guideline_matches_target(g, target_b)]
    capabilities = None if (target_changed or source_changed) else existing.get("capabilities")

    proj_b: dict[str, Any] = dict(existing.get("product_b_project") or {})
    if project_path is not None:
        proj_b["path"] = os.path.abspath(project_path) if project_path.strip() else ""
    else:
        proj_b.setdefault("path", os.getcwd())
    if created_from_scratch is not None:
        proj_b["created_from_scratch"] = bool(created_from_scratch)
    else:
        proj_b.setdefault("created_from_scratch", False)
    if scenario_launch_template is not None:
        proj_b["scenario_launch_template"] = scenario_launch_template
    else:
        proj_b.setdefault("scenario_launch_template", "")

    refs: list[dict[str, Any]] = list(existing.get("named_references") or [])
    if named_references:
        by_name = {str(r.get("name") or ""): r for r in refs if isinstance(r, dict)}
        for ref in named_references:
            if isinstance(ref, dict) and str(ref.get("name") or "").strip():
                by_name[str(ref["name"]).strip()] = ref
        refs = list(by_name.values())

    brief: dict[str, Any] = {
        "schema_version": 1,
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
        "product_a": prod_a,
        "instructions": inst_list,
        "named_references": refs,
        "product_b_target": target_b,
        "product_b_project": proj_b,
        "guidelines": guidelines_list,
        "capabilities": capabilities,
        "previous_session_dir": (
            os.path.abspath(previous_session_dir) if previous_session_dir else existing.get("previous_session_dir")
        ),
    }
    save_json(brief_path, brief)
    return brief
