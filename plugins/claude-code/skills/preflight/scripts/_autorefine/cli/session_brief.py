"""Command-line interface for internal session brief, source locking, guidelines, and capability gates."""

from __future__ import annotations

import argparse
import json
import os
import sys

from _autorefine.common import load_json, nearest_existing_dir, save_json, utc_now_iso
from _autorefine.session import (
    VALID_SOURCE_KINDS,
    check_session_capabilities,
    guideline_matches_target,
    init_or_update_brief,
    lock_source_artifact,
    save_guideline_page,
)


def cmd_init(args: argparse.Namespace) -> int:
    brief_path = args.brief or os.path.join(args.session_dir, "brief.json")
    refs = json.loads(args.named_references_json) if args.named_references_json else None
    all_instructions: list[str] = list(args.instruction or [])
    for fpath in args.instruction_file or []:
        with open(fpath, "r", encoding="utf-8") as fh:
            all_instructions.append(fh.read().strip())
    brief = init_or_update_brief(
        brief_path,
        source_kind=args.source_kind,
        source_platform=args.source_platform,
        source_label=args.source_label,
        source_path=args.source_path,
        self_reference=args.self_reference if args.self_reference else (False if args.source_path else None),
        scenarios_path=args.scenarios_path,
        instructions=all_instructions,
        target_platform=args.target_platform,
        target_version=args.target_version,
        ui_technology=args.ui_technology,
        target_label=args.target_label,
        project_path=args.project_path,
        created_from_scratch=True if args.created_from_scratch else None,
        scenario_launch_template=args.scenario_launch_template,
        named_references=refs,
        previous_session_dir=args.previous_session_dir,
    )
    print(json.dumps({"brief_path": os.path.abspath(brief_path), "brief": brief}, indent=2))
    return 0


def cmd_lock_source(args: argparse.Namespace) -> int:
    session_dir = os.path.abspath(args.session_dir)
    brief_path = os.path.join(session_dir, "brief.json")
    brief = load_json(brief_path) if os.path.isfile(brief_path) else {}
    prod_a = dict(brief.get("product_a") or {})
    source_path = args.source_path or prod_a.get("source_path")
    if not source_path:
        raise SystemExit("--source-path is required (or initialize brief.json with --source-path first)")
    kind = args.kind or prod_a.get("kind") or "html_wireframe"
    label = args.label or prod_a.get("label") or ""
    self_ref = bool(args.self_reference or prod_a.get("self_reference", False))

    lock_meta = lock_source_artifact(
        session_dir=session_dir,
        source_path=source_path,
        kind=kind,
        label=label,
        self_reference=self_ref,
        git_commit=args.git_commit,
        force=args.force,
    )
    prod_a.update(
        {
            "kind": lock_meta["kind"],
            "label": lock_meta["label"],
            "self_reference": lock_meta["self_reference"],
            "source_path": lock_meta["source_path"],
            "locked_path": lock_meta["locked_path"],
            "entry_path": lock_meta["entry_path"],
            "sha256": lock_meta["sha256"],
            "git_commit": lock_meta.get("git_commit"),
            "locked_at": lock_meta["locked_at"],
        }
    )
    brief["product_a"] = prod_a
    brief["updated_at"] = utc_now_iso()
    if os.path.isfile(brief_path) or args.update_brief:
        brief.setdefault("schema_version", 1)
        brief.setdefault("created_at", brief["updated_at"])
        brief.setdefault("instructions", [])
        brief.setdefault("named_references", [])
        brief.setdefault("product_b_target", {})
        brief.setdefault("product_b_project", {})
        brief.setdefault("guidelines", [])
        save_json(brief_path, brief)
    print(json.dumps(lock_meta, indent=2))
    return 0


def cmd_save_guideline(args: argparse.Namespace) -> int:
    if args.content_file:
        with open(args.content_file, "r", encoding="utf-8") as fh:
            content = fh.read()
    elif args.content is not None:
        content = args.content
    else:
        content = sys.stdin.read()

    entry = save_guideline_page(
        guidelines_root=args.guidelines_root,
        platform=args.platform,
        version=args.version,
        title=args.title,
        url=args.url,
        content=content,
        ui_technology=args.ui_technology,
        slug=args.slug,
    )
    if args.session_dir:
        brief_path = os.path.join(os.path.abspath(args.session_dir), "brief.json")
        if os.path.isfile(brief_path):
            brief = load_json(brief_path)
            target_b = brief.get("product_b_target") or {}
            if not guideline_matches_target(entry, target_b):
                raise ValueError(
                    f"Guideline ({entry['platform']} {entry['version']} {entry['ui_technology']}) "
                    f"does not match active brief target ({target_b.get('platform')} {target_b.get('version')} {target_b.get('ui_technology')})."
                )
            guidelines = [g for g in (brief.get("guidelines") or []) if isinstance(g, dict) and g.get("slug") != entry["slug"]]
            guidelines.append(entry)
            brief["guidelines"] = guidelines
            brief["updated_at"] = utc_now_iso()
            save_json(brief_path, brief)
    print(json.dumps(entry, indent=2))
    return 0


