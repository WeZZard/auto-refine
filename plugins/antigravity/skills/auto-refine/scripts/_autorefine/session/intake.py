"""Session brief, guidelines, manifest index, source locking, capability checks, and per-target baselines (Layer 3)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from urllib.parse import unquote, urlparse, urlsplit

from _autorefine.common import (
    assert_within_real_root,
    compute_tree_manifest,
    ensure_auto_refine_gitignore,
    load_json,
    locked_file,
    nearest_existing_dir,
    save_json,
    sha256_bytes,
    sha256_file,
    slugify,
    utc_now_iso,
)
from _autorefine.ledger import summarize_behaviors, summarize_defects

# --- session/brief_store.py ---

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


# --- session/guidelines.py ---

def guideline_matches_target(g: dict[str, Any], target: dict[str, Any]) -> bool:
    """Return True when guideline metadata matches the active `(platform, version)` tuple."""
    t_plat = canonical_platform_token(str(target.get("platform") or ""))
    t_ver = slugify(str(target.get("version") or ""), "")
    g_plat = canonical_platform_token(str(g.get("platform") or ""))
    g_ver = slugify(str(g.get("version") or ""), "")
    if t_plat and g_plat and t_plat != g_plat:
        return False
    if t_ver and g_ver and t_ver != g_ver:
        return False
    return True


def save_guideline_page(
    guidelines_root: str,
    platform: str,
    version: str,
    title: str,
    url: str,
    content: str,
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
    folder_name = f"{plat_slug}-{ver_slug}"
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
    entry = {
        "slug": doc_slug,
        "title": title.strip(),
        "url": clean_url,
        "platform": platform.strip(),
        "version": version.strip(),
        "retrieved_at": now,
        "saved_path": md_path,
        "sha256": digest,
    }
    with locked_file(index_path):
        index_data: dict[str, Any] = {
            "platform": platform.strip(),
            "version": version.strip(),
            "pages": [],
        }
        if os.path.isfile(index_path):
            try:
                index_data = load_json(index_path)
            except (OSError, ValueError):
                pass
        pages = [p for p in (index_data.get("pages") or []) if isinstance(p, dict) and p.get("saved_path") != md_path]
        pages.append(entry)
        index_data["pages"] = pages
        save_json(index_path, index_data)
    return entry


# --- session/manifest_store.py ---

MANIFEST_SCHEMA_VERSION = 1
_RUN_DIR_RE = re.compile(r"^run-([1-9][0-9]*)$")


def _rel_if_file(session_abs: str, rel_path: str) -> str | None:
    full = os.path.join(session_abs, rel_path)
    return rel_path if os.path.isfile(full) else None


def write_session_manifest(
    session_dir: str,
    *,
    baseline_ref: str | None = None,
) -> dict[str, Any]:
    """Scan `<session_dir>` and write `<session_dir>/manifest.json` indexing all ephemeral artifacts."""
    session_abs = os.path.abspath(session_dir)
    os.makedirs(session_abs, exist_ok=True)
    manifest_path = os.path.join(session_abs, "manifest.json")

    prev: dict[str, Any] = {}
    if os.path.isfile(manifest_path):
        try:
            prev = load_json(manifest_path)
        except (OSError, ValueError):
            prev = {}

    datasets_dir = os.path.join(session_abs, "source", "datasets")
    datasets: list[str] = []
    if os.path.isdir(datasets_dir):
        for fn in sorted(os.listdir(datasets_dir)):
            if fn.endswith(".json") and not fn.startswith("."):
                datasets.append(f"source/datasets/{fn}")

    capture_runs: list[tuple[int, str]] = []
    for entry in os.listdir(session_abs):
        m = _RUN_DIR_RE.match(entry)
        if m:
            rm = os.path.join(session_abs, entry, "run_manifest.json")
            if os.path.isfile(rm):
                capture_runs.append((int(m.group(1)), f"{entry}/run_manifest.json"))
    capture_runs.sort(key=lambda item: item[0])

    resolved_baseline_ref = baseline_ref if baseline_ref is not None else prev.get("baseline_ref")
    artifacts: dict[str, Any] = {
        "brief": _rel_if_file(session_abs, "brief.json"),
        "state": _rel_if_file(session_abs, "state.json"),
        "source_lock": _rel_if_file(session_abs, "source/lock_manifest.json"),
        "environment": _rel_if_file(session_abs, "source/environment.json"),
        "data_schema": _rel_if_file(session_abs, "source/data_schema.json"),
        "datasets": datasets,
        "data_flow": _rel_if_file(session_abs, "source/data_flow.json"),
        "behaviors": _rel_if_file(session_abs, "behaviors.json"),
        "exploration_map": _rel_if_file(session_abs, "exploration_map.json"),
        "defects": _rel_if_file(session_abs, "defects.json"),
        "capture_runs": [rel for _, rel in capture_runs],
        "report": _rel_if_file(session_abs, "report/manifest.json"),
    }

    payload: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "session_id": os.path.basename(session_abs),
        "updated_at": utc_now_iso(),
        "baseline_ref": resolved_baseline_ref,
        "artifacts": artifacts,
    }
    save_json(manifest_path, payload)
    return payload


# --- session/source_lock.py ---

VALID_SOURCE_KINDS = ("prototype", "product")
HTML_ATTR_RE = re.compile(
    r"""\b(srcset|src|href|poster)\s*=\s*(?:"([^"]*)"|'([^']*)')""",
    re.IGNORECASE,
)
CSS_URL_RE = re.compile(
    r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^"')]+))\s*\)|@import\s+(?:"([^"]*)"|'([^']*)')""",
    re.IGNORECASE,
)
IGNORED_SCHEME_PREFIXES = (
    "data:",
    "http://",
    "https://",
    "mailto:",
    "tel:",
    "javascript:",
    "about:",
    "blob:",
    "file://",
    "//",
)


