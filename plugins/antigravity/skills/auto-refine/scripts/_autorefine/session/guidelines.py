"""Immutable content-addressed vendor design guideline cache and version matching."""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlparse

from _autorefine.common import load_json, save_json, sha256_bytes, slugify, utc_now_iso
from _autorefine.session.capabilities import canonical_platform_token


def guideline_matches_target(g: dict[str, Any], target: dict[str, Any]) -> bool:
    """Return True when guideline metadata matches the active `(platform, version, ui_technology)` tuple."""
    t_plat = canonical_platform_token(
        str(target.get("platform") or ""),
        ui_technology=str(target.get("ui_technology") or ""),
    )
    t_ver = slugify(str(target.get("version") or ""), "")
    t_tech = slugify(str(target.get("ui_technology") or ""), "")
    g_plat = canonical_platform_token(
        str(g.get("platform") or ""),
        ui_technology=str(g.get("ui_technology") or ""),
    )
    g_ver = slugify(str(g.get("version") or ""), "")
    g_tech = slugify(str(g.get("ui_technology") or ""), "")
    if t_plat and g_plat and t_plat != g_plat:
        return False
    if t_ver and g_ver and t_ver != g_ver:
        return False
    if t_tech and g_tech and t_tech != g_tech:
        return False
    return True


def save_guideline_page(
    guidelines_root: str,
    platform: str,
    version: str,
    title: str,
    url: str,
    content: str,
    ui_technology: str = "",
    slug: str = "",
) -> dict[str, Any]:
    """Save an official design guideline page as `<slug>-<sha12>.md` with exact persisted-byte SHA-256."""
    clean_url = (url or "").strip()
    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid guideline URL '{url}': expected an http:// or https:// URL.")
    if not (title or "").strip():
        raise ValueError("Guideline --title must be non-empty.")

    plat_slug = slugify(platform, "platform")
    ver_slug = slugify(version, "current")
    tech_slug = slugify(ui_technology, "") if ui_technology.strip() else ""
    folder_name = f"{plat_slug}-{ver_slug}" + (f"-{tech_slug}" if tech_slug else "")
    target_dir = os.path.abspath(os.path.join(guidelines_root, folder_name))
    os.makedirs(target_dir, exist_ok=True)

    normalized_content = content if content.endswith("\n") else (content + "\n")
    persisted_bytes = normalized_content.encode("utf-8")
    digest = sha256_bytes(persisted_bytes)
    doc_slug = slugify(slug or title, "guideline")
    md_path = os.path.join(target_dir, f"{doc_slug}-{digest[:12]}.md")
    now = utc_now_iso()

    if not os.path.isfile(md_path):
        tmp_md = f"{md_path}.{os.getpid()}.tmp"
        with open(tmp_md, "wb") as fh:
            fh.write(persisted_bytes)
        os.replace(tmp_md, md_path)

    index_path = os.path.join(target_dir, "index.json")
    index_data: dict[str, Any] = {
        "platform": platform.strip(),
        "version": version.strip(),
        "ui_technology": ui_technology.strip(),
        "pages": [],
    }
    if os.path.isfile(index_path):
        try:
            index_data = load_json(index_path)
        except (OSError, ValueError):
            pass

    entry = {
        "slug": doc_slug,
        "title": title.strip(),
        "url": clean_url,
        "platform": platform.strip(),
        "version": version.strip(),
        "ui_technology": ui_technology.strip(),
        "retrieved_at": now,
        "saved_path": md_path,
        "sha256": digest,
    }
    pages = [p for p in (index_data.get("pages") or []) if isinstance(p, dict) and p.get("saved_path") != md_path]
    pages.append(entry)
    index_data["pages"] = pages
    save_json(index_path, index_data)
    return entry
