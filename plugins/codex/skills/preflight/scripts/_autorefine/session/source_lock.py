"""Atomic source-artifact snapshotting and recursive HTML/CSS local asset locking."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from typing import Any
from urllib.parse import unquote, urlsplit

from _autorefine.common import (
    assert_within_real_root,
    compute_tree_manifest,
    load_json,
    save_json,
    sha256_bytes,
    sha256_file,
    utc_now_iso,
)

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