def _clean_local_ref(raw_ref: str) -> str | None:
    val = (raw_ref or "").strip()
    if not val or val.startswith("#") or val.lower().startswith(IGNORED_SCHEME_PREFIXES):
        return None
    parsed = urlsplit(val)
    if parsed.scheme or parsed.netloc:
        return None
    decoded = unquote(parsed.path).strip()
    if not decoded or os.path.isabs(decoded):
        return None
    return decoded


def _extract_refs_from_css(css_text: str) -> list[str]:
    refs: list[str] = []
    for m in CSS_URL_RE.finditer(css_text):
        raw = next((g for g in m.groups() if g is not None), "")
        cleaned = _clean_local_ref(raw)
        if cleaned:
            refs.append(cleaned)
    return refs


def _extract_refs_from_html(html_text: str) -> list[str]:
    refs: list[str] = []
    for m in HTML_ATTR_RE.finditer(html_text):
        attr = (m.group(1) or "").lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        if attr == "srcset":
            for item in val.split(","):
                tokens = item.strip().split()
                if tokens:
                    cleaned = _clean_local_ref(tokens[0])
                    if cleaned:
                        refs.append(cleaned)
        else:
            cleaned = _clean_local_ref(val)
            if cleaned:
                refs.append(cleaned)
    refs.extend(_extract_refs_from_css(html_text))
    return refs


def discover_local_html_assets(html_path: str, *, allowed_root: str | None = None) -> list[tuple[str, str]]:
    """Discover local assets referenced by an HTML file and recursive CSS files, failing closed on symlink escape."""
    abs_html = os.path.abspath(html_path)
    base_dir = os.path.abspath(allowed_root) if allowed_root else os.path.dirname(abs_html)
    real_root = os.path.realpath(base_dir)
    assert_within_real_root(real_root, abs_html)

    try:
        with open(abs_html, "r", encoding="utf-8", errors="replace") as fh:
            html_text = fh.read()
    except OSError:
        return []

    found: dict[str, str] = {}
    html_dir = os.path.dirname(abs_html)
    queue: list[tuple[str, str]] = [(html_dir, ref) for ref in _extract_refs_from_html(html_text)]
    visited_css: set[str] = set()

    while queue:
        anchor_dir, rel_ref = queue.pop(0)
        cand_lex = os.path.abspath(os.path.normpath(os.path.join(anchor_dir, rel_ref)))
        if os.path.commonpath([base_dir, cand_lex]) != base_dir:
            raise ValueError(f"Asset reference '{rel_ref}' escapes source directory '{base_dir}'.")
        if os.path.lexists(cand_lex):
            assert_within_real_root(real_root, cand_lex)
        if not os.path.isfile(cand_lex):
            continue
        rel_from_base = os.path.relpath(cand_lex, base_dir).replace(os.sep, "/")
        if rel_from_base not in found:
            found[rel_from_base] = cand_lex
        if cand_lex.lower().endswith(".css") and cand_lex not in visited_css:
            visited_css.add(cand_lex)
            try:
                with open(cand_lex, "r", encoding="utf-8", errors="replace") as cfh:
                    css_text = cfh.read()
                css_dir = os.path.dirname(cand_lex)
                for nested in _extract_refs_from_css(css_text):
                    queue.append((css_dir, nested))
            except OSError:
                pass

    return sorted(found.items())


