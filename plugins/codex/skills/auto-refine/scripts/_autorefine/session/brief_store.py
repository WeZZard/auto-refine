"""Internal session brief (`<session_dir>/brief.json`) using two clean schemas: Prototype and Product."""

from __future__ import annotations

import os
from typing import Any

from _autorefine.common import load_json, save_json, slugify, utc_now_iso
from _autorefine.session.guidelines import guideline_matches_target
from _autorefine.session.source_lock import VALID_SOURCE_KINDS

BRIEF_SCHEMA_VERSION = 2


def _normalize_paths(raw_paths: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in raw_paths or []:
        s = str(raw or "").strip()
        if not s:
            continue
        norm = s if s.startswith(("http://", "https://")) else os.path.abspath(s)
        if norm not in out:
            out.append(norm)
    return out


def init_or_update_brief(
    brief_path: str,
    *,
    source_kind: str | None = None,
    source_paths: list[str] | None = None,
    self_reference: bool | None = None,
    instructions: list[str] | None = None,
    destination_name: str | None = None,
    project_path: str | None = None,
    destination_target: str | None = None,
    destination_platform: str | None = None,
    destination_version: str | None = None,
    named_references: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create or incrementally update `<session_dir>/brief.json` with Prototype / Product schemas."""
    now = utc_now_iso()
    existing: dict[str, Any] = load_json(brief_path) if os.path.isfile(brief_path) else {}

    prev_source = dict(existing.get("source") or {})
    prev_source_sig = (prev_source.get("kind"), tuple(prev_source.get("paths") or []), prev_source.get("self_reference"))

    resolved_paths = _normalize_paths(source_paths) if source_paths is not None else list(prev_source.get("paths") or [])
    if source_kind is not None:
        if source_kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"Invalid source_kind '{source_kind}'; expected one of {VALID_SOURCE_KINDS}")
        kind = source_kind
    elif prev_source.get("kind") in VALID_SOURCE_KINDS:
        kind = str(prev_source["kind"])
    else:
        kind = "prototype" if (resolved_paths and not self_reference) else "product"

    if kind == "prototype":
        source: dict[str, Any] = {
            "kind": "prototype",
            "paths": resolved_paths,
        }
        for lock_key in ("locked_path", "entry_path", "sha256", "locked_at"):
            if lock_key in prev_source:
                source[lock_key] = prev_source[lock_key]
    else:
        is_self = (
            bool(self_reference)
            if self_reference is not None
            else (bool(prev_source.get("self_reference", True)) if not resolved_paths else False)
        )
        if is_self:
            source = {"kind": "product", "self_reference": True}
        else:
            source = {
                "kind": "product",
                "self_reference": False,
                "paths": resolved_paths,
            }
        for lock_key in ("locked_path", "entry_path", "sha256", "locked_at"):
            if lock_key in prev_source:
                source[lock_key] = prev_source[lock_key]

    inst_list: list[dict[str, Any]] = [
        dict(item) for item in (existing.get("instructions") or []) if isinstance(item, dict)
    ]
    for raw_q in instructions or []:
        q = str(raw_q)
        if q.strip():
            inst_list.append({"sequence": len(inst_list) + 1, "quote": q, "added_at": now})

    prev_dest = dict(existing.get("destination") or {})
    prev_dest_sig = (
        str(prev_dest.get("platform") or "").strip(),
        str(prev_dest.get("version") or "").strip(),
    )

    platform_changed = (
        destination_platform is not None
        and bool(prev_dest.get("platform"))
        and slugify(destination_platform, "") != slugify(str(prev_dest.get("platform") or ""), "")
    )
    resolved_platform = (
        destination_platform.strip()
        if destination_platform is not None
        else str(prev_dest.get("platform") or "")
    )
    if destination_version is not None:
        resolved_version = destination_version.strip()
    elif platform_changed:
        resolved_version = ""
    else:
        resolved_version = str(prev_dest.get("version") or "")

    resolved_project = (
        os.path.abspath(project_path)
        if (project_path is not None and project_path.strip())
        else ("" if project_path is not None else str(prev_dest.get("project_path") or os.getcwd()))
    )
    resolved_name = (
        destination_name.strip()
        if destination_name is not None
        else str(prev_dest.get("name") or "")
    )
    resolved_target = (
        destination_target.strip()
        if destination_target is not None
        else str(prev_dest.get("target") or "")
    )

    destination: dict[str, Any] = {
        "kind": "product",
        "name": resolved_name,
        "project_path": resolved_project,
        "target": resolved_target,
        "platform": resolved_platform,
    }
    if resolved_version:
        destination["version"] = resolved_version

    new_dest_sig = (resolved_platform, resolved_version)
    target_changed = bool(any(prev_dest_sig) and prev_dest_sig != new_dest_sig)
    new_source_sig = (source.get("kind"), tuple(source.get("paths") or []), source.get("self_reference"))
    source_changed = bool(existing and prev_source_sig != new_source_sig)

    guidelines_list = [g for g in (existing.get("guidelines") or []) if isinstance(g, dict)]
    if target_changed:
        guidelines_list = [g for g in guidelines_list if guideline_matches_target(g, destination)]
    capabilities = None if (target_changed or source_changed) else existing.get("capabilities")

    refs: list[dict[str, Any]] = list(existing.get("named_references") or [])
    if named_references:
        by_name = {str(r.get("name") or ""): r for r in refs if isinstance(r, dict)}
        for ref in named_references:
            if isinstance(ref, dict) and str(ref.get("name") or "").strip():
                by_name[str(ref["name"]).strip()] = ref
        refs = list(by_name.values())

    brief: dict[str, Any] = {
        "schema_version": BRIEF_SCHEMA_VERSION,
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
        "source": source,
        "instructions": inst_list,
        "named_references": refs,
        "destination": destination,
        "guidelines": guidelines_list,
        "capabilities": capabilities,
    }
    save_json(brief_path, brief)
    return brief