def cmd_check_capabilities(args: argparse.Namespace) -> int:
    brief_path = args.brief or os.path.join(args.session_dir, "brief.json")
    brief = load_json(brief_path)
    raw_ws = args.workspace_dir or (brief.get("product_b_project") or {}).get("path") or os.getcwd()
    res = check_session_capabilities(brief, workspace_dir=nearest_existing_dir(raw_ws), skip_live_doctor=args.skip_live_doctor)
    brief["capabilities"] = res
    brief["updated_at"] = utc_now_iso()
    save_json(brief_path, brief)
    print(json.dumps(res, indent=2))
    return 0 if res["ready"] else 12


def cmd_show(args: argparse.Namespace) -> int:
    brief_path = args.brief or os.path.join(args.session_dir, "brief.json")
    print(json.dumps(load_json(brief_path), indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage internal session brief.json, locked source snapshots, versioned guidelines, and capability gates."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create or update <session_dir>/brief.json.")
    p_init.add_argument("--session-dir", default=".")
    p_init.add_argument("--brief", default=None)
    p_init.add_argument("--source-kind", choices=list(VALID_SOURCE_KINDS), default=None)
    p_init.add_argument("--source-platform", default=None)
    p_init.add_argument("--source-label", default=None)
    p_init.add_argument("--source-path", default=None)
    p_init.add_argument("--self-reference", action="store_true")
    p_init.add_argument("--scenarios-path", default=None)
    p_init.add_argument("--instruction", action="append", default=[])
    p_init.add_argument("--instruction-file", action="append", default=[])
    p_init.add_argument("--target-platform", default=None)
    p_init.add_argument("--target-version", default=None)
    p_init.add_argument("--ui-technology", default=None)
    p_init.add_argument("--target-label", default=None)
    p_init.add_argument("--project-path", default=None)
    p_init.add_argument("--created-from-scratch", action="store_true")
    p_init.add_argument("--scenario-launch-template", default=None)
    p_init.add_argument("--named-references-json", default=None)
    p_init.add_argument("--previous-session-dir", default=None)
    p_init.set_defaults(func=cmd_init)

    p_lock = sub.add_parser("lock-source", help="Copy and lock source artifact into <session_dir>/product-a/snapshot.")
    p_lock.add_argument("--session-dir", required=True)
    p_lock.add_argument("--source-path", default=None)
    p_lock.add_argument("--kind", choices=list(VALID_SOURCE_KINDS), default=None)
    p_lock.add_argument("--label", default="")
    p_lock.add_argument("--self-reference", action="store_true")
    p_lock.add_argument("--git-commit", default=None)
    p_lock.add_argument("--force", action="store_true")
    p_lock.add_argument("--update-brief", action="store_true")
    p_lock.set_defaults(func=cmd_lock_source)

    p_guide = sub.add_parser("save-guideline", help="Save retrieved vendor design guideline page with metadata and hash.")
    p_guide.add_argument("--guidelines-root", default=".auto-refine/guidelines")
    p_guide.add_argument("--session-dir", default=None)
    p_guide.add_argument("--platform", required=True)
    p_guide.add_argument("--version", default="current")
    p_guide.add_argument("--ui-technology", default="")
    p_guide.add_argument("--title", required=True)
    p_guide.add_argument("--url", required=True)
    p_guide.add_argument("--slug", default="")
    p_guide.add_argument("--content", default=None)
    p_guide.add_argument("--content-file", default=None)
    p_guide.set_defaults(func=cmd_save_guideline)

    p_cap = sub.add_parser("check-capabilities", help="Fail-closed driver and recorder check for source and target.")
    p_cap.add_argument("--session-dir", default=".")
    p_cap.add_argument("--brief", default=None)
    p_cap.add_argument("--workspace-dir", default=None)
    p_cap.add_argument("--skip-live-doctor", action="store_true")
    p_cap.set_defaults(func=cmd_check_capabilities)

    p_show = sub.add_parser("show", help="Print brief.json.")
    p_show.add_argument("--session-dir", default=".")
    p_show.add_argument("--brief", default=None)
    p_show.set_defaults(func=cmd_show)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
