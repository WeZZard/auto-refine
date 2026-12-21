#!/usr/bin/env python3
"""
Source-artifact (prototype / wireframe) packaging and rendering extension for
`build_report.py`.

Kept in its own module so `build_report.py` stays thin and sessions without a
separate source artifact produce byte-for-byte identical outputs.
Never surfaces internal "Product A" / "Product B" terms in user-facing copy,
and omits raw user conversation quotes by default so LAN-served reports stay private.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sys
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)


def _load_sibling(name: str) -> Any:
    return importlib.import_module(name)


def _resolve_path(raw_path: str | None, session_dir: str, repo_root: str) -> str | None:
    if not raw_path:
        return None
    for cand in (
        raw_path,
        os.path.join(session_dir, raw_path),
        os.path.join(repo_root, raw_path),
    ):
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def _copy_frame(src_path: str | None, dst_dir: str, stem: str, out_dir: str) -> str | None:
    if not src_path or not os.path.isfile(src_path):
        return None
    interaction_pairs = _load_sibling("interaction_pairs")
    if not interaction_pairs.is_real_image_file(src_path):
        return None
    os.makedirs(dst_dir, exist_ok=True)
    ext = os.path.splitext(src_path)[1].lower() or ".png"
    dst = os.path.join(dst_dir, f"{stem}{ext}")
    shutil.copy2(src_path, dst)
    return os.path.relpath(dst, out_dir).replace(os.sep, "/")


def package_source_context(
    *,
    session_dir: str,
    raw_map: dict[str, Any],
    packaged_paths: list[dict[str, Any]],
    repo_root: str,
    out_dir: str,
    include_raw_instructions: bool = False,
) -> dict[str, Any] | None:
    """
    Package source reference frames, observed behaviors, pair coverage, and
    app-only divergences for `build_report.py`.
    Returns None when the session is a refine-only session with no source context.
    """
    interaction_pairs = _load_sibling("interaction_pairs")
    refine_controller = _load_sibling("refine_controller")

    brief_path = os.path.join(session_dir, "brief.json")
    behaviors_path = os.path.join(session_dir, "behaviors.json")
    brief: dict[str, Any] | None = None
    if os.path.isfile(brief_path):
        with open(brief_path, "r", encoding="utf-8") as fh:
            brief = json.load(fh)

    beh_summary = interaction_pairs.summarize_behaviors(behaviors_path)
    beh_items: list[dict[str, Any]] = []
    if os.path.isfile(behaviors_path):
        with open(behaviors_path, "r", encoding="utf-8") as fh:
            beh_items = list((json.load(fh).get("behaviors") or []))

    pair_coverage = interaction_pairs.summarize_pairs_in_map(raw_map)
    divergences = [d for d in (raw_map.get("divergences") or []) if isinstance(d, dict)]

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
                pkg_p["source_reference"] = {
                    "frame_rel": rel,
                    "note": str(src_snap.get("note") or ""),
                }
                any_source_media = True

        raw_defs_by_id = {
            str(d.get("defect_id")): d
            for d in (raw_p.get("defects") or [])
            if isinstance(d, dict) and d.get("defect_id")
        }
        for pkg_d in pkg_p.get("defects") or []:
            did = pkg_d["defect_id"]
            raw_d = raw_defs_by_id.get(did) or {}
            d_src = raw_d.get("source_reference")
            if isinstance(d_src, dict) and d_src.get("frame"):
                src_abs = _resolve_path(str(d_src.get("frame")), session_dir, repo_root)
                rel = _copy_frame(
                    src_abs,
                    os.path.join(out_dir, "media", pid, did),
                    "source_reference",
                    out_dir,
                )
                if rel:
                    pkg_d["source_reference"] = {
                        "frame_rel": rel,
                        "note": str(d_src.get("note") or ""),
                    }
                    any_source_media = True

    prod_a = (brief or {}).get("product_a") or {}
    has_distinct_source = bool(brief and not prod_a.get("self_reference", True))
    has_behaviors = bool(beh_summary and beh_summary.get("total", 0) > 0)

    if not (has_distinct_source or has_behaviors or pair_coverage or divergences or any_source_media):
        return None

    source_label = str(
        (beh_summary or {}).get("source_label")
        or prod_a.get("label")
        or "Wireframe"
    ).strip()
    if source_label.lower().startswith("your "):
        source_label = source_label[5:].strip()
    source_label_cap = source_label[0].upper() + source_label[1:] if source_label else "Wireframe"

    app_label = str(
        (beh_summary or {}).get("app_label")
        or ((brief or {}).get("product_b_target") or {}).get("label")
        or raw_map.get("app_name")
        or "App"
    ).strip()
    if app_label.lower().startswith("your "):
        app_label = app_label[5:].strip()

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

    auth_comp = refine_controller.evaluate_session_completion(session_dir)
    completion_status = str(auth_comp.get("completion_status") or "in_progress")

    return {
        "source_label": source_label_cap,
        "app_label": app_label,
        "source_sha256": prod_a.get("sha256"),
        "instruction_count": len(raw_instructions),
        "instructions": raw_instructions if publish_quotes else [],
        "guidelines": guidelines,
        "completion_status": completion_status,
        "behavior_summary": beh_summary,
        "behaviors": beh_items,
        "pair_coverage": pair_coverage,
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

    src_lbl = ctx["source_label"]
    app_lbl = ctx["app_label"]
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

    pc = ctx.get("pair_coverage")
    if isinstance(pc, dict):
        bs = pc.get("by_state") or {}
        lines.append(
            f"- **Interaction Pair Coverage:** {bs.get('judged', 0)} judged, "
            f"{bs.get('not_captured', 0)} not captured, {pc.get('unmatched_count', 0)} unmatched"
        )

    if ctx.get("instructions"):
        lines.append("- **Instructions (verbatim):**")
        for q in ctx["instructions"]:
            lines.append(f'  - "{q}"')
    elif ctx.get("instruction_count"):
        lines.append(
            f"- **Recorded User Instructions:** {ctx['instruction_count']} entry(s) stored in `brief.json` (omitted from network report by default)"
        )

    behaviors = ctx.get("behaviors") or []
    if behaviors:
        lines.append("")
        lines.append(f"| Behavior | Given / When | Observed in {src_lbl} | Observed in {app_lbl} | Status |")
        lines.append("| --- | --- | --- | --- | --- |")
        for b in behaviors:
            if not isinstance(b, dict):
                continue
            app_obs = ((b.get("app_observation") or {}).get("then_app")) or "—"
            gw = f"Given {b.get('given', '')} When {b.get('when', '')}"
            lines.append(
                f"| {b.get('title', b.get('behavior_id'))} (`{b.get('behavior_id')}`) | "
                f"{gw} | {b.get('then_source', '')} | {app_obs} | `{b.get('status', 'pending')}` |"
            )

    if isinstance(pc, dict) and pc.get("unmatched_interactions"):
        lines.append("")
        lines.append(f"### Unmatched {src_lbl} Interactions")
        lines.append("")
        for u in pc["unmatched_interactions"]:
            lines.append(
                f"- **`{u.get('pair_id')}`** (`{u.get('scenario_id')}`): "
                f"{u.get('description')} — _{u.get('reason')}_"
            )

    divs = ctx.get("divergences") or []
    if divs:
        lines.append("")
        lines.append(f"### App-Only Fixes & {src_lbl} Back-Port List")
        lines.append("")
        for d in divs:
            lines.append(
                f"- **`{d.get('divergence_id')}`** (`{d.get('scenario_id')}`): {d.get('summary')} "
                f"— **Back-port:** {d.get('backport_suggestion')}"
            )

    lines.append("")
    return "\n".join(lines)


def render_defect_three_way_table(defect: dict[str, Any], source_label: str) -> list[str] | None:
    """Return 3-column Markdown table lines when a defect includes a source reference frame."""
    src_ref = defect.get("source_reference")
    if not isinstance(src_ref, dict) or not src_ref.get("frame_rel"):
        return None
    s_cell = f"![{source_label}]({src_ref['frame_rel']})"
    b_cell = f"![App Before]({defect['before']['frame_rel']})" if defect["before"]["frame_rel"] else "_No frame_"
    a_cell = f"![App After]({defect['after']['frame_rel']})" if defect["after"]["frame_rel"] else "_No frame_"
    return [
        "",
        f"| {source_label} | App Before | App After |",
        "| --- | --- | --- |",
        f"| {s_cell} | {b_cell} | {a_cell} |",
    ]


def inject_source_html(html_text: str, model: dict[str, Any]) -> str:
    """
    Inject source-alignment banner, observed behavior checklist, back-port list,
    and 3-column source reference cards into `index.html` when `source_context` is present.
    Leaves `html_text` untouched for refine-only sessions.
    """
    ctx = model.get("source_context")
    if not isinstance(ctx, dict):
        return html_text

    ctx_json = json.dumps(ctx).replace("</", "<\\/")
    snippet = f"""
