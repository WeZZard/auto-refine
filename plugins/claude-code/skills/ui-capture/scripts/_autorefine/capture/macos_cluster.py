"""Multi-node macOS VM cluster image sync auditing and candidate ranking."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any


def _extract_os_version_tuple(raw: Any) -> tuple[int, ...]:
    if raw is None:
        return (0, 0, 0)
    m = re.search(r"(\d+(?:\.\d+)*)", str(raw))
    if not m:
        return (0, 0, 0)
    nums = [int(part) for part in m.group(1).split(".")]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _extract_raw_os_parts(raw: Any) -> tuple[int, ...]:
    if raw is None:
        return ()
    m = re.search(r"(\d+(?:\.\d+)*)", str(raw))
    return tuple(int(part) for part in m.group(1).split(".")) if m else ()


def _matches_required_os(candidate_os: Any, required_os: str) -> bool:
    req_norm = required_os.strip().lower()
    cand_norm = str(candidate_os or "").strip().lower()
    if not req_norm or cand_norm == req_norm:
        return True
    req_parts = _extract_raw_os_parts(req_norm)
    cand_parts = _extract_raw_os_parts(cand_norm)
    if req_parts and cand_parts:
        return len(cand_parts) >= len(req_parts) and cand_parts[: len(req_parts)] == req_parts
    return req_norm in cand_norm


def _parse_utc_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _node_revision(node: dict[str, Any]) -> str | None:
    for key in ("evidence_id", "evidenceId", "raw_sha256", "rawSha256", "sha256", "revision", "version"):
        val = node.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def audit_cluster_sync(
    catalog: dict[str, Any] | list[dict[str, Any]],
    image: str | None = None,
    stale_hours: float = 24.0,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Audit multi-node cluster image sync parity, flag lagging/stale hosts, and filter eligible lease hosts."""
    ref_now = (_parse_utc_timestamp(now_utc) if now_utc else None) or datetime.now(timezone.utc)
    top_instances: dict[str, dict[str, Any]] = {}
    image_specs: list[dict[str, Any]] = []

    if isinstance(catalog, dict):
        if isinstance(catalog.get("instances"), list):
            for item in catalog["instances"]:
                if isinstance(item, dict):
                    name = str(item.get("instance") or item.get("host") or item.get("name") or "").strip()
                    if name:
                        top_instances[name] = dict(item)
        if isinstance(catalog.get("images"), list):
            image_specs.extend(dict(e) for e in catalog["images"] if isinstance(e, dict))
        elif isinstance(catalog.get("applications"), list):
            by_img: dict[str, dict[str, Any]] = {}
            for app in catalog["applications"]:
                if not isinstance(app, dict):
                    continue
                for inst in app.get("installations") or []:
                    if not isinstance(inst, dict):
                        continue
                    img_name = str(inst.get("image") or inst.get("name") or "").strip()
                    if not img_name:
                        continue
                    bucket = by_img.setdefault(img_name, {"image": img_name, "nodes": []})
                    inst_ver = inst.get("version")
                    for n in inst.get("instances") or []:
                        if isinstance(n, dict):
                            merged = dict(n)
                            if inst_ver is not None and "version" not in merged:
                                merged["version"] = inst_ver
                            bucket["nodes"].append(merged)
            image_specs.extend(by_img.values())
        elif any(k in catalog for k in ("image", "nodes", "instances")):
            image_specs.append(dict(catalog))
    elif isinstance(catalog, list):
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in catalog:
            if isinstance(item, dict):
                grouped.setdefault(str(item.get("image") or item.get("line") or "default").strip(), []).append(dict(item))
        image_specs.extend({"image": img_name, "nodes": nodes} for img_name, nodes in grouped.items())
    else:
        raise ValueError("catalog must be a dict or list of node dicts")

    img_filter = image.strip() if isinstance(image, str) and image.strip() else None
    audited_images: list[dict[str, Any]] = []
    all_alerts: list[str] = []

    for spec in image_specs:
        img_name = str(spec.get("image") or spec.get("line") or spec.get("name") or "default").strip()
        if img_filter and img_name != img_filter:
            continue

        raw_nodes = spec.get("nodes")
        if not isinstance(raw_nodes, list):
            raw_nodes = spec.get("instances") if isinstance(spec.get("instances"), list) else []

        node_map: dict[str, dict[str, Any]] = {}
        for inst_name, base_info in top_instances.items():
            rec = dict(base_info)
            rec["instance"] = inst_name
            rec.setdefault("_from_image_list", False)
            node_map[inst_name] = rec
        for n in raw_nodes:
            if isinstance(n, dict):
                inst_name = str(n.get("instance") or n.get("host") or n.get("name") or "").strip()
                if inst_name:
                    rec = dict(top_instances.get(inst_name) or {})
                    rec.update(n)
                    rec["instance"] = inst_name
                    rec["_from_image_list"] = True
                    node_map[inst_name] = rec

        target_gen = spec.get("target_generation")
        explicit_rev = spec.get("expected_evidence_id") or spec.get("expected_sha256") or spec.get("target_version")
        explicit_rev_str = str(explicit_rev).strip() if explicit_rev is not None and str(explicit_rev).strip() else None

        reachable_present = [
            rec
            for rec in node_map.values()
            if rec.get("reachable", True) is not False
            and str(rec.get("status") or "").lower() != "unreachable"
            and rec.get("present", True) is not False
            and (rec.get("_from_image_list", True) or rec.get("present") is True)
        ]

        if target_gen is None:
            gens = [
                int(rec["generation"])
                for rec in reachable_present
                if rec.get("generation") is not None and not isinstance(rec.get("generation"), bool)
            ]
            target_gen = max(gens) if gens else None
        else:
            target_gen = int(target_gen)

        target_rev = explicit_rev_str
        if target_rev is None and reachable_present:
            top_nodes = [rec for rec in reachable_present if target_gen is None or rec.get("generation") == target_gen]
            revs = [r for r in (_node_revision(rec) for rec in top_nodes) if r]
            if revs:
                target_rev = max(set(revs), key=lambda r: (revs.count(r), r))

        evaluated_nodes: list[dict[str, Any]] = []
        eligible: list[str] = []
        lagging: list[str] = []
        missing: list[str] = []
        unreachable: list[str] = []
        img_alerts: list[str] = []

        for inst_name, rec in node_map.items():
            is_reachable = rec.get("reachable", True) is not False and str(rec.get("status") or "").lower() != "unreachable"
            is_present = bool(rec.get("present", True) is not False and (rec.get("_from_image_list", True) or rec.get("present") is True))
            node_gen_raw = rec.get("generation")
            node_gen = int(node_gen_raw) if node_gen_raw is not None and not isinstance(node_gen_raw, bool) else None
            node_rev = _node_revision(rec)

            explicit_lag = rec.get("lag_hours") if rec.get("lag_hours") is not None else rec.get("lag_age_hours")
            lag_age_hours: float | None = None
            if explicit_lag is not None:
                lag_age_hours = max(0.0, round(float(explicit_lag), 2))
            else:
                node_ts = _parse_utc_timestamp(
                    rec.get("updated_at") or rec.get("collected_at") or rec.get("collectedAt") or rec.get("last_synced_at")
                )
                if node_ts is not None:
                    lag_age_hours = max(0.0, round((ref_now - node_ts).total_seconds() / 3600.0, 2))

            if not is_reachable:
                sync_status = "unreachable"
                unreachable.append(inst_name)
            elif not is_present:
                sync_status = "missing"
                missing.append(inst_name)
            else:
                gen_lag = target_gen is not None and (node_gen is None or node_gen < int(target_gen))
                rev_lag = target_rev is not None and (node_rev is None or node_rev != target_rev)
                explicit_unsynced = rec.get("synced") is False or str(rec.get("sync_status") or "").lower() in ("lagging", "stale")
                if gen_lag or rev_lag or explicit_unsynced:
                    sync_status = "lagging"
                    lagging.append(inst_name)
                else:
                    sync_status = "synced"
                    eligible.append(inst_name)

            is_stale = bool(sync_status != "synced" and lag_age_hours is not None and lag_age_hours >= float(stale_hours))
            evaluated_nodes.append(
                {
                    "instance": inst_name,
                    "reachable": is_reachable,
                    "generation": node_gen,
                    "revision": node_rev,
                    "sync_status": sync_status,
                    "lag_age_hours": lag_age_hours,
                    "stale": is_stale,
                }
            )

        parts = [
            f"{lbl}={','.join(lst)}"
            for lbl, lst in (("lagging", lagging), ("missing", missing), ("unreachable", unreachable))
            if lst
        ]
        if parts:
            msg = (
                f"[DRIFT] {img_name} has out-of-sync nodes ({'; '.join(parts)}). "
                "Complete image sync on lagging nodes before opening general cluster scheduling."
            )
            img_alerts.append(msg)
            all_alerts.append(msg)

        for ev_node in evaluated_nodes:
            if ev_node["stale"]:
                s_msg = f"[STALE] {img_name} node {ev_node['instance']} has lagged for {ev_node['lag_age_hours']}h (>= {float(stale_hours)}h)."
                img_alerts.append(s_msg)
                all_alerts.append(s_msg)

        total_nodes = len(evaluated_nodes)
        audited_images.append(
            {
                "image": img_name,
                "target_generation": target_gen,
                "target_revision": target_rev,
                "synced_nodes": len(eligible),
                "total_nodes": total_nodes,
                "fully_synced": bool(total_nodes > 0 and len(eligible) == total_nodes),
                "eligible_lease_instances": eligible,
                "lagging_nodes": lagging,
                "missing_nodes": missing,
                "unreachable_nodes": unreachable,
                "alerts": img_alerts,
                "nodes": evaluated_nodes,
            }
        )

    if audited_images:
        eligible_sets = [set(img["eligible_lease_instances"]) for img in audited_images]
        common_eligible = [inst for inst in audited_images[0]["eligible_lease_instances"] if all(inst in s for s in eligible_sets)]
    else:
        common_eligible = []

    return {
        "image_count": len(audited_images),
        "stale_hours": float(stale_hours),
        "fully_synced": bool(audited_images) and all(img["fully_synced"] for img in audited_images),
        "eligible_lease_instances": common_eligible,
        "lagging_nodes": sorted({n for img in audited_images for n in img["lagging_nodes"]}),
        "missing_nodes": sorted({n for img in audited_images for n in img["missing_nodes"]}),
        "unreachable_nodes": sorted({n for img in audited_images for n in img["unreachable_nodes"]}),
        "alerts": all_alerts,
        "images": audited_images,
    }


