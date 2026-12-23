"""Command-line interface for `brief.json`, source locking, guidelines, capabilities, `manifest.json`, and committed baselines."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from _autorefine.common import load_json, save_json, utc_now_iso
from _autorefine.session import (
    VALID_SOURCE_KINDS,
    bank_baseline,
    check_session_capabilities,
    compute_incremental_scope,
    init_or_update_brief,
    lock_source_artifact,
    record_baseline_divergence,
    resolve_baseline_path,
    save_guideline_page,
    write_session_manifest,
)


def _resolve_brief_path(args: argparse.Namespace) -> str:
    if getattr(args, "brief", None):
        return os.path.abspath(args.brief)
    return os.path.abspath(os.path.join(args.session_dir, "brief.json"))


def cmd_init(args: argparse.Namespace) -> int:
    brief_path = _resolve_brief_path(args)
    instructions = list(args.instruction or [])
    for inst_file in args.instruction_file or []:
        with open(inst_file, "r", encoding="utf-8") as fh:
            instructions.append(fh.read())
    named_refs: list[dict[str, Any]] | None = None
    if args.named_references_json:
        raw = args.named_references_json.strip()
        named_refs = json.load(open(raw, "r", encoding="utf-8")) if os.path.isfile(raw) else json.loads(raw)

    brief = init_or_update_brief(
        brief_path,
        source_kind=args.source_kind,
        source_paths=args.source_path if args.source_path else None,
        self_reference=args.self_reference,
        instructions=instructions,
        destination_name=args.destination_name,
        project_path=args.project_path,
        destination_target=args.destination_target,
        destination_platform=args.destination_platform,
        destination_version=args.destination_version,
        named_references=named_refs,
    )
    write_session_manifest(os.path.dirname(brief_path))
    print(json.dumps({"brief_path": brief_path, **brief}, indent=2))
    return 0


def cmd_lock_source(args: argparse.Namespace) -> int:
    session_dir = os.path.abspath(args.session_dir)
    brief_path = os.path.join(session_dir, "brief.json")
    brief = load_json(brief_path) if os.path.isfile(brief_path) else None

    src_paths = list(args.source_path or [])
    if not src_paths and brief:
        src_paths = list((brief.get("source") or {}).get("paths") or [])
    self_ref = bool(args.self_reference)
    if brief and not args.self_reference and not src_paths:
        self_ref = bool((brief.get("source") or {}).get("self_reference", False))
    if self_ref and not src_paths:
        proj = ((brief or {}).get("destination") or {}).get("project_path") or os.getcwd()
        src_paths = [str(proj)]
    if not src_paths:
        raise ValueError("--source-path is required (or pass --self-reference for product refinement).")

    kind = args.kind or ((brief or {}).get("source") or {}).get("kind") or ("product" if self_ref else "prototype")
    meta = lock_source_artifact(
        session_dir=session_dir,
        source_path=src_paths,
        kind=str(kind),
        self_reference=self_ref,
        git_commit=args.git_commit,
        force=args.force,
    )
    if brief is not None:
        brief["source"].update(
            {
                "kind": meta["kind"],
                "locked_path": meta["locked_path"],
                "entry_path": meta["entry_path"],
                "sha256": meta["sha256"],
                "locked_at": meta["locked_at"],
            }
        )
        if not self_ref:
            brief["source"]["paths"] = meta["paths"]
        brief["updated_at"] = utc_now_iso()
        save_json(brief_path, brief)
    write_session_manifest(session_dir)
    print(json.dumps(meta, indent=2))
    return 0


def cmd_save_guideline(args: argparse.Namespace) -> int:
    if args.content_file:
        with open(args.content_file, "r", encoding="utf-8") as fh:
            content = fh.read()
    elif args.content is not None:
        content = args.content
    else:
        raise ValueError("Provide --content or --content-file.")
    entry = save_guideline_page(
        guidelines_root=args.guidelines_root,
        platform=args.platform,
        version=args.version,
        title=args.title,
        url=args.url,
        content=content,
        slug=args.slug,
    )
    if args.session_dir:
        brief_path = os.path.join(os.path.abspath(args.session_dir), "brief.json")
        if os.path.isfile(brief_path):
            brief = load_json(brief_path)
            from _autorefine.session import guideline_matches_target

            dest = brief.get("destination") or {}
            if not guideline_matches_target(entry, dest):
                raise ValueError(
                    f"Guideline ({entry['platform']} {entry['version']}) does not match brief destination "
                    f"({dest.get('platform')} {dest.get('version', '')})."
                )
            guidelines = [g for g in (brief.get("guidelines") or []) if isinstance(g, dict) and g.get("slug") != entry["slug"]]
            guidelines.append(entry)
            brief["guidelines"] = guidelines
            brief["updated_at"] = utc_now_iso()
            save_json(brief_path, brief)
    print(json.dumps(entry, indent=2))
    return 0


def cmd_check_capabilities(args: argparse.Namespace) -> int:
    brief_path = _resolve_brief_path(args)
    if not os.path.isfile(brief_path):
        raise FileNotFoundError(f"brief.json not found at {brief_path}")
    brief = load_json(brief_path)
    ws = args.workspace_dir or (brief.get("destination") or {}).get("project_path") or os.getcwd()
    res = check_session_capabilities(
        brief,
        workspace_dir=str(ws),
        skip_live_doctor=args.skip_live_doctor,
        source_driver=args.source_driver,
        destination_driver=args.destination_driver,
    )
    brief["capabilities"] = res
    brief["updated_at"] = utc_now_iso()
    save_json(brief_path, brief)
    print(json.dumps(res, indent=2))
    return 0 if res["ready"] else 2


def cmd_show(args: argparse.Namespace) -> int:
    brief_path = _resolve_brief_path(args)
    if not os.path.isfile(brief_path):
        raise FileNotFoundError(f"brief.json not found at {brief_path}")
    print(json.dumps(load_json(brief_path), indent=2))
    return 0


def cmd_refresh_manifest(args: argparse.Namespace) -> int:
    payload = write_session_manifest(args.session_dir, baseline_ref=args.baseline_ref)
    print(json.dumps(payload, indent=2))
    return 0


def cmd_diff_baseline(args: argparse.Namespace) -> int:
    brief_path = _resolve_brief_path(args)
    brief = load_json(brief_path) if os.path.isfile(brief_path) else {}
    dest = brief.get("destination") or {}
    b_path = args.baseline or resolve_baseline_path(
        str(dest.get("project_path") or os.getcwd()),
        str(dest.get("target") or dest.get("name") or "app"),
        str(dest.get("platform") or "default"),
    )
    scope = compute_incremental_scope(b_path, brief)
    print(json.dumps(scope, indent=2))
    return 0


def cmd_bank_baseline(args: argparse.Namespace) -> int:
    brief_path = _resolve_brief_path(args)
    if not os.path.isfile(brief_path):
        raise FileNotFoundError(f"brief.json not found at {brief_path}")
    brief = load_json(brief_path)
    watch = [w.strip() for w in args.watch_paths.split(",") if w.strip()] if args.watch_paths else None
    res = bank_baseline(
        os.path.dirname(brief_path),
        brief,
        completed=not args.incomplete,
        watch_paths=watch,
        baseline_path=args.baseline,
    )
    proj = str((brief.get("destination") or {}).get("project_path") or "")
    b_ref = os.path.relpath(res["baseline_path"], proj).replace(os.sep, "/") if (proj and os.path.isdir(proj)) else res["baseline_path"]
    write_session_manifest(os.path.dirname(brief_path), baseline_ref=b_ref)
    print(json.dumps(res, indent=2))
    return 0


def cmd_record_divergence(args: argparse.Namespace) -> int:
    files = [f.strip() for f in (args.changed_files or "").split(",") if f.strip()]
    entry = record_baseline_divergence(
        args.baseline,
        divergence_id=args.divergence_id,
        summary=args.summary,
        rationale=args.rationale,
        backport_suggestion=args.backport_suggestion,
        edge_id=args.edge_id,
        defect_id=args.defect_id,
        changed_files=files,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_list_divergences(args: argparse.Namespace) -> int:
    data = load_json(args.baseline) if os.path.isfile(args.baseline) else {}
    divs = [d for d in (data.get("divergences") or []) if isinstance(d, dict)]
    print(json.dumps({"baseline_path": os.path.abspath(args.baseline), "count": len(divs), "divergences": divs}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage brief.json, locked source snapshots, guidelines, capabilities, manifest.json, and committed baselines."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create or update <session_dir>/brief.json.")
    p_init.add_argument("--session-dir", default=".")
    p_init.add_argument("--brief", default=None)
    p_init.add_argument("--source-kind", choices=list(VALID_SOURCE_KINDS), default=None)
    p_init.add_argument("--source-path", action="append", default=[])
    p_init.add_argument("--self-reference", action="store_true", default=None)
    p_init.add_argument("--instruction", action="append", default=[])
    p_init.add_argument("--instruction-file", action="append", default=[])
    p_init.add_argument("--destination-name", default=None)
    p_init.add_argument("--project-path", default=None)
    p_init.add_argument("--destination-target", default=None)
    p_init.add_argument("--destination-platform", default=None)
    p_init.add_argument("--destination-version", default=None)
    p_init.add_argument("--named-references-json", default=None)
    p_init.set_defaults(func=cmd_init)

    p_lock = sub.add_parser("lock-source", help="Copy and hash source paths into <session_dir>/source/snapshot.")
    p_lock.add_argument("--session-dir", required=True)
    p_lock.add_argument("--source-path", action="append", default=[])
    p_lock.add_argument("--kind", choices=list(VALID_SOURCE_KINDS), default=None)
    p_lock.add_argument("--self-reference", action="store_true")
    p_lock.add_argument("--git-commit", default=None)
    p_lock.add_argument("--force", action="store_true")
    p_lock.set_defaults(func=cmd_lock_source)

    p_guide = sub.add_parser("save-guideline", help="Save an official vendor design guideline page.")
    p_guide.add_argument("--guidelines-root", default=".auto-refine/guidelines")
    p_guide.add_argument("--session-dir", default=None)
    p_guide.add_argument("--platform", required=True)
    p_guide.add_argument("--version", default="current")
    p_guide.add_argument("--title", required=True)
    p_guide.add_argument("--url", required=True)
    p_guide.add_argument("--slug", default="")
    p_guide.add_argument("--content", default=None)
    p_guide.add_argument("--content-file", default=None)
    p_guide.set_defaults(func=cmd_save_guideline)

    p_cap = sub.add_parser("check-capabilities", help="Verify hardware-input driver and screen recorder readiness.")
    p_cap.add_argument("--session-dir", default=".")
    p_cap.add_argument("--brief", default=None)
    p_cap.add_argument("--workspace-dir", default=None)
    p_cap.add_argument("--source-driver", default=None, help="Optional NLU-selected source driver (web, macos, ios, ipados).")
    p_cap.add_argument("--destination-driver", default=None, help="Optional NLU-selected destination driver.")
    p_cap.add_argument("--skip-live-doctor", action="store_true")
    p_cap.set_defaults(func=cmd_check_capabilities)

    p_show = sub.add_parser("show", help="Print <session_dir>/brief.json.")
    p_show.add_argument("--session-dir", default=".")
    p_show.add_argument("--brief", default=None)
    p_show.set_defaults(func=cmd_show)

    p_man = sub.add_parser("refresh-manifest", help="Refresh <session_dir>/manifest.json from directory artifacts.")
    p_man.add_argument("--session-dir", required=True)
    p_man.add_argument("--baseline-ref", default=None)
    p_man.set_defaults(func=cmd_refresh_manifest)

    p_diff = sub.add_parser("diff-baseline", help="Compute path-scoped git diff incremental scope against committed baseline.")
    p_diff.add_argument("--session-dir", default=".")
    p_diff.add_argument("--brief", default=None)
    p_diff.add_argument("--baseline", default=None)
    p_diff.set_defaults(func=cmd_diff_baseline)

    p_bank = sub.add_parser("bank-baseline", help="Write or update committed per-target baseline JSON.")
    p_bank.add_argument("--session-dir", default=".")
    p_bank.add_argument("--brief", default=None)
    p_bank.add_argument("--baseline", default=None)
    p_bank.add_argument("--watch-paths", default=None, help="Comma-separated repo-relative watch paths.")
    p_bank.add_argument("--incomplete", action="store_true", help="Mark baseline incomplete and serialize pending_items.")
    p_bank.set_defaults(func=cmd_bank_baseline)

    p_div = sub.add_parser("record-divergence", help="Record a product-only divergence in a committed baseline.")
    p_div.add_argument("--baseline", required=True)
    p_div.add_argument("--divergence-id", required=True)
    p_div.add_argument("--summary", required=True)
    p_div.add_argument("--rationale", default="")
    p_div.add_argument("--backport-suggestion", default="")
    p_div.add_argument("--edge-id", default="")
    p_div.add_argument("--defect-id", default="")
    p_div.add_argument("--changed-files", default="")
    p_div.set_defaults(func=cmd_record_divergence)

    p_ldiv = sub.add_parser("list-divergences", help="List divergences recorded in a committed baseline.")
    p_ldiv.add_argument("--baseline", required=True)
    p_ldiv.set_defaults(func=cmd_list_divergences)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