<style id="ar-source-context-style">
  .ar-src-banner {{
    margin: 0 0 18px 0; padding: 14px 16px; border-radius: 12px;
    border: 1px solid rgba(128,128,128,0.25); background: rgba(128,128,128,0.06);
  }}
  .ar-src-pill {{
    display: inline-block; font-size: 11px; font-weight: 600; padding: 2px 8px;
    border-radius: 999px; border: 1px solid currentColor;
  }}
  .ar-src-pill.complete {{ color: #16a34a; }}
  .ar-src-pill.in_progress {{ color: #d97706; }}
  .ar-src-pill.incomplete {{ color: #dc2626; }}
  .ar-src-table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; margin-top: 10px; }}
  .ar-src-table th, .ar-src-table td {{
    text-align: left; padding: 7px 8px; border-bottom: 1px solid rgba(128,128,128,0.18); vertical-align: top;
  }}
  .ar-src-ref-card {{
    margin: 10px 0 14px 0; padding: 10px 12px; border-radius: 10px;
    border: 1px solid rgba(128,128,128,0.22); background: rgba(128,128,128,0.04);
  }}
  .ar-src-ref-card img {{ max-width: 100%; height: auto; border-radius: 8px; display: block; margin-top: 6px; }}
</style>
<script id="ar-source-context-script">
(() => {{
  const CTX = {ctx_json};
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));
  function buildBannerHtml() {{
    const bs = CTX.behavior_summary;
    const st = CTX.completion_status || 'incomplete';
    const isComplete = st === 'complete';
    const statusText = st === 'complete'
      ? 'Complete · All observed behaviors implemented'
      : (st === 'in_progress' ? 'In Progress · Verification rounds remaining' : 'Incomplete · Observed behaviors remaining');
    let statsLine = '';
    if (bs && bs.total > 0) {{
      const ja = bs.judge_agreement && bs.judge_agreement.agreement_rate != null
        ? ` · Judge agreement ${{Math.round(bs.judge_agreement.agreement_rate * 100)}}%`
        : '';
      statsLine = `${{bs.implemented_count}} / ${{bs.total}} behaviors implemented${{ja}}`;
    }}
    const instHtml = (CTX.instructions && CTX.instructions.length)
      ? `<div style="margin-top:8px;font-size:12.5px;"><strong>Instructions:</strong> ${{CTX.instructions.map(q => `&ldquo;${{esc(q)}}&rdquo;`).join(' &middot; ')}}</div>`
      : '';
    const rowsHtml = (CTX.behaviors && CTX.behaviors.length)
      ? `<table class="ar-src-table"><thead><tr><th>Behavior</th><th>Observed in ${{esc(CTX.source_label)}}</th><th>Observed in ${{esc(CTX.app_label)}}</th><th>Status</th></tr></thead><tbody>` +
        CTX.behaviors.map(b => `<tr><td><strong>${{esc(b.title || b.behavior_id)}}</strong><div style="opacity:.75;font-size:11.5px;">Given ${{esc(b.given)}} &middot; When ${{esc(b.when)}}</div></td><td>${{esc(b.then_source)}}</td><td>${{esc((b.app_observation && b.app_observation.then_app) || '—')}}</td><td><code>${{esc(b.status)}}</code></td></tr>`).join('') +
        `</tbody></table>`
      : '';
    const divHtml = (CTX.divergences && CTX.divergences.length)
      ? `<div style="margin-top:10px;font-size:12.5px;"><strong>App-Only Fixes (${{esc(CTX.source_label)}} Back-Port List):</strong><ul style="margin:4px 0 0 18px;">` +
        CTX.divergences.map(d => `<li><code>${{esc(d.scenario_id)}}</code>: ${{esc(d.summary)}} &mdash; <em>Back-port:</em> ${{esc(d.backport_suggestion)}}</li>`).join('') +
        `</ul></div>`
      : '';
    return `<details class="ar-src-banner" ${{!isComplete ? 'open' : ''}}><summary style="cursor:pointer;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;"><span><strong>${{esc(CTX.source_label)}} Alignment &amp; Behavior Checklist</strong>${{statsLine ? ` <span style="opacity:.75;font-size:12.5px;">&middot; ${{esc(statsLine)}}</span>` : ''}}</span><span class="ar-src-pill ${{esc(st)}}">${{esc(statusText)}}</span></summary>${{instHtml}}${{rowsHtml}}${{divHtml}}</details>`;
  }}

  function decorateStage() {{
    const stage = document.getElementById('stage-review-content');
    if (!stage || stage.querySelector('.ar-src-banner')) return;
    const panel = stage.querySelector('.detail-panel');
    if (!panel) return;
    panel.insertAdjacentHTML('afterbegin', buildBannerHtml());
    if (typeof MODEL === 'object' && MODEL && Array.isArray(MODEL.paths)) {{
      for (const p of MODEL.paths) {{
        for (const d of (p.defects || [])) {{
          if (d.source_reference && d.source_reference.frame_rel) {{
            const card = document.getElementById(`card-${{p.path_id}}-${{d.defect_id}}`);
            if (card && !card.querySelector('.ar-src-ref-card')) {{
              const header = card.querySelector('.defect-header');
              if (header) {{
                header.insertAdjacentHTML(
                  'afterend',
                  `<div class="ar-src-ref-card"><div style="font-size:11.5px;font-weight:600;opacity:.75;">${{esc(CTX.source_label)}} Reference${{d.source_reference.note ? ` &middot; ${{esc(d.source_reference.note)}}` : ''}}</div><img src="${{esc(d.source_reference.frame_rel)}}" alt="${{esc(CTX.source_label)}} reference" /></div>`
                );
              }}
            }}
          }}
        }}
      }}
    }}
  }}

  const target = document.getElementById('stage-review-content');
  if (target) {{
    decorateStage();
    new MutationObserver(() => decorateStage()).observe(target, {{ childList: true }});
  }}
}})();
</script>
"""
    if "</body>" in html_text:
        return html_text.replace("</body>", snippet + "\n</body>", 1)
    return html_text + snippet