def format_cluster_sync_table(report: dict[str, Any]) -> str:
    """Format `audit_cluster_sync` output as an ASCII status table with alerts and lease hosts."""
    rows: list[tuple[str, str, str, str, str, str]] = [("IMAGE", "INSTANCE", "GENERATION", "REVISION", "SYNC_STATUS", "STALE")]
    for img in report.get("images") or []:
        img_name = str(img.get("image") or "")
        for node in img.get("nodes") or []:
            rows.append(
                (
                    img_name,
                    str(node.get("instance") or ""),
                    str(node.get("generation")) if node.get("generation") is not None else "-",
                    str(node.get("revision") or "-"),
                    str(node.get("sync_status") or ""),
                    f"yes ({node.get('lag_age_hours')}h)" if node.get("stale") else "no",
                )
            )
    widths = [max(len(r[col]) for r in rows) for col in range(6)]
    lines = ["  ".join(r[col].ljust(widths[col]) for col in range(6)).rstrip() for r in rows]
    eligible = report.get("eligible_lease_instances") or []
    lines.extend(["", "ELIGIBLE_LEASE_INSTANCES: " + (", ".join(eligible) if eligible else "none"), "ALERTS:"])
    alerts = report.get("alerts") or []
    lines.extend([f"- {a}" for a in alerts] if alerts else ["- none"])
    return "\n".join(lines)


