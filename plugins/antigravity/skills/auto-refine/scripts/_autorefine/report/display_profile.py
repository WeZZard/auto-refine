"""Device display profile resolution and pixel-dimension heuristics for report sizing."""

from __future__ import annotations

import json
import os
from typing import Any

from _autorefine.capture.ios_doctor import resolve_simulator_display_profile

KNOWN_DISPLAY_SPECS: dict[tuple[int, int], tuple[str, float, float, str]] = {
    (1320, 2868): ("iPhone Pro Max", 460.0, 3.0, "phone"),
    (1290, 2796): ("iPhone Pro Max", 460.0, 3.0, "phone"),
    (1284, 2778): ("iPhone Plus / Pro Max", 458.0, 3.0, "phone"),
    (1260, 2736): ("iPhone Air", 460.0, 3.0, "phone"),
    (1206, 2622): ("iPhone Pro", 460.0, 3.0, "phone"),
    (1179, 2556): ("iPhone", 460.0, 3.0, "phone"),
    (1170, 2532): ("iPhone", 460.0, 3.0, "phone"),
    (1080, 2340): ("iPhone mini", 476.0, 3.0, "phone"),
    (1242, 2688): ("iPhone Max", 458.0, 3.0, "phone"),
    (1125, 2436): ("iPhone X / XS", 458.0, 3.0, "phone"),
    (828, 1792): ("iPhone 11 / XR", 326.0, 2.0, "phone"),
    (750, 1334): ("iPhone SE", 326.0, 2.0, "phone"),
    (2064, 2752): ("iPad Pro 13-inch", 264.0, 2.0, "tablet"),
    (2048, 2732): ("iPad Pro 12.9-inch", 264.0, 2.0, "tablet"),
    (1668, 2420): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"),
    (1668, 2388): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"),
    (1640, 2360): ("iPad Air", 264.0, 2.0, "tablet"),
    (1620, 2160): ("iPad", 264.0, 2.0, "tablet"),
    (1488, 2266): ("iPad mini", 326.0, 2.0, "tablet"),
}


def infer_display_profile_from_dimensions(
    width_px: int,
    height_px: int,
    platform: str = "",
) -> dict[str, Any]:
    """Infer physical screen size and PPI from pixel dimensions and platform."""
    w = max(1, int(width_px))
    h = max(1, int(height_px))
    short_px, long_px = (w, h) if w <= h else (h, w)
    plat_lower = str(platform or "").strip().lower()

    if (short_px, long_px) in KNOWN_DISPLAY_SPECS:
        name, ppi, scale, form_factor = KNOWN_DISPLAY_SPECS[(short_px, long_px)]
        source = "pixel_table"
    elif "ios" in plat_lower or "ipados" in plat_lower:
        aspect = long_px / float(max(1, short_px))
        if short_px >= 1400 or aspect < 1.6:
            name, ppi, scale, form_factor = ("iPad", 264.0, 2.0, "tablet")
        elif short_px < 500:
            name, ppi, scale, form_factor = ("iPhone Compact", 163.0, 1.0, "phone")
        else:
            name, ppi, scale, form_factor = ("iPhone", 460.0, 3.0, "phone")
        source = "platform_heuristic"
    else:
        if max(w, h) >= 1600:
            name, ppi, scale, form_factor = ("macOS Display", 220.0, 2.0, "desktop")
        else:
            name, ppi, scale, form_factor = ("Desktop Window", 110.0, 1.0, "desktop")
        source = "platform_heuristic"

    return {
        "device_name": name,
        "width_px": w,
        "height_px": h,
        "scale": scale,
        "ppi": ppi,
        "physical_width_mm": round((w / ppi) * 25.4, 2),
        "physical_height_mm": round((h / ppi) * 25.4, 2),
        "form_factor": form_factor,
        "source": source,
    }


def resolve_session_display_profile(
    session_dir: str,
    raw_map: dict[str, Any],
    packaged_paths: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Resolve physical device display metadata from recordings or captured frame sizes."""
    candidate_metas: list[str] = []
    seen_metas: set[str] = set()

    def _collect_from_run_dir(run_dir_raw: str | None) -> None:
        if not run_dir_raw:
            return
        run_abs = run_dir_raw if os.path.isabs(run_dir_raw) else os.path.abspath(os.path.join(session_dir, run_dir_raw))
        cases_dir = os.path.join(run_abs, "cases")
        if not os.path.isdir(cases_dir):
            return
        for entry in sorted(os.listdir(cases_dir)):
            mpath = os.path.join(cases_dir, entry, "recording_meta.json")
            if os.path.isfile(mpath) and mpath not in seen_metas:
                seen_metas.add(mpath)
                candidate_metas.append(mpath)

    for p in raw_map.get("paths", []):
        for key in ("baseline", "final"):
            _collect_from_run_dir((p.get(key) or {}).get("run_dir"))
        for d in p.get("defects", []):
            for key in ("before", "after"):
                _collect_from_run_dir((d.get(key) or {}).get("run_dir"))

    if os.path.isdir(session_dir):
        for entry in sorted(os.listdir(session_dir)):
            if entry.startswith("run-"):
                _collect_from_run_dir(os.path.join(session_dir, entry))

    fallback_udid: str | None = None
    for mpath in candidate_metas:
        try:
            with open(mpath, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        disp = meta.get("device_display")
        if isinstance(disp, dict) and disp.get("physical_width_mm") and disp.get("physical_height_mm"):
            return disp
        if not fallback_udid and isinstance(meta.get("udid"), str) and meta["udid"].strip():
            fallback_udid = meta["udid"].strip()

    if fallback_udid:
        try:
            resolved = resolve_simulator_display_profile(fallback_udid)
            if resolved is not None:
                return resolved
        except Exception:
            pass

    for p in packaged_paths:
        for key in ("final", "baseline"):
            snap = p.get(key) or {}
            dim = snap.get("frame_size") or snap.get("video_size")
            if isinstance(dim, list) and len(dim) == 2 and dim[0] > 0 and dim[1] > 0:
                return infer_display_profile_from_dimensions(dim[0], dim[1], str(raw_map.get("platform") or ""))
        for d in p.get("defects", []):
            for key in ("after", "before"):
                ev = d.get(key) or {}
                dim = ev.get("frame_size") or ev.get("video_size")
                if isinstance(dim, list) and len(dim) == 2 and dim[0] > 0 and dim[1] > 0:
                    return infer_display_profile_from_dimensions(dim[0], dim[1], str(raw_map.get("platform") or ""))
    return None