def _resolve_git_head_and_dirty(path: str) -> tuple[str | None, str]:
    git_dir = path if os.path.isdir(path) else os.path.dirname(path)
    proc = subprocess.run(
        ["git", "-C", git_dir, "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return (None, "")
    st_proc = subprocess.run(
        ["git", "-C", git_dir, "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    return (proc.stdout.strip(), st_proc.stdout or "")


def _copy_directory_into(src_dir: str, dst_dir: str) -> str | None:
    real_src_root = os.path.realpath(src_dir)
    entry_rel: str | None = None
    for dirpath, dirnames, filenames in os.walk(src_dir, followlinks=False):
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in (".git", ".auto-refine", "node_modules", "__pycache__"):
                continue
            full_d = os.path.join(dirpath, d)
            assert_within_real_root(real_src_root, full_d)
            if os.path.islink(full_d):
                raise ValueError(f"Refusing directory symlink inside source artifact: {full_d}")
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fn in sorted(filenames):
            if fn == ".DS_Store" or fn.endswith(".pyc"):
                continue
            full = os.path.join(dirpath, fn)
            assert_within_real_root(real_src_root, full)
            rel = os.path.relpath(full, src_dir)
            dst = os.path.join(dst_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(full, dst)
            if entry_rel is None and fn.lower() in ("index.html", "prototype.html", "wireframe.html"):
                entry_rel = rel.replace(os.sep, "/")
    return entry_rel


def lock_source_artifact(
    session_dir: str,
    source_path: str | list[str],
    kind: str = "prototype",
    self_reference: bool = False,
    git_commit: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Copy and lock one or more source paths into `<session_dir>/source/snapshot` without wiping sibling files."""
    if kind not in VALID_SOURCE_KINDS:
        raise ValueError(f"Unsupported source kind '{kind}'; expected one of {VALID_SOURCE_KINDS}")

    raw_paths = [source_path] if isinstance(source_path, str) else list(source_path)
    abs_paths = [os.path.abspath(p) for p in raw_paths if str(p or "").strip()]
    if not abs_paths:
        raise ValueError("lock_source_artifact requires at least one source path.")
    for p in abs_paths:
        if not os.path.exists(p):
            raise FileNotFoundError(f"Source artifact not found: {p}")

    primary_abs = abs_paths[0]
    lock_dir = os.path.join(os.path.abspath(session_dir), "source")
    manifest_path = os.path.join(lock_dir, "lock_manifest.json")
    existing_lock = load_json(manifest_path) if os.path.isfile(manifest_path) else None
    now = utc_now_iso()

    if self_reference:
        resolved_commit, dirty_status = (git_commit, "") if git_commit else _resolve_git_head_and_dirty(primary_abs)
        if os.path.isfile(primary_abs):
            digest = sha256_file(primary_abs)
        elif resolved_commit and not dirty_status.strip():
            digest = sha256_bytes(resolved_commit.encode("utf-8"))
        elif os.path.isdir(primary_abs):
            digest = compute_tree_manifest(primary_abs, include_build_dirs=False)["sha256"]
        else:
            raise FileNotFoundError(f"Source product path not found: {primary_abs}")

        if existing_lock and existing_lock.get("sha256") == digest and not force:
            return existing_lock
        if existing_lock and existing_lock.get("sha256") != digest and not force:
            raise ValueError("Session already has a locked source with a different SHA-256; pass --force.")

        os.makedirs(lock_dir, exist_ok=True)
        lock_meta: dict[str, Any] = {
            "kind": kind,
            "self_reference": True,
            "paths": abs_paths,
            "locked_path": primary_abs,
            "entry_path": primary_abs,
            "git_commit": resolved_commit,
            "sha256": digest,
            "file_count": 0,
            "files": [],
            "locked_at": now,
        }
        save_json(manifest_path, lock_meta)
        return lock_meta

    os.makedirs(lock_dir, exist_ok=True)
    tmp_snap = tempfile.mkdtemp(prefix=".snapshot_stage_", dir=lock_dir)
    entry_rel: str | None = None
    try:
        if len(abs_paths) == 1:
            src_abs = abs_paths[0]
            if os.path.isfile(src_abs):
                assert_within_real_root(os.path.realpath(os.path.dirname(src_abs)), src_abs)
                entry_rel = os.path.basename(src_abs)
                shutil.copy2(src_abs, os.path.join(tmp_snap, entry_rel))
                if src_abs.lower().endswith((".html", ".htm")):
                    for rel_asset, abs_asset in discover_local_html_assets(src_abs):
                        dst_asset = os.path.join(tmp_snap, rel_asset)
                        os.makedirs(os.path.dirname(dst_asset), exist_ok=True)
                        shutil.copy2(abs_asset, dst_asset)
            else:
                entry_rel = _copy_directory_into(src_abs, tmp_snap)
        else:
            try:
                common_root = os.path.commonpath([os.path.dirname(p) if os.path.isfile(p) else p for p in abs_paths])
            except ValueError:
                common_root = ""
            use_common = bool(common_root and common_root != os.path.sep)
            for idx, src_abs in enumerate(abs_paths):
                if os.path.isfile(src_abs):
                    base_anchor = common_root if use_common else os.path.dirname(src_abs)
                    assert_within_real_root(os.path.realpath(base_anchor), src_abs)
                    rel = (
                        os.path.relpath(src_abs, common_root).replace(os.sep, "/")
                        if use_common
                        else os.path.basename(src_abs)
                    )
                    dst = os.path.join(tmp_snap, rel)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src_abs, dst)
                    if entry_rel is None and src_abs.lower().endswith((".html", ".htm")):
                        entry_rel = rel
                    if src_abs.lower().endswith((".html", ".htm")):
                        for rel_asset, abs_asset in discover_local_html_assets(
                            src_abs, allowed_root=base_anchor
                        ):
                            dst_asset = os.path.join(tmp_snap, rel_asset)
                            os.makedirs(os.path.dirname(dst_asset), exist_ok=True)
                            shutil.copy2(abs_asset, dst_asset)
                else:
                    sub_rel = (
                        os.path.relpath(src_abs, common_root).replace(os.sep, "/")
                        if use_common and src_abs != common_root
                        else f"src_{idx}_{os.path.basename(src_abs)}"
                    )
                    sub_dst = os.path.join(tmp_snap, sub_rel) if sub_rel != "." else tmp_snap
                    os.makedirs(sub_dst, exist_ok=True)
                    sub_entry = _copy_directory_into(src_abs, sub_dst)
                    if entry_rel is None and sub_entry:
                        entry_rel = f"{sub_rel}/{sub_entry}" if sub_rel != "." else sub_entry

        tree = compute_tree_manifest(tmp_snap, include_build_dirs=True)
        if existing_lock and existing_lock.get("sha256") == tree["sha256"] and not force:
            shutil.rmtree(tmp_snap, ignore_errors=True)
            return existing_lock
        if existing_lock and existing_lock.get("sha256") != tree["sha256"] and not force:
            shutil.rmtree(tmp_snap, ignore_errors=True)
            raise ValueError("Session already has a locked source artifact with a different SHA-256; pass --force.")

        snapshot_root = os.path.join(lock_dir, "snapshot")
        old_backup: str | None = None
        if os.path.exists(snapshot_root):
            old_backup = tempfile.mkdtemp(prefix=".snapshot_old_", dir=lock_dir)
            os.rmdir(old_backup)
            os.replace(snapshot_root, old_backup)
        try:
            os.replace(tmp_snap, snapshot_root)
        except Exception:
            if old_backup and os.path.exists(old_backup) and not os.path.exists(snapshot_root):
                os.replace(old_backup, snapshot_root)
            raise
        finally:
            if old_backup and os.path.exists(old_backup):
                shutil.rmtree(old_backup, ignore_errors=True)
    except Exception:
        if os.path.exists(tmp_snap):
            shutil.rmtree(tmp_snap, ignore_errors=True)
        raise

    resolved_commit = git_commit or _resolve_git_head_and_dirty(primary_abs)[0]
    lock_meta = {
        "kind": kind,
        "self_reference": False,
        "paths": abs_paths,
        "locked_path": snapshot_root,
        "entry_path": os.path.join(snapshot_root, entry_rel) if entry_rel else snapshot_root,
        "entry_rel": entry_rel,
        "git_commit": resolved_commit,
        "sha256": tree["sha256"],
        "file_count": tree["file_count"],
        "files": tree["files"],
        "locked_at": now,
    }
    save_json(manifest_path, lock_meta)
    return lock_meta


# --- session/capabilities.py ---

SCRIPTS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
UNSUPPORTED_OS_TOKENS = ("android", "windows", "win32", "winui", "linux", "gtk", "flutter", "electron")
WEB_EXTENSIONS = (".html", ".htm", ".xhtml", ".svg")


def classify_runtime_family(
    platform: str = "",
    *,
    paths: list[str] | None = None,
    explicit_driver: str | None = None,
) -> str:
    """Resolve driver family (`web`, `macos`, `ipados`, `ios`, or `unsupported`) without tech enums."""
    if explicit_driver:
        d = explicit_driver.strip().lower()
        if d in ("web", "web_html", "playwright", "browser"):
            return "web"
        if d in ("macos", "cua-driver", "cua"):
            return "macos"
        if d in ("ipados", "ipad"):
            return "ipados"
        if d in ("ios", "iphone", "ios-simulator", "simulator", "xcuitest"):
            return "ios"
        return "unsupported"

    p = (platform or "").strip().lower()
    if any(tok in p for tok in UNSUPPORTED_OS_TOKENS):
        return "unsupported"
    if p in ("web", "webapp", "web app") or any(tok in p for tok in ("web", "html", "playwright", "browser")):
        return "web"
    if "macos" in p or "mac os" in p or "catalyst" in p:
        return "macos"
    if "ipados" in p or "ipad" in p:
        return "ipados"
    if "ios" in p or "iphone" in p:
        return "ios"

    for raw in paths or []:
        s = str(raw or "").strip().lower()
        if s.startswith(("http://", "https://")) or s.endswith(WEB_EXTENSIONS):
            return "web"
        if s.endswith(".app"):
            return "macos"
        if os.path.isdir(raw):
            for entry in ("index.html", "prototype.html", "wireframe.html", "package.json"):
                if os.path.isfile(os.path.join(raw, entry)):
                    return "web"
    return "unsupported"


def canonical_platform_token(raw_platform: str) -> str:
    """Return canonical platform token for target/guideline matching."""
    fam = classify_runtime_family(raw_platform)
    if fam != "unsupported":
        return fam
    return slugify(raw_platform, "")


def _probe_playwright_available(workspace_dir: str | None = None, skip_live_doctor: bool = False) -> dict[str, Any]:
    """Check whether Node.js, Playwright, and (in live mode) a Chromium browser are usable."""
    node_bin = shutil.which("node")
    if not node_bin:
        return {
            "ready": False,
            "verified": False,
            "family": "web",
            "driver": "playwright",
            "recorder": "html_capture.mjs",
            "reason": "Node.js ('node') is not installed on PATH.",
        }

    cwd = nearest_existing_dir(workspace_dir)
    launch_snippet = (
        "console.log('OK'); process.exit(0);"
        if skip_live_doctor
        else (
            "const sys=['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome','/Applications/Chromium.app/Contents/MacOS/Chromium','/usr/bin/google-chrome','/usr/bin/chromium'];"
            "const launch = async (pw) => {"
            "  try { const b = await pw.chromium.launch({headless:true}); await b.close(); return true; }"
            "  catch (e) { for (const x of sys) { if (fs.existsSync(x)) { const b = await pw.chromium.launch({headless:true,executablePath:x}); await b.close(); return true; } } throw e; }"
            "};"
            "launch(pwMod).then(() => { console.log('OK'); process.exit(0); }).catch((e) => { console.error(String(e)); process.exit(3); });"
        )
    )
    check_js = (
        "Promise.all([import('node:module'), import('node:fs'), import('node:path')]).then(async ([mod, fs, path]) => {"
        "let pwMod = null;"
        "const dirs = [process.cwd(), ...(process.env.NODE_PATH ? process.env.NODE_PATH.split(path.delimiter) : [])];"
        "for (const d of dirs) {"
        "  for (const c of [path.join(d,'playwright','package.json'), path.join(d,'node_modules','playwright','package.json'), path.join(d,'package.json')]) {"
        "    if (fs.existsSync(c)) { try { pwMod = mod.createRequire(c)('playwright'); break; } catch {} }"
        "  }"
        "  if (pwMod) break;"
        "}"
        "if (!pwMod) { try { pwMod = await import('playwright'); } catch { process.exit(2); } }"
        + launch_snippet
        + "});"
    )
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", check_js],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and "OK" in (proc.stdout or ""):
        return {
            "ready": True,
            "verified": not skip_live_doctor,
            "family": "web",
            "driver": "playwright",
            "recorder": "html_capture.mjs",
            "node": node_bin,
        }
    reason = (
        f"Playwright browser launch check failed: {(proc.stderr or '').strip()}"
        if proc.returncode == 3
        else (
            f"Playwright is not installed or resolvable from '{cwd}'. "
            "Install Playwright (e.g. 'npm install -D playwright') or set NODE_PATH before starting."
        )
    )
    return {
        "ready": False,
        "verified": False,
        "family": "web",
        "driver": "playwright",
        "recorder": "html_capture.mjs",
        "reason": reason,
    }


def _has_cua_driver() -> bool:
    if shutil.which("cua-driver"):
        return True
    return any(
        os.path.isdir(os.path.expanduser(p))
        for p in (
            "~/.gemini/config/plugins/cua-driver",
            "~/.claude/plugins/cua-driver",
            "~/.codex/plugins/cua-driver",
        )
    )


def _probe_platform_capability(
    family: str,
    platform_label: str,
    workspace_dir: str | None = None,
    skip_live_doctor: bool = False,
) -> dict[str, Any]:
    if family == "web":
        return _probe_playwright_available(workspace_dir, skip_live_doctor=skip_live_doctor)

    if family in ("ios", "ipados"):
        has_xcrun = bool(shutil.which("xcrun"))
        has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        if not has_xcrun or not has_ffmpeg:
            missing = [name for name, ok in (("xcrun", has_xcrun), ("ffmpeg/ffprobe", has_ffmpeg)) if not ok]
            return {
                "ready": False,
                "verified": False,
                "family": family,
                "driver": "ios-simulator",
                "recorder": "record_ios_probe.py",
                "reason": f"Missing required iOS/iPadOS capture tools: {', '.join(missing)}.",
            }
        if not skip_live_doctor:
            proc = subprocess.run(
                [sys.executable, os.path.join(SCRIPTS_ROOT, "record_ios_probe.py"), "doctor", "--platform", family],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                return {
                    "ready": False,
                    "verified": False,
                    "family": family,
                    "driver": "ios-simulator",
                    "recorder": "record_ios_probe.py",
                    "doctor_exit_code": proc.returncode,
                    "reason": f"iOS/iPadOS capture preflight exited {proc.returncode}.",
                }
        return {"ready": True, "verified": not skip_live_doctor, "family": family, "driver": "ios-simulator", "recorder": "record_ios_probe.py"}

    if family == "macos":
        has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        has_cua = _has_cua_driver()
        if not has_ffmpeg or (not skip_live_doctor and not has_cua):
            missing = [
                name
                for name, ok in (("ffmpeg/ffprobe", has_ffmpeg), ("cua-driver", has_cua or skip_live_doctor))
                if not ok
            ]
            return {
                "ready": False,
                "verified": False,
                "family": "macos",
                "driver": "cua-driver",
                "recorder": "record_macos_probe.py",
                "reason": f"Missing required macOS capture/input tools: {', '.join(missing)}.",
            }
        if not skip_live_doctor:
            proc = subprocess.run(
                [sys.executable, os.path.join(SCRIPTS_ROOT, "record_macos_probe.py"), "doctor"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                return {
                    "ready": False,
                    "verified": False,
                    "family": "macos",
                    "driver": "cua-driver",
                    "recorder": "record_macos_probe.py",
                    "doctor_exit_code": proc.returncode,
                    "reason": f"macOS capture doctor exited {proc.returncode}; complete preflight setup before running.",
                }
        return {"ready": True, "verified": not skip_live_doctor, "family": "macos", "driver": "cua-driver", "recorder": "record_macos_probe.py"}

    return {
        "ready": False,
        "verified": False,
        "family": "unsupported",
        "driver": None,
        "recorder": None,
        "reason": (
            f"No hardware-input driver and synchronized screen recorder are available for '{platform_label}'. "
            "Supported drivers are Web (Playwright), macOS (cua-driver), and iOS/iPadOS (iOS Simulator)."
        ),
    }


def check_session_capabilities(
    brief: dict[str, Any],
    workspace_dir: str | None = None,
    skip_live_doctor: bool = False,
    *,
    source_driver: str | None = None,
    destination_driver: str | None = None,
) -> dict[str, Any]:
    """Fail-closed capability check for both source and destination using NLU-selected or inferred drivers."""
    source = brief.get("source") or {}
    destination = brief.get("destination") or {}
    dest_platform = str(destination.get("platform") or "").strip()
    dest_label = dest_platform or "unspecified"
    dest_family = classify_runtime_family(dest_platform, explicit_driver=destination_driver)
    dest_res = _probe_platform_capability(
        dest_family, dest_label, workspace_dir=workspace_dir, skip_live_doctor=skip_live_doctor
    )

    if bool(source.get("self_reference", False)):
        src_res = dict(dest_res)
    else:
        src_paths = [str(p) for p in (source.get("paths") or []) if str(p).strip()]
        src_plat = str(source.get("platform") or "").strip()
        src_family = classify_runtime_family(src_plat, paths=src_paths, explicit_driver=source_driver)
        src_label = source_driver or src_plat or (src_paths[0] if src_paths else str(source.get("kind") or "prototype"))
        src_res = _probe_platform_capability(
            src_family, src_label, workspace_dir=workspace_dir, skip_live_doctor=skip_live_doctor
        )

    ready = bool(src_res.get("ready") and dest_res.get("ready"))
    verified = bool(ready and src_res.get("verified") and dest_res.get("verified") and not skip_live_doctor)
    reasons: list[str] = []
    if not src_res.get("ready") and src_res.get("reason"):
        reasons.append(f"Source capture unavailable: {src_res['reason']}")
    if not dest_res.get("ready") and dest_res.get("reason"):
        reasons.append(f"Destination capture unavailable: {dest_res['reason']}")

    return {
        "ready": ready,
        "verified": verified,
        "preliminary": bool(skip_live_doctor),
        "source": src_res,
        "destination": dest_res,
        "reasons": reasons,
        "checked_at": utc_now_iso(),
    }


# --- session/baselines.py ---

BASELINE_SCHEMA_VERSION = 1


def _git_out(cwd: str, args: list[str]) -> str | None:
    proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def resolve_baseline_path(project_path: str, target: str, platform: str) -> str:
    """Return `<project_path>/.auto-refine/baselines/<slug(target)>-<slug(platform)>.json`."""
    t_slug = slugify(target or "app", "app")
    p_slug = slugify(platform or "default", "default")
    return os.path.abspath(os.path.join(project_path, ".auto-refine", "baselines", f"{t_slug}-{p_slug}.json"))


def _hash_files_under(path: str, root: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if os.path.isfile(path):
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        out[rel] = sha256_file(path)
        return out
    if os.path.isdir(path):
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            dirnames[:] = [d for d in sorted(dirnames) if d not in (".git", ".auto-refine", "node_modules", "__pycache__")]
            for fn in sorted(filenames):
                if fn == ".DS_Store" or fn.endswith(".pyc"):
                    continue
                full = os.path.join(dirpath, fn)
                if os.path.isfile(full):
                    rel = os.path.relpath(full, root).replace(os.sep, "/")
                    out[rel] = sha256_file(full)
    return out


def collect_source_vcs_snapshot(source_paths: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Cluster source paths by Git repository root, returning `(repos, standalone_files)`."""
    by_repo: dict[str, dict[str, Any]] = {}
    standalone: list[dict[str, str]] = []

    for raw in source_paths:
        if str(raw).startswith(("http://", "https://")):
            standalone.append({"path": str(raw), "sha256": ""})
            continue
        abs_p = os.path.abspath(raw)
        if not os.path.exists(abs_p):
            continue
        probe_dir = abs_p if os.path.isdir(abs_p) else os.path.dirname(abs_p)
        repo_root = _git_out(probe_dir, ["rev-parse", "--show-toplevel"])
        commit = _git_out(repo_root, ["rev-parse", "HEAD"]) if repo_root else None

        if repo_root and commit:
            repo_real = os.path.realpath(repo_root)
            rel_p = os.path.relpath(os.path.realpath(abs_p), repo_real).replace(os.sep, "/")
            entry = by_repo.get(repo_real)
            if entry is None:
                remote = _git_out(repo_real, ["remote", "get-url", "origin"]) or ""
                status = _git_out(repo_real, ["status", "--porcelain", "--", rel_p]) or ""
                entry = {
                    "root": repo_real,
                    "remote": remote,
                    "commit": commit,
                    "dirty": bool(status.strip()),
                    "paths": [],
                    "files": {},
                }
                by_repo[repo_real] = entry
            if rel_p not in entry["paths"]:
                entry["paths"].append(rel_p)
                st = _git_out(repo_real, ["status", "--porcelain", "--", rel_p]) or ""
                if st.strip():
                    entry["dirty"] = True
            entry["files"].update(_hash_files_under(os.path.realpath(abs_p), repo_real))
        else:
            if os.path.isfile(abs_p):
                standalone.append({"path": abs_p, "sha256": sha256_file(abs_p)})
            else:
                for rel, digest in sorted(_hash_files_under(abs_p, abs_p).items()):
                    standalone.append({"path": os.path.join(abs_p, rel), "sha256": digest})

    repos = [by_repo[k] for k in sorted(by_repo)]
    for r in repos:
        r["paths"].sort()
    return (repos, standalone)


def compute_incremental_scope(
    baseline_path: str,
    brief: dict[str, Any],
) -> dict[str, Any]:
    """Compare current source and destination state against committed baseline via path-scoped `git diff`."""
    if not os.path.isfile(baseline_path):
        return {
            "has_baseline": False,
            "baseline_path": os.path.abspath(baseline_path),
            "full_build_required": True,
            "source_changed": True,
            "destination_changed": False,
            "os_version_changed": False,
            "changed_source_files": [],
            "changed_destination_files": [],
            "pending_items": [],
            "divergences": [],
        }

    baseline = load_json(baseline_path)
    src_base = baseline.get("source") or {}
    dest_base = baseline.get("destination") or {}
    curr_dest = brief.get("destination") or {}

    changed_source_files: list[str] = []
    for repo in src_base.get("repos") or []:
        if not isinstance(repo, dict):
            continue
        root = str(repo.get("root") or "")
        commit = str(repo.get("commit") or "")
        paths = [str(p) for p in (repo.get("paths") or []) if str(p).strip()]
        if root and os.path.isdir(root) and commit and paths:
            diff_out = _git_out(root, ["diff", "--name-only", commit, "--", *paths])
            if diff_out:
                for ln in diff_out.splitlines():
                    if ln.strip():
                        changed_source_files.append(ln.strip())
            stored_files = repo.get("files") if isinstance(repo.get("files"), dict) else {}
            if repo.get("dirty") and stored_files:
                for rel, prev_sha in stored_files.items():
                    full = os.path.join(root, rel)
                    if not os.path.isfile(full) or sha256_file(full) != prev_sha:
                        if rel not in changed_source_files:
                            changed_source_files.append(rel)

    for sf in src_base.get("standalone_files") or []:
        if not isinstance(sf, dict):
            continue
        sp = str(sf.get("path") or "")
        prev_sha = str(sf.get("sha256") or "")
        if sp and prev_sha and (not os.path.isfile(sp) or sha256_file(sp) != prev_sha):
            changed_source_files.append(sp)

    changed_dest_files: list[str] = []
    proj_path = str(curr_dest.get("project_path") or "")
    dest_commit = str(dest_base.get("commit") or "")
    watch_paths = [str(p) for p in (dest_base.get("watch_paths") or []) if str(p).strip()]
    if proj_path and os.path.isdir(proj_path) and dest_commit:
        repo_root = _git_out(proj_path, ["rev-parse", "--show-toplevel"])
        if repo_root:
            args = ["diff", "--name-only", dest_commit]
            if watch_paths:
                args.extend(["--", *watch_paths])
            diff_out = _git_out(repo_root, args)
            if diff_out:
                changed_dest_files = [ln.strip() for ln in diff_out.splitlines() if ln.strip()]

    prev_ver = str(dest_base.get("version") or "").strip()
    curr_ver = str(curr_dest.get("version") or "").strip()
    os_version_changed = bool(prev_ver and curr_ver and prev_ver != curr_ver)

    pending_items = [p for p in (baseline.get("pending_items") or []) if isinstance(p, dict)]
    divergences = [d for d in (baseline.get("divergences") or []) if isinstance(d, dict)]

    return {
        "has_baseline": True,
        "baseline_path": os.path.abspath(baseline_path),
        "full_build_required": False,
        "source_changed": len(changed_source_files) > 0,
        "destination_changed": len(changed_dest_files) > 0,
        "os_version_changed": os_version_changed,
        "changed_source_files": sorted(set(changed_source_files)),
        "changed_destination_files": sorted(set(changed_dest_files)),
        "pending_items": pending_items,
        "divergences": divergences,
    }


def bank_baseline(
    session_dir: str,
    brief: dict[str, Any],
    *,
    completed: bool,
    watch_paths: list[str] | None = None,
    baseline_path: str | None = None,
) -> dict[str, Any]:
    """Write or update `<product_root>/.auto-refine/baselines/<target>-<platform>.json` from current session."""
    session_abs = os.path.abspath(session_dir)
    dest = brief.get("destination") or {}
    source = brief.get("source") or {}
    project_path = str(dest.get("project_path") or os.getcwd())
    target = str(dest.get("target") or dest.get("name") or "app")
    platform = str(dest.get("platform") or "default")

    resolved_path = os.path.abspath(baseline_path) if baseline_path else resolve_baseline_path(project_path, target, platform)
    prev: dict[str, Any] = load_json(resolved_path) if os.path.isfile(resolved_path) else {}

    src_paths = [str(p) for p in (source.get("paths") or []) if str(p).strip()]
    if source.get("self_reference"):
        repos, standalone = ([], [])
    else:
        repos, standalone = collect_source_vcs_snapshot(src_paths)

    dest_repo_root = _git_out(project_path, ["rev-parse", "--show-toplevel"]) if os.path.isdir(project_path) else None
    dest_commit = _git_out(dest_repo_root, ["rev-parse", "HEAD"]) if dest_repo_root else None

    resolved_watch: list[str]
    if watch_paths is not None:
        resolved_watch = [str(w).strip() for w in watch_paths if str(w).strip()]
    elif (prev.get("destination") or {}).get("watch_paths"):
        resolved_watch = list(prev["destination"]["watch_paths"])
    elif dest_repo_root:
        rel_proj = os.path.relpath(os.path.realpath(project_path), os.path.realpath(dest_repo_root)).replace(os.sep, "/")
        resolved_watch = [rel_proj] if rel_proj != "." else ["."]
    else:
        resolved_watch = []

    pending_items: list[dict[str, Any]] = []
    if not completed:
        beh_path = os.path.join(session_abs, "behaviors.json")
        if os.path.isfile(beh_path):
            beh_sum = summarize_behaviors(beh_path) or {}
            for item in beh_sum.get("missing_behaviors") or []:
                pending_items.append({"kind": "behavior", **item})
        def_path = os.path.join(session_abs, "defects.json")
        if os.path.isfile(def_path):
            def_sum = summarize_defects(def_path)
            for item in def_sum.get("open_defects") or []:
                pending_items.append({"kind": "defect", **item})

    payload: dict[str, Any] = {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "updated_at": utc_now_iso(),
        "source": (
            {"kind": "product", "self_reference": True}
            if source.get("self_reference")
            else {
                "kind": str(source.get("kind") or "prototype"),
                "repos": repos,
                "standalone_files": standalone,
            }
        ),
        "destination": {
            "kind": "product",
            "name": str(dest.get("name") or target),
            "target": target,
            "platform": platform,
            **({"version": str(dest["version"])} if dest.get("version") else {}),
            "commit": dest_commit,
            "watch_paths": resolved_watch,
        },
        "completed": bool(completed),
        "pending_items": pending_items,
        "divergences": list(prev.get("divergences") or []),
    }

    os.makedirs(os.path.dirname(resolved_path), exist_ok=True)
    ensure_auto_refine_gitignore(resolved_path)
    save_json(resolved_path, payload)
    return {"baseline_path": resolved_path, **payload}


def record_baseline_divergence(
    baseline_path: str,
    *,
    divergence_id: str,
    summary: str,
    rationale: str = "",
    backport_suggestion: str = "",
    edge_id: str = "",
    defect_id: str = "",
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Record or update a product-only divergence in a committed per-target baseline file."""
    abs_path = os.path.abspath(baseline_path)
    if not summary.strip():
        raise ValueError("Divergence --summary must be non-empty.")
    data: dict[str, Any] = (
        load_json(abs_path)
        if os.path.isfile(abs_path)
        else {
            "schema_version": BASELINE_SCHEMA_VERSION,
            "updated_at": utc_now_iso(),
            "source": {},
            "destination": {},
            "completed": False,
            "pending_items": [],
            "divergences": [],
        }
    )
    divs: list[dict[str, Any]] = data.setdefault("divergences", [])
    now = utc_now_iso()
    entry: dict[str, Any] = {
        "divergence_id": divergence_id.strip(),
        "summary": summary.strip(),
        "rationale": rationale.strip(),
        "backport_suggestion": backport_suggestion.strip(),
        "edge_id": edge_id.strip(),
        "defect_id": defect_id.strip(),
        "changed_files": [f.strip() for f in (changed_files or []) if f.strip()],
        "updated_at": now,
    }
    for idx, existing in enumerate(divs):
        if isinstance(existing, dict) and existing.get("divergence_id") == entry["divergence_id"]:
            entry["created_at"] = existing.get("created_at") or now
            divs[idx] = entry
            break
    else:
        entry["created_at"] = now
        divs.append(entry)

    data["updated_at"] = now
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    ensure_auto_refine_gitignore(abs_path)
    save_json(abs_path, data)
    return entry
