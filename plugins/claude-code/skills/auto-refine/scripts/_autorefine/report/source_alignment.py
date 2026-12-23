"""Source-artifact (prototype) packaging, label sanitization, and report rendering."""

from __future__ import annotations

import json
import os
import re
import shutil
from typing import Any

from _autorefine.common import is_real_image_file, load_json
from _autorefine.ledger import summarize_behaviors
from _autorefine.session import evaluate_session_completion, resolve_baseline_path

TEMPLATES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "templates"))
_INTERNAL_SOURCE_RE = re.compile(r"\bsource[\s_-]*(?:artifact|entry)\b|^source$", re.IGNORECASE)
_INTERNAL_DEST_RE = re.compile(r"\bdestination[\s_-]*(?:app|project)\b|^destination$", re.IGNORECASE)


def sanitize_display_label(raw: Any, fallback: str) -> str:
    """Strip raw internal source/destination schema identifiers from user-facing labels."""
    text = str(raw or "").strip()
    if text.lower().startswith("your "):
        text = text[5:].strip()
    text = _INTERNAL_SOURCE_RE.sub("Prototype", text)
    text = _INTERNAL_DEST_RE.sub("App", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return fallback
    return text[0].upper() + text[1:]


def escape_markdown_cell(raw: Any) -> str:
    """Escape pipes and collapse newlines so multi-line text stays on a single Markdown table row."""
    s = str(raw if raw is not None else "")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = "<br>".join(part.strip() for part in s.split("\n"))
    return s.replace("|", "\\|")


def _resolve_path(raw_path: str | None, session_dir: str, repo_root: str) -> str | None:
    if not raw_path:
        return None
    for cand in (raw_path, os.path.join(session_dir, raw_path), os.path.join(repo_root, raw_path)):
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def _copy_frame(src_path: str | None, dst_dir: str, stem: str, out_dir: str) -> str | None:
    if not src_path or not os.path.isfile(src_path) or not is_real_image_file(src_path):
        return None
    os.makedirs(dst_dir, exist_ok=True)
    ext = os.path.splitext(src_path)[1].lower() or ".png"
    dst = os.path.join(dst_dir, f"{stem}{ext}")
    shutil.copy2(src_path, dst)
    return os.path.relpath(dst, out_dir).replace(os.sep, "/")


def _load_baseline_divergences(session_dir: str, brief: dict[str, Any] | None, repo_root: str) -> list[dict[str, Any]]:
    candidates: list[str] = []
    manifest_path = os.path.join(session_dir, "manifest.json")
    if os.path.isfile(manifest_path):
        try:
            ref = str((load_json(manifest_path) or {}).get("baseline_ref") or "").strip()
            if ref:
                candidates.append(ref if os.path.isabs(ref) else os.path.join(repo_root, ref))
        except (OSError, ValueError):
            pass
    if isinstance(brief, dict):
        dest = brief.get("destination") or {}
        proj = str(dest.get("project_path") or "")
        tgt = str(dest.get("target") or dest.get("name") or "")
        plat = str(dest.get("platform") or "")
        if proj and tgt and plat:
            candidates.append(resolve_baseline_path(proj, tgt, plat))
    for cand in candidates:
        if os.path.isfile(cand):
            try:
                data = load_json(cand)
                return [d for d in (data.get("divergences") or []) if isinstance(d, dict)]
            except (OSError, ValueError):
                continue
    return []


def package_source_context(
    *,
    session_dir: str,
    raw_map: dict[str, Any],
    packaged_paths: list[dict[str, Any]],
    repo_root: str,
    out_dir: str,
    include_raw_instructions: bool = False,
) -> dict[str, Any] | None:
    """Package source reference frames, observed behaviors, and committed baseline divergences."""
    brief_path = os.path.join(session_dir, "brief.json")
    behaviors_path = os.path.join(session_dir, "behaviors.json")
    brief: dict[str, Any] | None = load_json(brief_path) if os.path.isfile(brief_path) else None

    beh_summary = summarize_behaviors(behaviors_path)
    beh_items: list[dict[str, Any]] = []
    if os.path.isfile(behaviors_path):
        beh_items = list((load_json(behaviors_path).get("behaviors") or []))

    divergences = _load_baseline_divergences(session_dir, brief, repo_root)

    raw_paths_by_id = {
        str(p.get("path_id")): p for p in (raw_map.get("paths") or []) if isinstance(p, dict) and p.get("path_id")
    }
    any_source_media = False
    for pkg_p in packaged_paths:
        pid = pkg_p["path_id"]
        raw_p = raw_paths_by_id.get(pid) or {}
        src_snap = raw_p.get("source_reference")
        if isinstance(src_snap, dict) and src_snap.get("overview_frame"):
            src_abs = _resolve_path(str(src_snap.get("overview_frame")), session_dir, repo_root)
            rel = _copy_frame(src_abs, os.path.join(out_dir, "media", pid), "source_reference", out_dir)
            if rel:
                pkg_p["source_reference"] = {"frame_rel": rel, "note": str(src_snap.get("note") or "")}
                any_source_media = True

        raw_defs_by_id = {
            str(d.get("defect_id")): d for d in (raw_p.get("defects") or []) if isinstance(d, dict) and d.get("defect_id")
        }
        for pkg_d in pkg_p.get("defects") or []:
            did = pkg_d["defect_id"]
            raw_d = raw_defs_by_id.get(did) or {}
            d_src = raw_d.get("source_reference")
            if isinstance(d_src, dict) and d_src.get("frame"):
                src_abs = _resolve_path(str(d_src.get("frame")), session_dir, repo_root)
                rel = _copy_frame(src_abs, os.path.join(out_dir, "media", pid, did), "source_reference", out_dir)
                if rel:
                    pkg_d["source_reference"] = {"frame_rel": rel, "note": str(d_src.get("note") or "")}
                    any_source_media = True

    source = (brief or {}).get("source") or {}
    destination = (brief or {}).get("destination") or {}
    has_distinct_source = bool(brief and not source.get("self_reference", False) and source.get("kind") == "prototype")
    has_behaviors = bool(beh_summary and beh_summary.get("total", 0) > 0)

    if not (has_distinct_source or has_behaviors or divergences or any_source_media):
        return None

    source_label = sanitize_display_label(
        "Prototype" if source.get("kind") == "prototype" else "Source Product",
        "Prototype",
    )
    app_label = sanitize_display_label(
        destination.get("name") or destination.get("target") or raw_map.get("app_name") or "App",
        "App",
    )
    if isinstance(beh_summary, dict):
        beh_summary = {**beh_summary, "source_label": source_label, "app_label": app_label}

    raw_instructions = [
        str(i.get("quote"))
        for i in ((brief or {}).get("instructions") or [])
        if isinstance(i, dict) and str(i.get("quote") or "").strip()
    ]
    publish_quotes = bool(include_raw_instructions or (brief or {}).get("publish_raw_instructions"))
    guidelines = [
        {
            "title": str(g.get("title") or ""),
            "url": str(g.get("url") or ""),
            "platform": str(g.get("platform") or ""),
            "version": str(g.get("version") or ""),
            "retrieved_at": str(g.get("retrieved_at") or ""),
        }
        for g in ((brief or {}).get("guidelines") or [])
        if isinstance(g, dict)
    ]

    auth_comp = evaluate_session_completion(session_dir)
    completion_status = str(auth_comp.get("completion_status") or "in_progress")

    return {
        "source_label": source_label,
        "app_label": app_label,
        "source_sha256": source.get("sha256"),
        "instruction_count": len(raw_instructions),
        "instructions": raw_instructions if publish_quotes else [],
        "guidelines": guidelines,
        "completion_status": completion_status,
        "behavior_summary": beh_summary,
        "behaviors": beh_items,
        "divergences": divergences,
    }


def _status_badge_label(completion_status: str) -> str:
    if completion_status == "complete":
        return "COMPLETE"
    if completion_status == "in_progress":
        return "IN PROGRESS"
    return "INCOMPLETE"


def render_markdown_sections(model: dict[str, Any]) -> str:
    """Render Markdown summary blocks for source alignment, behaviors, and back-port items."""
    ctx = model.get("source_context")
    if not isinstance(ctx, dict):
        return ""

    src_lbl = sanitize_display_label(ctx.get("source_label"), "Prototype")
    app_lbl = sanitize_display_label(ctx.get("app_label"), "App")
    lines: list[str] = ["", f"## {src_lbl} Alignment & Observed Behaviors", ""]

    status_badge = _status_badge_label(str(ctx.get("completion_status") or "incomplete"))
    lines.append(f"- **Session Completion Status:** `{status_badge}`")
    if ctx.get("source_sha256"):
        lines.append(f"- **Locked {src_lbl} SHA-256:** `{ctx['source_sha256'][:16]}…`")

    beh_sum = ctx.get("behavior_summary")
    if isinstance(beh_sum, dict) and beh_sum.get("total", 0) > 0:
        lines.append(
            f"- **Observed Behaviors Implemented:** {beh_sum['implemented_count']} / {beh_sum['total']} "
            f"({beh_sum['remaining_count']} remaining)"
        )
        ja = beh_sum.get("judge_agreement") or {}
        if ja.get("agreement_rate") is not None:
            pct = round(float(ja["agreement_rate"]) * 100.0, 1)
            lines.append(
                f"- **Two-Judge Agreement:** {pct}% ({ja['initial_agreements']}/{ja['judged_with_two_judges']})"
            )

    if ctx.get("instructions"):
        lines.append("- **Instructions (verbatim):**")
        for q in ctx["instructions"]:
            lines.append(f'  - "{q}"')
    elif ctx.get("instruction_count"):
        lines.append(
            f"- **Recorded User Instructions:** {ctx['instruction_count']} entry(s) stored in `brief.json` "
            "(omitted from network report by default)"
        )

    behaviors = ctx.get("behaviors") or []
    if behaviors:
        lines.append("")
        lines.append(
            f"| Behavior | Given / When | Observed in {escape_markdown_cell(src_lbl)} | "
            f"Observed in {escape_markdown_cell(app_lbl)} | Status |"
        )
        lines.append("| --- | --- | --- | --- | --- |")
        for b in behaviors:
            if not isinstance(b, dict):
                continue
            app_obs = ((b.get("app_observation") or {}).get("then_app")) or "—"
            gw = f"Given {b.get('given', '')} When {b.get('when', '')}"
            title_cell = f"{escape_markdown_cell(b.get('title', b.get('behavior_id')))} (`{escape_markdown_cell(b.get('behavior_id'))}`)"
            lines.append(
                f"| {title_cell} | {escape_markdown_cell(gw)} | "
                f"{escape_markdown_cell(b.get('then_source', ''))} | "
                f"{escape_markdown_cell(app_obs)} | `{escape_markdown_cell(b.get('status', 'pending'))}` |"
            )

    divs = ctx.get("divergences") or []
    if divs:
        lines.append("")
        lines.append(f"### App-Only Fixes & {src_lbl} Back-Port List")
        lines.append("")
        for d in divs:
            edge_part = f" (`{d.get('edge_id')}`)" if d.get("edge_id") else ""
            lines.append(
                f"- **`{d.get('divergence_id')}`**{edge_part}: {d.get('summary')} "
                f"— **Back-port:** {d.get('backport_suggestion')}"
            )

    lines.append("")
    return "\n".join(lines)


def render_defect_three_way_table(defect: dict[str, Any], source_label: str) -> list[str] | None:
    """Return 3-column Markdown table lines when a defect includes a source reference frame."""
    src_ref = defect.get("source_reference")
    if not isinstance(src_ref, dict) or not src_ref.get("frame_rel"):
        return None
    clean_lbl = escape_markdown_cell(sanitize_display_label(source_label, "Prototype"))
    s_cell = f"![{clean_lbl}]({src_ref['frame_rel']})"
    b_cell = f"![App Before]({defect['before']['frame_rel']})" if defect["before"]["frame_rel"] else "_No frame_"
    a_cell = f"![App After]({defect['after']['frame_rel']})" if defect["after"]["frame_rel"] else "_No frame_"
    return ["", f"| {clean_lbl} | App Before | App After |", "| --- | --- | --- |", f"| {s_cell} | {b_cell} | {a_cell} |"]


def inject_source_html(html_text: str, model: dict[str, Any]) -> str:
    """Inject static `source_alignment.{css,js}` + sanitized `source_context` JSON when present."""
    ctx = model.get("source_context")
    if not isinstance(ctx, dict):
        return html_text

    with open(os.path.join(TEMPLATES_DIR, "source_alignment.css"), "r", encoding="utf-8") as fh:
        css_body = fh.read()
    with open(os.path.join(TEMPLATES_DIR, "source_alignment.js"), "r", encoding="utf-8") as fh:
        js_body = fh.read()

    sanitized_ctx = {
        **ctx,
        "source_label": sanitize_display_label(ctx.get("source_label"), "Prototype"),
        "app_label": sanitize_display_label(ctx.get("app_label"), "App"),
    }
    ctx_json = json.dumps(sanitized_ctx).replace("</", "<\\/")
    snippet = (
        f'\n<style id="ar-source-context-style">\n{css_body}\n</style>\n'
        f'<script id="ar-source-context-script">\n'
        f"window.__AUTO_REFINE_SOURCE_CTX__ = {ctx_json};\n"
        f"{js_body}\n"
        f"</script>\n"
    )
    if "</body>" in html_text:
        return html_text.replace("</body>", snippet + "</body>", 1)
    return html_text + snippet
