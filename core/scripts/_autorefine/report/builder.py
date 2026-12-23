"""Offline interactive HTML (`index.html`), Markdown (`summary.md`), and manifest report builder."""

from __future__ import annotations

import html
import json
import os
from typing import Any

from _autorefine.common import utc_now_iso
from _autorefine.map import load_map, validate_map
from _autorefine.report.display_profile import resolve_session_display_profile
from _autorefine.report.graph_layout import compute_layered_graph_layout
from _autorefine.report.media_packager import (
    detect_diff_annotations,
    find_repo_root,
    frames_visually_differ,
    package_defect_media,
    package_snapshot_media,
)
from _autorefine.report.rounds_reconstructor import reconstruct_session_rounds
from _autorefine.report.source_alignment import (
    escape_markdown_cell,
    inject_source_html,
    package_source_context,
    render_defect_three_way_table,
    render_markdown_sections,
    sanitize_display_label,
)
from _autorefine.report.v2_projection import project_v2_session_for_report
from _autorefine.session import write_session_manifest

TEMPLATES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "templates"))


def render_summary_markdown(model: dict[str, Any]) -> str:
    lines: list[str] = []
    app_name = sanitize_display_label(model.get("app_name") or "Application", "Application")
    platform = model.get("platform") or ""
    session_id = model.get("session_id") or ""
    stats = model["stats"]

    lines.append(f"# {app_name} — Before / After Comparison Summary")
    lines.append("")
    lines.append(f"- **Session:** `{session_id}`")
    if platform:
        lines.append(f"- **Platform:** {platform}")
    if model.get("root_screen"):
        lines.append(f"- **Root Screen:** `{model['root_screen']}`")
    lines.append("- **Interactive Offline Report:** [index.html](index.html)")
    lines.append(
        f"- **Exploration Path Coverage:** {stats['paths_passed']} / {stats['paths_total']} passed "
        f"({stats['screens_total']} screens mapped)"
    )
    lines.append(
        f"- **Resolved Issues:** {stats['defects_fixed']} / {stats['defects_total']} fixed "
        f"({stats['defects_static']} static, {stats['defects_motion']} motion)"
    )
    if stats.get("rounds_total", 0) > 0:
        lines.append(f"- **Refinement Rounds:** {stats['rounds_total']} total ({stats.get('rounds_refined', 0)} refined)")
    lines.append("")

    if model.get("rounds"):
        lines.append("## Refinement Rounds")
        lines.append("")
        lines.append("| Round | Wave | Path(s) | Status | Fixed Issues |")
        lines.append("| --- | --- | --- | --- | --- |")
        path_titles = {p["path_id"]: p["title"] for p in model["paths"]}
        for r in model["rounds"]:
            if r.get("wave") and r.get("commit"):
                wave_cell = f"Wave {r['wave']} (`{r['commit']}`)"
            elif r.get("wave"):
                wave_cell = f"Wave {r['wave']}"
            else:
                wave_cell = "—"
            p_labels = [
                f"{escape_markdown_cell(path_titles.get(pid, pid))} (`{escape_markdown_cell(pid)}`)"
                for pid in (r.get("path_ids") or [])
            ]
            path_cell = ", ".join(p_labels) if p_labels else "—"
            fix_cell = f"{r['defects_fixed']}/{r['defects_total']}" if r["defects_total"] > 0 else "Clean pass"
            lines.append(
                f"| {escape_markdown_cell(r['label'])} (`{escape_markdown_cell(r['round_id'])}`) | "
                f"{wave_cell} | {path_cell} | {escape_markdown_cell(r['status'])} | {fix_cell} |"
            )
        lines.append("")

    src_md = render_markdown_sections(model)
    if src_md:
        lines.append(src_md.strip())
        lines.append("")

    lines.append("## Exploration Path Coverage")
    lines.append("")
    lines.append("| Path | Priority | Status | Fixed Issues | Entrance Overview |")
    lines.append("| --- | --- | --- | --- | --- |")
    src_ctx = model.get("source_context")
    src_ent_lbl = sanitize_display_label((src_ctx or {}).get("source_label"), "Source") if isinstance(src_ctx, dict) else "Source"
    for p in model["paths"]:
        fixed_cnt = sum(1 for d in p["defects"] if d["status"] == "fixed")
        total_cnt = len(p["defects"])
        src_rel = (p.get("source_reference") or {}).get("frame_rel") if isinstance(p.get("source_reference"), dict) else None
        base_rel = p["baseline"].get("frame_rel") if p.get("baseline") else None
        fin_rel = p["final"].get("frame_rel") if p.get("final") else None
        ent_parts: list[str] = []
        if src_rel:
            ent_parts.append(f"[{escape_markdown_cell(src_ent_lbl)}]({src_rel})")
        if p.get("entrance_changed") and base_rel and fin_rel:
            ent_parts.append(f"[Before]({base_rel}) / [After]({fin_rel})")
        elif fin_rel or base_rel:
            ent_parts.append(f"[Scene]({fin_rel or base_rel})")
        entrance_cell = " · ".join(ent_parts) if ent_parts else "—"
        lines.append(
            f"| {escape_markdown_cell(p['title'])} (`{escape_markdown_cell(p['path_id'])}`) | "
            f"{escape_markdown_cell(p['priority'])} | {escape_markdown_cell(p['status'])} | "
            f"{fixed_cnt}/{total_cnt} | {entrance_cell} |"
        )

    lines.append("")
    lines.append("## All Fixed & Tracked Issues")
    lines.append("")
    all_defects = [{**d, "path_title": p["title"]} for p in model["paths"] for d in p["defects"]]
    if not all_defects:
        lines.append("No visual or motion defects were recorded in this session.")
    else:
        for d in all_defects:
            cat_label = "Motion & Transition" if d["category"] == "motion" else "Static Layout"
            lines.append(f"### [{d['status'].upper()}] {d['title']} (`{d['defect_id']}`)")
            lines.append("")
            lines.append(f"- **Exploration Path:** {d['path_title']} (`{d['path_id']}`)")
            if d["scene_screen"]:
                lines.append(f"- **Scene:** `{d['scene_screen']}`")
            lines.append(f"- **Category / Severity:** {cat_label} / {d['severity']}")
            if d.get("what_changed"):
                lines.append("- **What Changed:**")
                for bullet in d["what_changed"]:
                    lines.append(f"  - {bullet}")
            else:
                if d["before"]["note"]:
                    lines.append(f"- **Before:** {d['before']['note']}")
                if d["after"]["note"]:
                    lines.append(f"- **After:** {d['after']['note']}")
            if d["fix_summary"]:
                lines.append(f"- **Technical Change:** {d['fix_summary']}")
            if d["changed_files"]:
                lines.append(f"- **Changed Files:** {', '.join(f'`{f}`' for f in d['changed_files'])}")
            lines.append("")
            if d["compare_video_rel"]:
                lines.append(f"- **Side-by-Side Motion Clip:** [compare.mp4]({d['compare_video_rel']})")
            elif d["before"]["video_rel"] or d["after"]["video_rel"]:
                vparts = []
                if d["before"]["video_rel"]:
                    vparts.append(f"[Before Clip]({d['before']['video_rel']})")
                if d["after"]["video_rel"]:
                    vparts.append(f"[After Clip]({d['after']['video_rel']})")
                lines.append(f"- **Motion Clips:** {' | '.join(vparts)}")

            if d["before"]["frame_rel"] or d["after"]["frame_rel"]:
                three_way = render_defect_three_way_table(d, src_ctx["source_label"]) if isinstance(src_ctx, dict) else None
                if three_way:
                    lines.extend(three_way)
                else:
                    b_cell = f"![Before]({d['before']['frame_rel']})" if d["before"]["frame_rel"] else "_No frame_"
                    a_cell = f"![After]({d['after']['frame_rel']})" if d["after"]["frame_rel"] else "_No frame_"
                    lines.extend(["", "| Before | After |", "| --- | --- |", f"| {b_cell} | {a_cell} |"])
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_offline_html(model: dict[str, Any]) -> str:
    """Render 100% offline self-contained interactive HTML comparison report from static templates."""
    if "graph_layout" not in model:
        model = {
            **model,
            "graph_layout": compute_layered_graph_layout(
                list(model.get("screens") or []),
                list(model.get("paths") or []),
                root_screen=str(model.get("root_screen") or "") or None,
            ),
        }
    app_title = sanitize_display_label(model.get("app_name") or "Auto Refine", "Auto Refine")
    title_escaped = html.escape(f"{app_title} — Before / After Comparison Report")
    payload_json = json.dumps(model, ensure_ascii=False).replace("</", "<\\/")

    with open(os.path.join(TEMPLATES_DIR, "report.html"), "r", encoding="utf-8") as fh:
        tpl_html = fh.read()
    with open(os.path.join(TEMPLATES_DIR, "report.css"), "r", encoding="utf-8") as fh:
        tpl_css = fh.read()
    with open(os.path.join(TEMPLATES_DIR, "report.js"), "r", encoding="utf-8") as fh:
        tpl_js = fh.read()

    rendered = (
        tpl_html.replace("{{TITLE_ESCAPED}}", title_escaped, 1)
        .replace("/*__REPORT_CSS__*/", tpl_css, 1)
        .replace("/*__REPORT_JS__*/", tpl_js, 1)
        .replace("{{PAYLOAD_JSON}}", payload_json, 1)
    )
    return rendered


