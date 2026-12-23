"""Canonical slug normalization, validation, and session/run directory allocation."""

from __future__ import annotations

import datetime as dt
import os
import re
from typing import Any
from zoneinfo import ZoneInfo

from _autorefine.common.io import save_json

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def slugify(raw: str, fallback: str = "item") -> str:
    """Convert arbitrary text into a lowercase ASCII hyphenated slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned or fallback


def validate_slug(raw: str | None, field_name: str) -> str:
    """Validate lowercase slug identifiers (`^[a-z0-9][a-z0-9_-]*$`)."""
    val = str(raw or "").strip()
    if not val or not SLUG_RE.match(val):
        raise ValueError(f"Invalid {field_name} '{raw}': must match ^[a-z0-9][a-z0-9_-]*$")
    return val


def slug_variants(raw: str | None) -> list[str]:
    """Return ordered `[exact, hyphenated, underscored]` lookup variants for `raw`."""
    if not raw:
        return []
    val = str(raw).strip()
    hyph = slugify(val, "")
    under = hyph.replace("-", "_")
    out: list[str] = []
    for item in (val, hyph, under):
        if item and item not in out:
            out.append(item)
    return out


def format_session_timestamp(now: dt.datetime) -> str:
    """Format a timezone-aware datetime as `<YYYYMMDD>T<HHMMSS><Z|+HHMM|-HHMM>`."""
    offset = now.utcoffset()
    if offset is None or offset.total_seconds() == 0:
        tz_suffix = "Z"
    else:
        total_min = int(round(offset.total_seconds() / 60.0))
        sign = "+" if total_min >= 0 else "-"
        abs_min = abs(total_min)
        tz_suffix = f"{sign}{abs_min // 60:02d}{abs_min % 60:02d}"
    return now.strftime("%Y%m%dT%H%M%S") + tz_suffix


def format_session_id(
    task: str,
    product: str,
    platform: str,
    tz_name: str = "UTC",
    now: dt.datetime | None = None,
) -> str:
    """Format `<task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>`."""
    t_slug = slugify(task, "task")
    p_slug = slugify(product, "product")
    plat_slug = slugify(platform, "platform")

    base_dt = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if base_dt.tzinfo is None:
        base_dt = base_dt.replace(tzinfo=dt.timezone.utc)

    tz_clean = tz_name.strip()
    if tz_clean.upper() in ("UTC", "Z", "ETC/UTC"):
        localized = base_dt.astimezone(dt.timezone.utc)
        stamp = localized.strftime("%Y%m%dT%H%M%SZ")
    else:
        localized = base_dt.astimezone(ZoneInfo(tz_clean))
        stamp = localized.strftime("%Y%m%dT%H%M%S%z")

    return f"{t_slug}-{p_slug}-{plat_slug}-{stamp}"


def allocate_next_run_dir(session_dir: str) -> tuple[int, str]:
    """Create and return `(run_index, run_dir)` for `run-1`, `run-2`, ... inside `session_dir`."""
    os.makedirs(session_dir, exist_ok=True)
    run_re = re.compile(r"^run-([1-9][0-9]*)$")

    while True:
        existing: list[int] = []
        for entry in os.listdir(session_dir):
            m = run_re.match(entry)
            if m and os.path.isdir(os.path.join(session_dir, entry)):
                existing.append(int(m.group(1)))
        next_idx = max(existing, default=0) + 1
        candidate = os.path.join(session_dir, f"run-{next_idx}")
        try:
            os.makedirs(candidate, exist_ok=False)
            os.makedirs(os.path.join(candidate, "cases"), exist_ok=True)
            return (next_idx, os.path.abspath(candidate))
        except FileExistsError:
            continue


AUTO_REFINE_GITIGNORE_CONTENT = "*\n!.gitignore\n!baselines/\n!baselines/*.json\n"


def ensure_auto_refine_gitignore(path: str) -> str | None:
    """Create or upgrade `<auto_refine_root>/.gitignore` so ephemeral runs are ignored while `baselines/*.json` are tracked."""
    cur = os.path.abspath(path)
    auto_refine_root: str | None = None
    while True:
        if os.path.basename(cur) == ".auto-refine":
            auto_refine_root = cur
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent

    os.makedirs(auto_refine_root, exist_ok=True)
    gitignore_path = os.path.join(auto_refine_root, ".gitignore")
    if os.path.lexists(gitignore_path):
        try:
            with open(gitignore_path, "r", encoding="utf-8") as fh:
                existing = fh.read()
        except OSError:
            return gitignore_path
        if existing.strip() == "*":
            with open(gitignore_path, "w", encoding="utf-8") as fh:
                fh.write(AUTO_REFINE_GITIGNORE_CONTENT)
        return gitignore_path
    try:
        with open(gitignore_path, "x", encoding="utf-8") as fh:
            fh.write(AUTO_REFINE_GITIGNORE_CONTENT)
    except FileExistsError:
        pass
    return gitignore_path


def allocate_session_and_run(
    runs_root: str,
    task: str = "playtest",
    product: str = "app",
    platform: str = "ios",
    tz_name: str = "UTC",
    session_id: str | None = None,
    session_dir: str | None = None,
    device: str = "",
) -> dict[str, Any]:
    """Initialize a session directory (if needed) and allocate its next `run-N` directory."""
    if session_dir:
        resolved_session = os.path.abspath(session_dir)
        resolved_id = os.path.basename(resolved_session)
    elif session_id:
        resolved_id = session_id
        resolved_session = os.path.abspath(os.path.join(runs_root, resolved_id))
    else:
        resolved_id = format_session_id(task=task, product=product, platform=platform, tz_name=tz_name)
        resolved_session = os.path.abspath(os.path.join(runs_root, resolved_id))

    ensure_auto_refine_gitignore(resolved_session)
    run_index, run_dir = allocate_next_run_dir(resolved_session)
    manifest_path = os.path.join(run_dir, "run_manifest.json")
    manifest: dict[str, Any] = {
        "session_id": resolved_id,
        "session_dir": resolved_session,
        "run_index": run_index,
        "run_dir": run_dir,
        "task": task,
        "product": product,
        "platform": platform,
        "device": device,
        "created_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cases": [],
    }
    save_json(manifest_path, manifest)
    return manifest