def rank_cluster_images(
    candidates: list[dict[str, Any]] | dict[str, Any],
    required_os: str | None = None,
) -> list[dict[str, Any]]:
    """Rank cluster VM image candidates by OS match, node sync completeness, OS version, and capacity."""
    raw_items = (candidates.get("images") or []) if isinstance(candidates, dict) else candidates
    if not isinstance(raw_items, list):
        raise ValueError("candidates must be a list of image dicts or a dict containing an 'images' list.")
    req_clean = required_os.strip() if isinstance(required_os, str) and required_os.strip() else None

    scored: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValueError(f"Candidate at index {idx} must be a dict, got {type(item).__name__}")
        entry = dict(item)
        if ("nodes" in entry or "instances" in entry) and (
            entry.get("synced_nodes") is None or entry.get("total_nodes") is None
        ):
            sync_audit = audit_cluster_sync(entry)
            if sync_audit["images"]:
                img_audit = sync_audit["images"][0]
                entry["synced_nodes"] = img_audit["synced_nodes"]
                entry["total_nodes"] = img_audit["total_nodes"]
                entry["eligible_lease_instances"] = img_audit["eligible_lease_instances"]
                entry["lagging_nodes"] = img_audit["lagging_nodes"]
                entry["sync_alerts"] = img_audit["alerts"]

        os_raw = entry.get("os_version") or entry.get("macos_version") or entry.get("os") or entry.get("image") or entry.get("name")
        os_tuple = _extract_os_version_tuple(os_raw)
        os_match = _matches_required_os(os_raw, req_clean) if req_clean else True

        synced_nodes = int(entry.get("synced_nodes") or 0)
        total_nodes = int(entry.get("total_nodes") or 0)
        fully_synced = bool(total_nodes > 0 and synced_nodes == total_nodes)
        synced_ratio = float(entry["synced_ratio"]) if entry.get("synced_ratio") is not None else ((synced_nodes / total_nodes) if total_nodes > 0 else 0.0)
        acquirable = int(entry.get("acquirable") or 0)

        os_label = str(os_raw or "unknown")
        os_desc = (
            (f"matches required_os={req_clean}" if os_match else f"os_mismatch(required={req_clean}, got={os_label})")
            if req_clean
            else f"os={os_label}"
        )
        sync_desc = f"full_sync({synced_nodes}/{total_nodes})" if fully_synced else f"partial_sync({synced_nodes}/{total_nodes}, ratio={synced_ratio:.2f})"
        entry.update(os_match=os_match, fully_synced=fully_synced, synced_ratio=synced_ratio, rank_reason=f"{os_desc}; {sync_desc}; acquirable={acquirable}")
        scored.append(((1 if os_match else 0, 1 if fully_synced else 0, synced_ratio, os_tuple, acquirable, -idx), entry))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    for rank_idx, (_, entry) in enumerate(scored, start=1):
        entry["rank"] = rank_idx
    return [entry for _, entry in scored]