def write_latest_pointer(pointer_path: str, index_html_path: str) -> str:
    """Write a 100% offline relative HTML redirect at `.auto-refine/latest-report.html`."""
    pointer_abs = os.path.abspath(pointer_path)
    os.makedirs(os.path.dirname(pointer_abs), exist_ok=True)
    rel_target = os.path.relpath(os.path.abspath(index_html_path), os.path.dirname(pointer_abs)).replace(os.sep, "/")
    escaped = html.escape(rel_target)
    content = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="UTF-8" />\n'
        f'<meta http-equiv="refresh" content="0; url={escaped}" />\n'
        "<title>Latest Auto-Refine Comparison Report</title>\n"
        "</head>\n"
        "<body>\n"
        f'<p>Redirecting to <a href="{escaped}">{escaped}</a>...</p>\n'
        f"<script>window.location.replace({json.dumps(rel_target)});</script>\n"
        "</body>\n"
        "</html>\n"
    )
    tmp_path = f"{pointer_abs}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp_path, pointer_abs)
    return pointer_abs


def build_report(
    session_dir: str,
    map_path: str | None = None,
    out_dir: str | None = None,
    latest_pointer: str | None = None,
    stitch_videos: bool = True,
    include_raw_instructions: bool = False,
) -> dict[str, Any]:
    """Build self-contained offline Before/After comparison report for `session_dir`."""
    session_abs = os.path.abspath(session_dir)
    resolved_map = os.path.abspath(map_path) if map_path else os.path.join(session_abs, "exploration_map.json")
    if not os.path.isfile(resolved_map):
        raise FileNotFoundError(f"Missing exploration_map.json: {resolved_map}")

    resolved_out = os.path.abspath(out_dir) if out_dir else os.path.join(session_abs, "report")
    os.makedirs(os.path.join(resolved_out, "media"), exist_ok=True)

    raw_map = load_map(resolved_map)
    diag = validate_map(resolved_map)
    if not diag["valid"]:
        raise ValueError("Invalid exploration_map.json (single-root validation failed): " + "; ".join(diag["errors"]))
    projected = project_v2_session_for_report(session_abs, raw_map)
    root_screen = str(projected["root_screen"] or "")
    repo_root = find_repo_root(session_abs)

    packaged_paths: list[dict[str, Any]] = []
    total_defects = fixed_defects = static_defects = motion_defects = passed_paths = 0

    for p in projected.get("paths", []):
        pid = str(p["path_id"])
        path_media_dir = os.path.join(resolved_out, "media", pid)
        base_pkg = package_snapshot_media(
            p.get("baseline"), path_media_dir, "baseline", session_abs, repo_root, resolved_out, stitch_videos
        )
        fin_pkg = package_snapshot_media(
            p.get("final"), path_media_dir, "final", session_abs, repo_root, resolved_out, stitch_videos
        )
        if p.get("status") == "passed":
            passed_paths += 1

        pkg_defects: list[dict[str, Any]] = []
        for d in p.get("defects", []):
            d_pkg = package_defect_media(d, pid, session_abs, repo_root, resolved_out, stitch_videos)
            pkg_defects.append(d_pkg)
            total_defects += 1
            if d_pkg["status"] == "fixed":
                fixed_defects += 1
            if d_pkg["category"] == "motion":
                motion_defects += 1
            else:
                static_defects += 1

        base_file = os.path.join(resolved_out, base_pkg["frame_rel"]) if (base_pkg and base_pkg.get("frame_rel")) else None
        fin_file = os.path.join(resolved_out, fin_pkg["frame_rel"]) if (fin_pkg and fin_pkg.get("frame_rel")) else None
        entrance_changed = frames_visually_differ(base_file, fin_file)
        entrance_annotations = detect_diff_annotations(base_file, fin_file) if (entrance_changed and base_file and fin_file) else []

        packaged_paths.append(
            {
                "path_id": pid,
                "title": str(p.get("title") or pid),
                "priority": str(p.get("priority") or "P1"),
                "status": str(p.get("status") or "pending"),
                "entry_screen": str(p.get("entry_screen") or ""),
                "focus_screen": str(p.get("focus_screen") or ""),
                "direct_entry": bool(p.get("direct_entry", False)),
                "conditions": dict(p.get("conditions") or {}),
                "tags": list(p.get("tags") or []),
                "discovery_source": str(p.get("discovery_source") or "accessibility_tree"),
                "steps": list(p.get("steps") or []),
                "baseline": base_pkg,
                "final": fin_pkg,
                "entrance_changed": entrance_changed,
                "entrance_annotations": entrance_annotations,
                "defects": pkg_defects,
            }
        )

    source_context = package_source_context(
        session_dir=session_abs,
        raw_map=projected,
        packaged_paths=packaged_paths,
        repo_root=repo_root,
        out_dir=resolved_out,
        include_raw_instructions=include_raw_instructions,
    )

    packaged_media_files = sum(len(files) for _, _, files in os.walk(os.path.join(resolved_out, "media")))
    packaged_rounds, rounds_explicit = reconstruct_session_rounds(session_abs, projected, packaged_paths)
    display_profile = resolve_session_display_profile(session_abs, projected, packaged_paths)
    graph_layout = compute_layered_graph_layout(
        list(projected.get("screens") or []), packaged_paths, root_screen=root_screen or None
    )
    screens_total = len(projected.get("screens") or [])
    if len(graph_layout["nodes"]) != screens_total:
        raise AssertionError(f"Graph layout node count ({len(graph_layout['nodes'])}) != screens_total ({screens_total}).")

    model: dict[str, Any] = {
        "session_id": projected.get("session_id") or os.path.basename(session_abs),
        "app_name": sanitize_display_label(projected.get("app_name") or "Application", "Application"),
        "platform": projected.get("platform") or "",
        "root_screen": root_screen,
        "discovery_sources": list(projected.get("discovery_sources") or []),
        "generated_at": utc_now_iso(),
        "device_display": display_profile,
        "screens": list(projected.get("screens") or []),
        "paths": packaged_paths,
        "rounds": packaged_rounds,
        "rounds_explicit": rounds_explicit,
        "graph_layout": graph_layout,
        "stats": {
            "screens_total": screens_total,
            "paths_total": len(packaged_paths),
            "paths_passed": passed_paths,
            "defects_total": total_defects,
            "defects_fixed": fixed_defects,
            "defects_static": static_defects,
            "defects_motion": motion_defects,
            "rounds_total": len(packaged_rounds),
            "rounds_refined": sum(1 for r in packaged_rounds if r.get("refined")),
            "packaged_media_files": packaged_media_files,
        },
    }
    if source_context is not None:
        model["source_context"] = source_context

    index_path = os.path.join(resolved_out, "index.html")
    summary_path = os.path.join(resolved_out, "summary.md")
    manifest_path = os.path.join(resolved_out, "manifest.json")

    with open(index_path, "w", encoding="utf-8") as fh:
        fh.write(inject_source_html(render_offline_html(model), model))
    with open(summary_path, "w", encoding="utf-8") as fh:
        fh.write(render_summary_markdown(model))

    manifest = {
        "session_id": model["session_id"],
        "report_dir": resolved_out,
        "index_html": index_path,
        "summary_md": summary_path,
        "stats": model["stats"],
    }
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    write_session_manifest(session_abs)

    resolved_pointer: str | None = None
    if latest_pointer:
        resolved_pointer = write_latest_pointer(latest_pointer, index_path)
    elif os.path.basename(os.path.dirname(session_abs)) == "runs":
        default_ptr = os.path.abspath(os.path.join(session_abs, "..", "..", "latest-report.html"))
        resolved_pointer = write_latest_pointer(default_ptr, index_path)

    return {
        "index_html": index_path,
        "summary_md": summary_path,
        "manifest_json": manifest_path,
        "latest_pointer": resolved_pointer,
        "stats": model["stats"],
    }
