"""Session brief, guidelines, manifest index, source locking, capability checks, and per-target baselines (Layer 3)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from typing import Any, Iterator
from urllib.parse import unquote, urlparse, urlsplit
from zoneinfo import ZoneInfo

from _autorefine.primitives import (
    add_command, allocate_session_and_run, assert_within_real_root, atomic_write_bytes, compute_tree_manifest,
    ensure_auto_refine_gitignore, format_session_id, load_json, locked_file, locked_files, nearest_existing_dir,
    parse_clock_or_iso, reserve_new_session_dir, resolve_now, save_json,
    sha256_bytes, sha256_file, slugify, utc_now_iso,
)
from _autorefine.task_registry import TaskRegistry
from _autorefine.worktrees import Worktree
from _autorefine.ledgers import (
    init_defects_file, load_defects, summarize_defects, summarize_defects_data,
)
from _autorefine.exploration_map import (
    ExplorationMap, init_exploration_map, load_map, summarize_behaviors_data,
)

BRIEF_SCHEMA_VERSION = 2
MANIFEST_SCHEMA_VERSION = 1
BASELINE_SCHEMA_VERSION = 1
VALID_SOURCE_KINDS = ("prototype", "product")
SCRIPTS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UNSUPPORTED_OS_TOKENS = ("android", "windows", "win32", "winui", "linux", "gtk", "flutter", "electron")
WEB_EXTENSIONS = (".html", ".htm", ".xhtml", ".svg")
_EXCLUDED_DIRS = frozenset({".git", ".auto-refine", "node_modules", "__pycache__"})
_ENTRY_HTML_NAMES = frozenset({"index.html", "prototype.html", "wireframe.html"})
_LOCK_KEYS = ("locked_path", "entry_path", "sha256", "locked_at")
_RUN_DIR_RE = re.compile(r"^run-([1-9][0-9]*)$")
_MANIFEST_ARTIFACTS = (
    ("brief", "brief.json"), ("state", "state.json"), ("source_lock", "source/lock_manifest.json"),
    ("source_metadata", "source/metadata.json"), ("discovery", "source/discovery.json"),
    ("environment", "source/environment.json"), ("data_schema", "source/data_schema.json"),
    ("data_flow", "source/data_flow.json"),
    ("exploration_map", "exploration_map.json"), ("defects", "defects.json"), ("report", "report/manifest.json"),
)
_DRIVER_FAMILIES = {
    "web": "web", "web_html": "web", "playwright": "web", "browser": "web",
    "macos": "macos", "cua-driver": "macos", "cua": "macos",
    "ipados": "ipados", "ipad": "ipados",
    "ios": "ios", "iphone": "ios", "ios-simulator": "ios", "simulator": "ios", "xcuitest": "ios",
}
_CUA_PLUGIN_DIRS = (
    "~/.gemini/config/plugins/cua-driver", "~/.claude/plugins/cua-driver", "~/.codex/plugins/cua-driver",
)
HTML_ATTR_RE = re.compile(r"""\b(srcset|src|href|poster)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
CSS_URL_RE = re.compile(
    r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^"')]+))\s*\)|@import\s+(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE,
)
IGNORED_SCHEME_PREFIXES = (
    "data:", "http://", "https://", "mailto:", "tel:", "javascript:", "about:", "blob:", "file://", "//",
)


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _git_out(cwd: str, args: list[str]) -> str | None:
    proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _load_optional_json(path: str, *, ignore_errors: bool = False) -> dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        return load_json(path)
    except (OSError, ValueError):
        if not ignore_errors:
            raise
        return {}


def _save_baseline_json(abs_path: str, payload: dict[str, Any]) -> None:
    with Worktree.project_edit(abs_path):
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        ensure_auto_refine_gitignore(abs_path)
        save_json(abs_path, payload)


def _walk_source_files(root_dir: str, *, strict_links: bool = False) -> Iterator[tuple[str, str]]:
    real_root = os.path.realpath(root_dir)
    for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
        kept: list[str] = []
        for dirname in sorted(dirnames):
            if dirname in _EXCLUDED_DIRS:
                continue
            full_dir = os.path.join(dirpath, dirname)
            if strict_links:
                assert_within_real_root(real_root, full_dir)
                if os.path.islink(full_dir):
                    raise ValueError(f"Refusing directory symlink inside source artifact: {full_dir}")
            kept.append(dirname)
        dirnames[:] = kept

        for filename in sorted(filenames):
            if filename == ".DS_Store" or filename.endswith(".pyc"):
                continue
            full_path = os.path.join(dirpath, filename)
            if strict_links:
                assert_within_real_root(real_root, full_path)
            if strict_links or os.path.isfile(full_path):
                yield full_path, os.path.relpath(full_path, root_dir)


def _normalize_paths(raw_paths: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in raw_paths or []:
        text = str(raw or "").strip()
        if not text:
            continue
        norm = text if text.startswith(("http://", "https://")) else os.path.abspath(text)
        if norm not in out:
            out.append(norm)
    return out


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
    for match in CSS_URL_RE.finditer(css_text):
        raw_ref = next((group for group in match.groups() if group is not None), "")
        cleaned = _clean_local_ref(raw_ref)
        if cleaned is not None:
            refs.append(cleaned)
    return refs


def _extract_refs_from_html(html_text: str) -> list[str]:
    refs: list[str] = []
    for match in HTML_ATTR_RE.finditer(html_text):
        attr = (match.group(1) or "").lower()
        val = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        items = [tok.split()[0] for tok in val.split(",") if tok.strip()] if attr == "srcset" else [val]
        for item in items:
            cleaned = _clean_local_ref(item)
            if cleaned is not None:
                refs.append(cleaned)
    refs.extend(_extract_refs_from_css(html_text))
    return refs


def _hash_files_under(path: str, root: str) -> dict[str, str]:
    if os.path.isfile(path):
        return {os.path.relpath(path, root).replace(os.sep, "/"): sha256_file(path)}
    if not os.path.isdir(path):
        return {}
    return {os.path.relpath(full, root).replace(os.sep, "/"): sha256_file(full) for full, _ in _walk_source_files(path)}


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class SessionBrief:
    """Manages `<session_dir>/brief.json` updates and `<session_dir>/manifest.json` indexing."""

    def __init__(self, brief_path: str) -> None:
        self.brief_path = os.path.abspath(brief_path)

    @classmethod
    def _resolve_source(
        cls, prev_source: dict[str, Any], *, source_kind: str | None,
        source_paths: list[str] | None, self_reference: bool | None,
    ) -> tuple[dict[str, Any], bool]:
        resolved_paths = _normalize_paths(source_paths) if source_paths is not None else list(prev_source.get("paths") or [])

        if source_kind is not None:
            if source_kind not in VALID_SOURCE_KINDS:
                raise ValueError(f"Invalid source_kind '{source_kind}'; expected one of {VALID_SOURCE_KINDS}")
            kind = source_kind
        elif prev_source.get("kind") in VALID_SOURCE_KINDS:
            kind = str(prev_source["kind"])
        elif resolved_paths and not self_reference:
            kind = "prototype"
        else:
            kind = "product"

        if kind == "prototype":
            is_self = False
            source: dict[str, Any] = {"kind": "prototype", "paths": resolved_paths}
        else:
            if self_reference is not None:
                is_self = bool(self_reference)
            elif not resolved_paths:
                is_self = bool(prev_source.get("self_reference", True))
            else:
                is_self = False
            source = {"kind": "product", "self_reference": is_self}
            if not is_self:
                source["paths"] = resolved_paths

        def selection(value: dict[str, Any]) -> tuple[Any, bool, tuple[str, ...]]:
            is_self = bool(value.get("self_reference", False))
            return value.get("kind"), is_self, () if is_self else tuple(value.get("paths") or [])

        changed = selection(prev_source) != selection(source)
        if prev_source and not changed:
            for lock_key in _LOCK_KEYS:
                if lock_key in prev_source:
                    source[lock_key] = prev_source[lock_key]
        return source, changed

    @classmethod
    def _resolve_destination(
        cls, prev_dest: dict[str, Any], *, destination_name: str | None, project_path: str | None,
        destination_target: str | None, destination_platform: str | None, destination_version: str | None,
    ) -> tuple[dict[str, Any], bool]:
        prev_platform = str(prev_dest.get("platform") or "").strip()
        prev_version = str(prev_dest.get("version") or "").strip()
        platform_changed = (
            destination_platform is not None and bool(prev_platform)
            and slugify(destination_platform, "") != slugify(prev_platform, "")
        )

        resolved_platform = destination_platform.strip() if destination_platform is not None else str(prev_dest.get("platform") or "")
        if destination_version is not None:
            resolved_version = destination_version.strip()
        elif platform_changed:
            resolved_version = ""
        else:
            resolved_version = str(prev_dest.get("version") or "")

        if project_path is not None:
            resolved_project = os.path.abspath(project_path) if project_path.strip() else ""
        else:
            resolved_project = str(prev_dest.get("project_path") or os.getcwd())

        destination: dict[str, Any] = {
            "kind": "product", "project_path": resolved_project, "platform": resolved_platform,
            "name": destination_name.strip() if destination_name is not None else str(prev_dest.get("name") or ""),
            "target": destination_target.strip() if destination_target is not None else str(prev_dest.get("target") or ""),
        }
        if resolved_version:
            destination["version"] = resolved_version

        target_changed = bool(
            (prev_platform or prev_version) and (prev_platform, prev_version) != (resolved_platform, resolved_version)
        )
        return destination, target_changed

    def init_or_update(
        self, *, source_kind: str | None = None, source_paths: list[str] | None = None,
        self_reference: bool | None = None, instructions: list[str] | None = None,
        destination_name: str | None = None, project_path: str | None = None,
        destination_target: str | None = None, destination_platform: str | None = None,
        destination_version: str | None = None, named_references: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Create or incrementally update `<session_dir>/brief.json` under canonical brief + lock_manifest locks."""
        lock_manifest_path = os.path.join(os.path.dirname(self.brief_path), "source", "lock_manifest.json")
        with locked_files(self.brief_path, lock_manifest_path):
            now = utc_now_iso()
            existing = _load_optional_json(self.brief_path)
            prev_source = dict(existing.get("source") or {})
            prev_cap_sig = self._capability_input_signature(existing) if existing else None

            source, source_changed = self._resolve_source(
                prev_source, source_kind=source_kind, source_paths=source_paths, self_reference=self_reference,
            )

            inst_list = [dict(item) for item in (existing.get("instructions") or []) if isinstance(item, dict)]
            for raw_quote in instructions or []:
                if str(raw_quote).strip():
                    inst_list.append({"sequence": len(inst_list) + 1, "quote": str(raw_quote), "added_at": now})

            prev_dest = dict(existing.get("destination") or {})
            destination, target_changed = self._resolve_destination(
                prev_dest, destination_name=destination_name, project_path=project_path,
                destination_target=destination_target, destination_platform=destination_platform,
                destination_version=destination_version,
            )

            guidelines_list = [g for g in (existing.get("guidelines") or []) if isinstance(g, dict)]
            if target_changed:
                guidelines_list = [g for g in guidelines_list if GuidelineStore.matches_target(g, destination)]

            refs = list(existing.get("named_references") or [])
            if named_references:
                by_name = {str(r.get("name") or ""): r for r in refs if isinstance(r, dict)}
                for ref in named_references:
                    if not isinstance(ref, dict):
                        continue
                    ref_name = str(ref.get("name") or "").strip()
                    if ref_name:
                        by_name[ref_name] = ref
                refs = list(by_name.values())

            candidate_brief: dict[str, Any] = {
                "schema_version": BRIEF_SCHEMA_VERSION, "created_at": existing.get("created_at") or now,
                "updated_at": now, "source": source, "instructions": inst_list, "named_references": refs,
                "destination": destination, "guidelines": guidelines_list,
                "capabilities": existing.get("capabilities"),
            }
            if prev_cap_sig is not None and self._capability_input_signature(candidate_brief) != prev_cap_sig:
                candidate_brief["capabilities"] = None

            # Invalidate stale source/lock_manifest.json BEFORE committing a changed brief selection so an
            # invalidation I/O failure can never leave brief.json pointing to B while lock_manifest.json still serves A.
            if existing and source_changed and os.path.isfile(lock_manifest_path):
                save_json(
                    lock_manifest_path,
                    {
                        "invalidated": True,
                        "reason": "source_selection_changed",
                        "invalidated_at": now,
                    },
                )
            save_json(self.brief_path, candidate_brief)
            return candidate_brief

    @staticmethod
    def _capability_input_signature(brief: dict[str, Any]) -> tuple[Any, ...]:
        src = brief.get("source") or {}
        dst = brief.get("destination") or {}
        return (
            src.get("kind"),
            bool(src.get("self_reference")),
            tuple(src.get("paths") or []),
            dst.get("platform"),
            dst.get("version"),
            dst.get("project_path"),
        )

    def attach_guideline(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Transactionally attach a verified vendor guideline entry to `brief.json`."""
        with locked_file(self.brief_path):
            brief = load_json(self.brief_path)
            dest = brief.get("destination") or {}
            if not GuidelineStore.matches_target(entry, dest):
                raise ValueError(
                    f"Guideline ({entry['platform']} {entry['version']}) does not match brief destination "
                    f"({dest.get('platform')} {dest.get('version', '')})."
                )
            guidelines = [
                g for g in (brief.get("guidelines") or []) if isinstance(g, dict) and g.get("slug") != entry["slug"]
            ]
            guidelines.append(entry)
            brief["guidelines"] = guidelines
            brief["updated_at"] = utc_now_iso()
            save_json(self.brief_path, brief)
            return brief

    def merge_capabilities(self, expected_sig: tuple[Any, ...], capabilities: dict[str, Any]) -> dict[str, Any]:
        """Transactionally merge capability check results into `brief.json` without clobbering concurrent or authoritative checks."""
        with locked_file(self.brief_path):
            current = load_json(self.brief_path)
            if self._capability_input_signature(current) != expected_sig:
                return current
            existing_caps = current.get("capabilities")
            existing_authoritative = isinstance(existing_caps, dict) and not bool(existing_caps.get("preliminary", False))
            incoming_preliminary = bool(capabilities.get("preliminary", False))
            if existing_authoritative and incoming_preliminary:
                # Never allow a late preliminary (--skip-live-doctor) check to overwrite an authoritative live check (pass or fail).
                return current
            current["capabilities"] = capabilities
            current["updated_at"] = utc_now_iso()
            save_json(self.brief_path, current)
            return current

    @classmethod
    def write_manifest(cls, session_dir: str, *, baseline_ref: str | None = None) -> dict[str, Any]:
        """Scan `<session_dir>` and write `<session_dir>/manifest.json` indexing all ephemeral artifacts."""
        session_abs = os.path.abspath(session_dir)
        os.makedirs(session_abs, exist_ok=True)
        manifest_path = os.path.join(session_abs, "manifest.json")
        prev = _load_optional_json(manifest_path, ignore_errors=True)

        datasets_dir = os.path.join(session_abs, "source", "datasets")
        datasets = (
            [f"source/datasets/{fn}" for fn in sorted(os.listdir(datasets_dir)) if fn.endswith(".json") and not fn.startswith(".")]
            if os.path.isdir(datasets_dir) else []
        )

        capture_runs: list[tuple[int, str]] = []
        for entry in os.listdir(session_abs):
            match = _RUN_DIR_RE.match(entry)
            if not match:
                continue
            if os.path.isfile(os.path.join(session_abs, entry, "run_manifest.json")):
                capture_runs.append((int(match.group(1)), f"{entry}/run_manifest.json"))
        capture_runs.sort()

        artifacts: dict[str, Any] = {
            key: (rel if os.path.isfile(os.path.join(session_abs, rel)) else None) for key, rel in _MANIFEST_ARTIFACTS
        }
        if os.path.isfile(os.path.join(session_abs, "report", "current.json")):
            artifacts["report"] = "report/current.json"
        artifacts["datasets"] = datasets
        artifacts["capture_runs"] = [rel for _, rel in capture_runs]

        source_urls: list[str] = []
        brief_data = _load_optional_json(os.path.join(session_abs, "brief.json"), ignore_errors=True)
        for p in ((brief_data.get("source") or {}).get("paths") or []):
            if isinstance(p, str) and p.startswith(("http://", "https://")) and p not in source_urls:
                source_urls.append(p)
        lock_data = _load_optional_json(os.path.join(session_abs, "source", "lock_manifest.json"), ignore_errors=True)
        if not lock_data.get("invalidated"):
            for u in (lock_data.get("remote_urls") or []):
                if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in source_urls:
                    source_urls.append(u)

        payload: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION, "session_id": os.path.basename(session_abs),
            "updated_at": utc_now_iso(),
            "baseline_ref": baseline_ref if baseline_ref is not None else prev.get("baseline_ref"),
            "source_urls": source_urls,
            "artifacts": artifacts,
        }
        save_json(manifest_path, payload)
        return payload


class SourceLocker:
    """Atomically snapshots and hashes source artifacts into content-addressed `<session_dir>/source/snapshots/<sha16>`."""

    def __init__(self, session_dir: str) -> None:
        self.session_dir = os.path.abspath(session_dir)
        self.lock_dir = os.path.join(self.session_dir, "source")
        self.snapshots_dir = os.path.join(self.lock_dir, "snapshots")
        self.manifest_path = os.path.join(self.lock_dir, "lock_manifest.json")

    @classmethod
    def discover_local_html_assets(cls, html_path: str, *, allowed_root: str | None = None) -> list[tuple[str, str]]:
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
        queue: list[tuple[str, str]] = [(os.path.dirname(abs_html), ref) for ref in _extract_refs_from_html(html_text)]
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

            found.setdefault(os.path.relpath(cand_lex, base_dir).replace(os.sep, "/"), cand_lex)
            if cand_lex.lower().endswith(".css") and cand_lex not in visited_css:
                visited_css.add(cand_lex)
                try:
                    with open(cand_lex, "r", encoding="utf-8", errors="replace") as cfh:
                        css_refs = _extract_refs_from_css(cfh.read())
                    queue.extend((os.path.dirname(cand_lex), nested) for nested in css_refs)
                except OSError:
                    pass
        return sorted(found.items())

    @classmethod
    def _copy_directory_into(cls, src_dir: str, dst_dir: str) -> str | None:
        entry_rel: str | None = None
        for full, rel in _walk_source_files(src_dir, strict_links=True):
            dst = os.path.join(dst_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(full, dst)
            if entry_rel is None and os.path.basename(full).lower() in _ENTRY_HTML_NAMES:
                entry_rel = rel.replace(os.sep, "/")
        return entry_rel

    @classmethod
    def selection_fingerprint(
        cls, *, kind: str, self_reference: bool, paths: list[str], remote_urls: list[str] | None = None
    ) -> str:
        """Compute canonical SHA-256 fingerprint for a source selection (kind, self_reference, local paths, URLs)."""
        locals_norm: list[str] = []
        urls_norm: list[str] = []
        for raw in [*paths, *(remote_urls or [])]:
            text = str(raw or "").strip()
            if not text:
                continue
            if text.startswith(("http://", "https://")):
                if text not in urls_norm:
                    urls_norm.append(text)
            elif not self_reference:
                norm = os.path.realpath(text) if os.path.exists(text) else os.path.abspath(text)
                if norm not in locals_norm:
                    locals_norm.append(norm)
        payload = {
            "kind": str(kind or "prototype"),
            "self_reference": bool(self_reference),
            "local_paths": locals_norm,
            "remote_urls": urls_norm,
        }
        return sha256_bytes(json.dumps(payload, sort_keys=True).encode("utf-8"))

    @classmethod
    def _stage_file_and_assets(cls, src_abs: str, rel: str, base_anchor: str, tmp_snap: str) -> list[tuple[str, str]]:
        assert_within_real_root(os.path.realpath(base_anchor), src_abs)
        dst = os.path.join(tmp_snap, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src_abs, dst)
        staged_pairs: list[tuple[str, str]] = [(src_abs, rel)]
        if src_abs.lower().endswith((".html", ".htm")):
            for rel_asset, abs_asset in cls.discover_local_html_assets(src_abs, allowed_root=base_anchor):
                dst_asset = os.path.join(tmp_snap, rel_asset)
                os.makedirs(os.path.dirname(dst_asset), exist_ok=True)
                shutil.copy2(abs_asset, dst_asset)
                staged_pairs.append((abs_asset, rel_asset))
        return staged_pairs

    @classmethod
    def _check_existing_lock(cls, existing: dict[str, Any] | None, digest: str, force: bool, msg: str) -> bool:
        if existing and not existing.get("invalidated") and not force:
            if existing.get("sha256") == digest:
                return True
            raise ValueError(msg)
        return False

    def _lock_self_reference(
        self, *, abs_paths: list[str], primary_abs: str, git_dir: str, kind: str,
        git_commit: str | None, resolved_commit: str | None,
        existing_lock: dict[str, Any] | None, force: bool, now: str,
    ) -> dict[str, Any]:
        dirty = "" if git_commit else (_git_out(git_dir, ["status", "--porcelain"]) or "")
        if os.path.isfile(primary_abs):
            digest = sha256_file(primary_abs)
        elif resolved_commit and not dirty.strip():
            digest = sha256_bytes(resolved_commit.encode("utf-8"))
        else:
            digest = compute_tree_manifest(primary_abs, include_build_dirs=False)["sha256"]

        is_identical = self._check_existing_lock(
            existing_lock, digest, force,
            "Session already has a locked source with a different SHA-256; pass --force.",
        )
        if is_identical and existing_lock is not None:
            return existing_lock

        lock_meta: dict[str, Any] = {
            "kind": kind, "self_reference": True, "paths": abs_paths, "locked_path": primary_abs,
            "entry_path": primary_abs, "git_commit": resolved_commit, "sha256": digest,
            "file_count": 0, "files": [], "locked_at": now,
        }
        save_json(self.manifest_path, lock_meta)
        return lock_meta

    def _stage_paths_into(self, abs_paths: list[str], tmp_snap: str) -> tuple[str | None, dict[str, str]]:
        """Stage paths into `tmp_snap` and return `(entry_rel, staged_hash_by_abs_path)`."""
        staged_hashes: dict[str, str] = {}
        if len(abs_paths) == 1 and os.path.isdir(abs_paths[0]):
            entry_rel = self._copy_directory_into(abs_paths[0], tmp_snap)
            for full, rel in _walk_source_files(tmp_snap):
                staged_hashes[os.path.join(abs_paths[0], rel)] = sha256_file(full)
            return entry_rel, staged_hashes

        try:
            common_root = os.path.commonpath([os.path.dirname(p) if os.path.isfile(p) else p for p in abs_paths])
        except ValueError:
            common_root = ""

        use_common = len(abs_paths) > 1 and bool(common_root and common_root != os.path.sep)
        entry_rel: str | None = None

        for idx, src_abs in enumerate(abs_paths):
            if os.path.isfile(src_abs):
                base_anchor = common_root if use_common else os.path.dirname(src_abs)
                rel = os.path.relpath(src_abs, common_root).replace(os.sep, "/") if use_common else os.path.basename(src_abs)
                staged_pairs = self._stage_file_and_assets(src_abs, rel, base_anchor, tmp_snap)
                for origin_abs, staged_rel in staged_pairs:
                    staged_file = os.path.join(tmp_snap, staged_rel)
                    if os.path.isfile(staged_file):
                        staged_hashes[origin_abs] = sha256_file(staged_file)
                if entry_rel is None and (len(abs_paths) == 1 or src_abs.lower().endswith((".html", ".htm"))):
                    entry_rel = rel
            else:
                if use_common and src_abs != common_root:
                    sub_rel = os.path.relpath(src_abs, common_root).replace(os.sep, "/")
                else:
                    sub_rel = f"src_{idx}_{os.path.basename(src_abs)}"
                sub_dst = os.path.join(tmp_snap, sub_rel) if sub_rel != "." else tmp_snap
                os.makedirs(sub_dst, exist_ok=True)
                sub_entry = self._copy_directory_into(src_abs, sub_dst)
                for full, rel in _walk_source_files(sub_dst):
                    staged_hashes[os.path.join(src_abs, rel)] = sha256_file(full)
                if sub_entry and entry_rel is None:
                    entry_rel = f"{sub_rel}/{sub_entry}" if sub_rel != "." else sub_entry
        return entry_rel, staged_hashes

    @classmethod
    def _is_snapshot_dir_intact(cls, snapshot_dir: str, expected_sha: str, entry_rel: str | None = None) -> bool:
        if not snapshot_dir or not os.path.isdir(snapshot_dir):
            return False
        if entry_rel and not os.path.exists(os.path.join(snapshot_dir, entry_rel)):
            return False
        try:
            actual_sha = compute_tree_manifest(snapshot_dir, include_build_dirs=True, exclude_standard=False)["sha256"]
        except (OSError, FileNotFoundError):
            return False
        return actual_sha == expected_sha

    @classmethod
    def _is_snapshot_intact(cls, lock_meta: dict[str, Any], expected_sha: str) -> bool:
        locked_path = str(lock_meta.get("locked_path") or "").strip()
        entry_path = str(lock_meta.get("entry_path") or "").strip()
        if not locked_path or not os.path.isdir(locked_path):
            return False
        if entry_path and not os.path.exists(entry_path):
            return False
        return cls._is_snapshot_dir_intact(locked_path, expected_sha)

    def _publish_immutable_snapshot(self, tmp_snap: str, digest: str, lock_meta: dict[str, Any]) -> str:
        """Publish a content-addressed snapshot under `source/snapshots/<sha16>`."""
        os.makedirs(self.snapshots_dir, exist_ok=True)
        target_dir = os.path.join(self.snapshots_dir, digest[:16])
        entry_rel = lock_meta.get("entry_rel")

        if os.path.isdir(target_dir) and (not entry_rel or os.path.exists(os.path.join(target_dir, entry_rel))):
            shutil.rmtree(tmp_snap, ignore_errors=True)
        else:
            if os.path.exists(target_dir):
                shutil.rmtree(target_dir, ignore_errors=True)
            os.replace(tmp_snap, target_dir)

        lock_meta["locked_path"] = target_dir
        lock_meta["entry_path"] = os.path.join(target_dir, entry_rel) if entry_rel else target_dir
        save_json(self.manifest_path, lock_meta)
        return target_dir

    def lock(
        self, source_path: str | list[str], kind: str = "prototype", self_reference: bool = False,
        git_commit: str | None = None, force: bool = False, extra_remote_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """Copy and lock one or more source paths into `<session_dir>/source/snapshots/<sha16>` without symlinks."""
        if kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"Unsupported source kind '{kind}'; expected one of {VALID_SOURCE_KINDS}")

        raw_list = [source_path] if isinstance(source_path, str) else source_path
        abs_paths = list(dict.fromkeys(os.path.abspath(p) for p in raw_list if str(p or "").strip()))
        clean_urls = list(
            dict.fromkeys(
                str(u).strip()
                for u in (extra_remote_urls or [])
                if str(u or "").strip().startswith(("http://", "https://"))
            )
        )
        if not abs_paths:
            raise ValueError("lock_source_artifact requires at least one source path.")
        for path in abs_paths:
            if not os.path.exists(path):
                raise FileNotFoundError(f"Source artifact not found: {path}")

        primary_abs = abs_paths[0]
        git_dir = primary_abs if os.path.isdir(primary_abs) else os.path.dirname(primary_abs)
        resolved_commit = git_commit or _git_out(git_dir, ["rev-parse", "HEAD"])
        now = utc_now_iso()
        sel_fp = self.selection_fingerprint(
            kind=kind, self_reference=self_reference, paths=abs_paths, remote_urls=clean_urls
        )

        with locked_file(self.manifest_path):
            existing_lock = load_json(self.manifest_path) if os.path.isfile(self.manifest_path) else None

            if self_reference:
                meta_sr = self._lock_self_reference(
                    abs_paths=abs_paths, primary_abs=primary_abs, git_dir=git_dir, kind=kind,
                    git_commit=git_commit, resolved_commit=resolved_commit,
                    existing_lock=existing_lock, force=force, now=now,
                )
                if meta_sr.get("selection_fingerprint") != sel_fp or meta_sr.get("remote_urls") != clean_urls:
                    meta_sr["selection_fingerprint"] = sel_fp
                    meta_sr["remote_urls"] = clean_urls
                    save_json(self.manifest_path, meta_sr)
                return meta_sr

            os.makedirs(self.lock_dir, exist_ok=True)
            tmp_snap = tempfile.mkdtemp(prefix=".snapshot_stage_", dir=self.lock_dir)
            try:
                entry_rel, staged_hashes = self._stage_paths_into(abs_paths, tmp_snap)
                tree = compute_tree_manifest(tmp_snap, include_build_dirs=True, exclude_standard=False)
                digest = str(tree["sha256"])
                is_identical = self._check_existing_lock(
                    existing_lock, digest, force,
                    "Session already has a locked source artifact with a different SHA-256; pass --force.",
                )
                vcs_repos, vcs_standalone = BaselineStore.collect_source_vcs_snapshot(
                    [*abs_paths, *clean_urls], staged_hashes=staged_hashes
                )
                if (
                    is_identical
                    and existing_lock is not None
                    and self._is_snapshot_intact(existing_lock, digest)
                    and existing_lock.get("entry_rel") == entry_rel
                    and existing_lock.get("paths") == abs_paths
                    and existing_lock.get("kind") == kind
                    and list(existing_lock.get("remote_urls") or []) == clean_urls
                    and existing_lock.get("selection_fingerprint") == sel_fp
                ):
                    shutil.rmtree(tmp_snap, ignore_errors=True)
                    return existing_lock

                lock_meta: dict[str, Any] = {
                    "kind": kind, "self_reference": False, "paths": abs_paths, "remote_urls": clean_urls,
                    "selection_fingerprint": sel_fp, "locked_path": "",
                    "entry_path": "", "entry_rel": entry_rel, "git_commit": resolved_commit,
                    "sha256": digest, "file_count": tree["file_count"], "files": tree["files"],
                    "vcs_repos": vcs_repos, "vcs_standalone_files": vcs_standalone, "locked_at": now,
                }
                self._publish_immutable_snapshot(tmp_snap, digest, lock_meta)
                return lock_meta
            except BaseException:
                if os.path.exists(tmp_snap):
                    shutil.rmtree(tmp_snap, ignore_errors=True)
                raise

    def lock_and_update_brief(
        self, source_path: str | list[str], *, brief_path: str | None = None, kind: str = "prototype",
        self_reference: bool = False, git_commit: str | None = None, force: bool = False,
        extra_remote_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """Lock source artifacts and synchronize `brief.json`."""
        target_brief = os.path.abspath(brief_path or os.path.join(self.session_dir, "brief.json"))
        with locked_files(self.manifest_path, target_brief):
            existing_brief_urls: list[str] = []
            if os.path.isfile(target_brief) and not self_reference:
                try:
                    existing_brief_doc = load_json(target_brief)
                    existing_brief_urls = [
                        str(p) for p in ((existing_brief_doc.get("source") or {}).get("paths") or [])
                        if isinstance(p, str) and p.startswith(("http://", "https://"))
                    ]
                except (OSError, ValueError):
                    existing_brief_urls = []
            merged_urls = list(
                dict.fromkeys([
                    *(str(u).strip() for u in (extra_remote_urls or []) if str(u or "").strip().startswith(("http://", "https://"))),
                    *existing_brief_urls,
                ])
            )
            meta = self.lock(
                source_path, kind=kind, self_reference=self_reference, git_commit=git_commit,
                force=force, extra_remote_urls=merged_urls,
            )
            if os.path.isfile(target_brief):
                brief = load_json(target_brief)
                source_obj = brief.setdefault("source", {})
                prev_sig = SessionBrief._capability_input_signature(brief)
                source_obj.update(
                    {
                        "kind": meta["kind"],
                        "self_reference": bool(self_reference),
                        "locked_path": meta["locked_path"],
                        "entry_path": meta["entry_path"],
                        "sha256": meta["sha256"],
                        "locked_at": meta["locked_at"],
                    }
                )
                if not self_reference:
                    source_obj["paths"] = list(dict.fromkeys([*meta["paths"], *merged_urls]))
                if SessionBrief._capability_input_signature(brief) != prev_sig:
                    brief["capabilities"] = None
                brief["updated_at"] = utc_now_iso()
                save_json(target_brief, brief)
            return meta


class CapabilityChecker:
    """Classifies runtime families and runs fail-closed capture capability probes."""

    @classmethod
    def classify_runtime_family(
        cls, platform: str = "", *, paths: list[str] | None = None, explicit_driver: str | None = None,
    ) -> str:
        """Resolve driver family (`web`, `macos`, `ipados`, `ios`, or `unsupported`) without tech enums."""
        if explicit_driver:
            return _DRIVER_FAMILIES.get(explicit_driver.strip().lower(), "unsupported")

        normalized = (platform or "").strip().lower()
        if any(tok in normalized for tok in UNSUPPORTED_OS_TOKENS):
            return "unsupported"
        if normalized in ("web", "webapp", "web app") or any(tok in normalized for tok in ("web", "html", "playwright", "browser")):
            return "web"

        for family, tokens in (("macos", ("macos", "mac os", "catalyst")), ("ipados", ("ipados", "ipad")), ("ios", ("ios", "iphone"))):
            if any(tok in normalized for tok in tokens):
                return family

        for raw in paths or []:
            lower = str(raw or "").strip().lower()
            if lower.startswith(("http://", "https://")) or lower.endswith(WEB_EXTENSIONS):
                return "web"
            if lower.endswith(".app"):
                return "macos"
            if os.path.isdir(raw) and any(os.path.isfile(os.path.join(raw, name)) for name in (*_ENTRY_HTML_NAMES, "package.json")):
                return "web"
        return "unsupported"

    @classmethod
    def canonical_platform_token(cls, raw_platform: str) -> str:
        """Return canonical platform token for target/guideline matching."""
        family = cls.classify_runtime_family(raw_platform)
        return family if family != "unsupported" else slugify(raw_platform, "")

    @classmethod
    def _cap_result(
        cls, family: str, driver: str | None, recorder: str | None, *, ready: bool, verified: bool = False, **extra: Any,
    ) -> dict[str, Any]:
        return {"ready": ready, "verified": verified, "family": family, "driver": driver, "recorder": recorder, **extra}

    @classmethod
    def _probe_playwright(cls, workspace_dir: str | None = None, skip_live_doctor: bool = False) -> dict[str, Any]:
        """Check browser readiness. The capture skill selects the recorder for each run."""
        node_bin = shutil.which("node")
        if not node_bin:
            return cls._cap_result("web", "playwright", None, ready=False, reason="Node.js ('node') is not installed on PATH.")

        cwd = nearest_existing_dir(workspace_dir)
        if skip_live_doctor:
            launch_snippet = "console.log('OK'); process.exit(0);"
        else:
            launch_snippet = (
                "const sys=['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',"
                "'/Applications/Chromium.app/Contents/MacOS/Chromium','/usr/bin/google-chrome','/usr/bin/chromium'];"
                "const launch=async(pw)=>{try{const b=await pw.chromium.launch({headless:true});await b.close();return true;}"
                "catch(e){for(const x of sys){if(fs.existsSync(x)){const b=await pw.chromium.launch({headless:true,executablePath:x});await b.close();return true;}}throw e;}};"
                "launch(pwMod).then(()=>{console.log('OK');process.exit(0);}).catch((e)=>{console.error(String(e));process.exit(3);});"
            )

        check_js = (
            "Promise.all([import('node:module'),import('node:fs'),import('node:path')]).then(async([mod,fs,path])=>{"
            "let pwMod=null;const dirs=[process.cwd(),...(process.env.NODE_PATH?process.env.NODE_PATH.split(path.delimiter):[])];"
            "for(const d of dirs){for(const c of[path.join(d,'playwright','package.json'),"
            "path.join(d,'node_modules','playwright','package.json'),path.join(d,'package.json')]){"
            "if(fs.existsSync(c)){try{pwMod=mod.createRequire(c)('playwright');break;}catch{}}}if(pwMod)break;}"
            "if(!pwMod){try{pwMod=await import('playwright');}catch{process.exit(2);}}" + launch_snippet + "});"
        )
        proc = subprocess.run([node_bin, "--input-type=module", "-e", check_js], cwd=cwd, capture_output=True, text=True, check=False)
        if proc.returncode == 0 and "OK" in (proc.stdout or ""):
            return cls._cap_result("web", "playwright", None, ready=True, verified=not skip_live_doctor, node=node_bin)

        if proc.returncode == 3:
            reason = f"Playwright browser launch check failed: {(proc.stderr or '').strip()}"
        else:
            reason = (
                f"Playwright is not installed or resolvable from '{cwd}'. "
                "Install Playwright (e.g. 'npm install -D playwright') or set NODE_PATH before starting."
            )
        return cls._cap_result("web", "playwright", None, ready=False, reason=reason)

    @classmethod
    def _probe_platform(
        cls, family: str, platform_label: str, workspace_dir: str | None = None, skip_live_doctor: bool = False,
    ) -> dict[str, Any]:
        if family == "web":
            return cls._probe_playwright(workspace_dir, skip_live_doctor=skip_live_doctor)

        has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        has_cua = bool(shutil.which("cua-driver")) or any(os.path.isdir(os.path.expanduser(p)) for p in _CUA_PLUGIN_DIRS)

        if family in ("ios", "ipados"):
            driver, recorder = "ios-simulator", "autorefine.py"
            checks = (("xcrun", bool(shutil.which("xcrun"))), ("ffmpeg/ffprobe", has_ffmpeg))
            missing_label, doctor_args = "iOS/iPadOS capture tools", ["capture", "ios", "doctor", "--platform", family]
            doctor_fail = "iOS/iPadOS capture preflight exited {code}."
        elif family == "macos":
            driver, recorder = "cua-driver", "autorefine.py"
            checks = (("ffmpeg/ffprobe", has_ffmpeg), ("cua-driver", has_cua or skip_live_doctor))
            missing_label, doctor_args = "macOS capture/input tools", ["capture", "macos", "doctor"]
            doctor_fail = "macOS capture doctor exited {code}; complete preflight setup before running."
        else:
            return cls._cap_result(
                "unsupported", None, None, ready=False,
                reason=(
                    f"No hardware-input driver and synchronized screen recorder are available for '{platform_label}'. "
                    "Supported drivers are Web (Playwright), macOS (cua-driver), and iOS/iPadOS (iOS Simulator)."
                ),
            )

        missing = [name for name, ok in checks if not ok]
        if missing:
            return cls._cap_result(family, driver, recorder, ready=False, reason=f"Missing required {missing_label}: {', '.join(missing)}.")

        if not skip_live_doctor:
            proc = subprocess.run([sys.executable, os.path.join(SCRIPTS_ROOT, recorder), *doctor_args], capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                return cls._cap_result(
                    family, driver, recorder, ready=False, doctor_exit_code=proc.returncode,
                    reason=doctor_fail.format(code=proc.returncode),
                )
        return cls._cap_result(family, driver, recorder, ready=True, verified=not skip_live_doctor)

    @classmethod
    def check(
        cls, brief: dict[str, Any], workspace_dir: str | None = None, skip_live_doctor: bool = False,
        *, source_driver: str | None = None, destination_driver: str | None = None,
    ) -> dict[str, Any]:
        """Fail-closed capability check for both source and destination using NLU-selected or inferred drivers."""
        source = brief.get("source") or {}
        destination = brief.get("destination") or {}
        dest_platform = str(destination.get("platform") or "").strip()

        dest_family = cls.classify_runtime_family(dest_platform, explicit_driver=destination_driver)
        dest_res = cls._probe_platform(dest_family, dest_platform or "unspecified", workspace_dir=workspace_dir, skip_live_doctor=skip_live_doctor)

        if bool(source.get("self_reference", False)):
            src_res = dict(dest_res)
        else:
            src_paths = [str(p) for p in (source.get("paths") or []) if str(p).strip()]
            src_plat = str(source.get("platform") or "").strip()
            src_family = cls.classify_runtime_family(src_plat, paths=src_paths, explicit_driver=source_driver)
            if source_driver:
                src_label = source_driver
            elif src_plat:
                src_label = src_plat
            elif src_paths:
                src_label = src_paths[0]
            else:
                src_label = str(source.get("kind") or "prototype")
            src_res = cls._probe_platform(src_family, src_label, workspace_dir=workspace_dir, skip_live_doctor=skip_live_doctor)

        ready = bool(src_res.get("ready") and dest_res.get("ready"))
        verified = bool(ready and src_res.get("verified") and dest_res.get("verified") and not skip_live_doctor)
        reasons = [
            f"{label} capture unavailable: {res['reason']}"
            for label, res in (("Source", src_res), ("Destination", dest_res)) if not res.get("ready") and res.get("reason")
        ]
        return {
            "ready": ready, "verified": verified, "preliminary": bool(skip_live_doctor),
            "authoritative": not bool(skip_live_doctor),
            "source": src_res, "destination": dest_res, "checked_at": utc_now_iso(), "reasons": reasons,
        }


class GuidelineStore:
    """Stores and matches cached official design guideline pages under `.auto-refine/guidelines/`."""

    def __init__(self, root: str) -> None:
        self.root = os.path.abspath(root)

    @classmethod
    def matches_target(cls, guideline: dict[str, Any], target: dict[str, Any]) -> bool:
        """Return True when guideline metadata matches the active `(platform, version)` tuple."""
        target_platform = CapabilityChecker.canonical_platform_token(str(target.get("platform") or ""))
        guide_platform = CapabilityChecker.canonical_platform_token(str(guideline.get("platform") or ""))
        if target_platform and guide_platform and target_platform != guide_platform:
            return False

        target_version = slugify(str(target.get("version") or ""), "")
        guide_version = slugify(str(guideline.get("version") or ""), "")
        if target_version and guide_version and target_version != guide_version:
            return False
        return True

    def save_page(
        self, platform: str, version: str, title: str, url: str, content: str, slug: str = "",
    ) -> dict[str, Any]:
        """Save an official design guideline page as `<slug>-<sha12>.md` with exact persisted-byte SHA-256."""
        clean_url = (url or "").strip()
        parsed = urlparse(clean_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Invalid guideline URL '{url}': expected an http:// or https:// URL.")
        if not (title or "").strip():
            raise ValueError("Guideline --title must be non-empty.")

        folder_name = f"{slugify(platform, 'platform')}-{slugify(version, 'current')}"
        target_dir = os.path.abspath(os.path.join(self.root, folder_name))
        os.makedirs(target_dir, exist_ok=True)

        persisted_bytes = (content if content.endswith("\n") else content + "\n").encode("utf-8")
        digest = sha256_bytes(persisted_bytes)
        doc_slug = slugify(slug or title, "guideline")
        md_path = os.path.join(target_dir, f"{doc_slug}-{digest[:12]}.md")
        if not os.path.isfile(md_path):
            tmp_md = f"{md_path}.{os.getpid()}.tmp"
            with open(tmp_md, "wb") as fh:
                fh.write(persisted_bytes)
            os.replace(tmp_md, md_path)

        index_path = os.path.join(target_dir, "index.json")
        entry = {
            "slug": doc_slug, "title": title.strip(), "url": clean_url, "platform": platform.strip(),
            "version": version.strip(), "retrieved_at": utc_now_iso(), "saved_path": md_path, "sha256": digest,
        }
        with locked_file(index_path):
            index_data = _load_optional_json(index_path, ignore_errors=True)
            if not index_data:
                index_data = {"platform": platform.strip(), "version": version.strip(), "pages": []}
            pages = [p for p in (index_data.get("pages") or []) if isinstance(p, dict) and p.get("saved_path") != md_path]
            pages.append(entry)
            index_data["pages"] = pages
            save_json(index_path, index_data)
        return entry


class BaselineStore:
    """Manages committed per-target baselines, incremental scope diffs, and destination changes."""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)

    @classmethod
    def resolve_path(cls, project_path: str, target: str, platform: str) -> str:
        """Return `<project_path>/.auto-refine/baselines/<slug(target)>-<slug(platform)>.json`."""
        filename = f"{slugify(target or 'app', 'app')}-{slugify(platform or 'default', 'default')}.json"
        return os.path.abspath(os.path.join(project_path, ".auto-refine", "baselines", filename))

    @classmethod
    def collect_source_vcs_snapshot(
        cls, source_paths: list[str], *, staged_hashes: dict[str, str] | None = None
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """Cluster source paths by Git repository root, returning `(repos, standalone_files)`."""
        by_repo: dict[str, dict[str, Any]] = {}
        standalone: list[dict[str, str]] = []
        seen_standalone: set[str] = set()

        def _add_standalone(path_str: str, digest_str: str) -> None:
            if path_str in seen_standalone:
                return
            seen_standalone.add(path_str)
            standalone.append({"path": path_str, "sha256": digest_str})

        dir_repo_cache: dict[str, tuple[str, str] | None] = {}
        repo_commit_cache: dict[str, str | None] = {}

        def _resolve_repo_for_dir(probe_dir: str | None) -> tuple[str, str] | None:
            if not probe_dir:
                return None
            key = os.path.realpath(probe_dir) if os.path.exists(probe_dir) else os.path.abspath(probe_dir)
            if key in dir_repo_cache:
                return dir_repo_cache[key]
            repo_root = _git_out(probe_dir, ["rev-parse", "--show-toplevel"])
            if not repo_root:
                dir_repo_cache[key] = None
                return None
            repo_real = os.path.realpath(repo_root)
            if repo_real not in repo_commit_cache:
                repo_commit_cache[repo_real] = _git_out(repo_real, ["rev-parse", "HEAD"])
            commit = repo_commit_cache[repo_real]
            res = (repo_real, commit) if commit else None
            dir_repo_cache[key] = res
            return res

        def _get_or_init_repo_entry(repo_real: str, commit: str) -> dict[str, Any]:
            entry = by_repo.get(repo_real)
            if entry is None:
                entry = {
                    "root": repo_real,
                    "remote": _git_out(repo_real, ["remote", "get-url", "origin"]) or "",
                    "commit": commit,
                    "dirty": False,
                    "paths": [],
                    "files": {},
                }
                by_repo[repo_real] = entry
            return entry

        def _finalize_repos() -> list[dict[str, Any]]:
            repos = [by_repo[key] for key in sorted(by_repo)]
            for repo in repos:
                repo["paths"].sort()
                repo_paths = repo["paths"]
                # Batch path-scoped git status checks per repository instead of spawning git per file.
                for idx in range(0, len(repo_paths), 200):
                    chunk = repo_paths[idx:idx + 200]
                    if chunk and (_git_out(repo["root"], ["status", "--porcelain", "--", *chunk]) or "").strip():
                        repo["dirty"] = True
                        break
            return repos

        if staged_hashes is not None:
            for raw in source_paths:
                if str(raw).startswith(("http://", "https://")):
                    _add_standalone(str(raw), "")
            for raw_staged, sdigest in sorted(staged_hashes.items()):
                spath = os.path.abspath(str(raw_staged))
                probe_dir = spath if os.path.isdir(spath) else nearest_existing_dir(os.path.dirname(spath))
                resolved = _resolve_repo_for_dir(probe_dir)
                if resolved is not None:
                    repo_real, commit = resolved
                    real_file = os.path.realpath(spath) if os.path.exists(spath) else os.path.join(
                        os.path.realpath(os.path.dirname(spath)) if os.path.exists(os.path.dirname(spath)) else os.path.dirname(spath),
                        os.path.basename(spath),
                    )
                    try:
                        in_repo = os.path.commonpath([repo_real, real_file]) == repo_real
                    except ValueError:
                        in_repo = False
                    if in_repo:
                        rel_file = os.path.relpath(real_file, repo_real).replace(os.sep, "/")
                        entry = _get_or_init_repo_entry(repo_real, commit)
                        if rel_file not in entry["files"]:
                            entry["paths"].append(rel_file)
                        entry["files"][rel_file] = sdigest
                        continue
                _add_standalone(spath, sdigest)
            return _finalize_repos(), standalone

        for raw in source_paths:
            if str(raw).startswith(("http://", "https://")):
                _add_standalone(str(raw), "")
                continue
            abs_path = os.path.abspath(raw)
            if not os.path.exists(abs_path):
                continue

            probe_dir = abs_path if os.path.isdir(abs_path) else os.path.dirname(abs_path)
            resolved = _resolve_repo_for_dir(probe_dir)

            if resolved is not None:
                repo_real, commit = resolved
                real_src = os.path.realpath(abs_path)
                rel_path = os.path.relpath(real_src, repo_real).replace(os.sep, "/")
                entry = _get_or_init_repo_entry(repo_real, commit)
                if rel_path not in entry["paths"]:
                    entry["paths"].append(rel_path)
                entry["files"].update(_hash_files_under(real_src, repo_real))
            elif os.path.isfile(abs_path):
                _add_standalone(abs_path, sha256_file(abs_path))
            else:
                for rel, digest in sorted(_hash_files_under(abs_path, abs_path).items()):
                    _add_standalone(os.path.join(abs_path, rel), digest)

        return _finalize_repos(), standalone

    @staticmethod
    def can_reuse_behavior_review(scope: dict[str, Any]) -> bool:
        """A completed baseline can cover an unchanged source with no pending behaviors."""
        return bool(
            scope["has_baseline"]
            and scope.get("baseline_completed")
            and not scope["source_changed"]
            and not any(item.get("kind") in ("behavior", "quality") for item in scope["pending_items"])
        )

    def compute_incremental_scope(self, brief: dict[str, Any]) -> dict[str, Any]:
        """Compare current source and destination state against committed baseline via path-scoped `git diff`."""
        if not os.path.isfile(self.path):
            return {
                "has_baseline": False, "baseline_completed": False, "baseline_updated_at": None,
                "baseline_path": self.path, "full_build_required": True,
                "source_changed": True, "destination_changed": False, "os_version_changed": False,
                "changed_source_files": [], "changed_destination_files": [], "pending_items": [], "divergences": [],
            }

        baseline = load_json(self.path)
        src_base = baseline.get("source") or {}
        dest_base = baseline.get("destination") or {}
        curr_src = brief.get("source") or {}
        curr_dest = brief.get("destination") or {}

        changed_source: list[str] = []
        selection_changed = False

        prev_kind = str(src_base.get("kind") or "").strip()
        curr_kind = str(curr_src.get("kind") or "").strip()
        if prev_kind and curr_kind and prev_kind != curr_kind:
            selection_changed = True
        if bool(src_base.get("self_reference")) != bool(curr_src.get("self_reference")):
            selection_changed = True

        prev_paths = [
            os.path.realpath(p) if not str(p).startswith(("http://", "https://")) and os.path.exists(str(p)) else str(p)
            for p in (src_base.get("paths") or []) if str(p).strip()
        ]
        curr_paths = [
            os.path.realpath(p) if not str(p).startswith(("http://", "https://")) and os.path.exists(str(p)) else str(p)
            for p in (curr_src.get("paths") or []) if str(p).strip()
        ]
        if curr_paths != prev_paths:
            selection_changed = True

        prev_entry_rel = str(src_base.get("entry_rel") or "").strip()
        curr_entry_path = str(curr_src.get("entry_path") or "").strip()
        curr_locked_path = str(curr_src.get("locked_path") or "").strip()
        curr_entry_rel = (
            os.path.relpath(curr_entry_path, curr_locked_path).replace(os.sep, "/")
            if (curr_entry_path and curr_locked_path)
            else ""
        )
        if prev_entry_rel != curr_entry_rel:
            selection_changed = True

        prev_locked_sha = str(src_base.get("sha256") or "").strip()
        curr_locked_sha = str(curr_src.get("sha256") or "").strip()
        if prev_locked_sha != curr_locked_sha:
            selection_changed = True

        for repo in src_base.get("repos") or []:
            if not isinstance(repo, dict):
                continue
            root = str(repo.get("root") or "")
            commit = str(repo.get("commit") or "")
            paths = [str(p) for p in (repo.get("paths") or []) if str(p).strip()]
            if root and os.path.isdir(root) and commit and paths:
                diff_out = _git_out(root, ["diff", "--name-only", commit, "--", *paths])
                if diff_out:
                    changed_source.extend(ln.strip() for ln in diff_out.splitlines() if ln.strip())
                stored_files = repo.get("files")
                if repo.get("dirty") and isinstance(stored_files, dict):
                    for rel, prev_sha in stored_files.items():
                        full_path = os.path.join(root, rel)
                        if (not os.path.isfile(full_path) or sha256_file(full_path) != prev_sha) and rel not in changed_source:
                            changed_source.append(rel)

        for sf in src_base.get("standalone_files") or []:
            if not isinstance(sf, dict):
                continue
            file_path = str(sf.get("path") or "")
            prev_sha = str(sf.get("sha256") or "")
            if file_path and prev_sha and (not os.path.isfile(file_path) or sha256_file(file_path) != prev_sha):
                changed_source.append(file_path)

        changed_dest: list[str] = []
        proj_path = str(curr_dest.get("project_path") or "")
        dest_commit = str(dest_base.get("commit") or "")
        watch_paths = [str(p) for p in (dest_base.get("watch_paths") or []) if str(p).strip()]
        if proj_path and os.path.isdir(proj_path) and dest_commit:
            repo_root = _git_out(proj_path, ["rev-parse", "--show-toplevel"])
            if repo_root:
                diff_args = ["diff", "--name-only", dest_commit]
                if watch_paths:
                    diff_args.extend(["--", *watch_paths])
                diff_out = _git_out(repo_root, diff_args)
                if diff_out:
                    changed_dest = [ln.strip() for ln in diff_out.splitlines() if ln.strip()]

        prev_ver = str(dest_base.get("version") or "").strip()
        curr_ver = str(curr_dest.get("version") or "").strip()
        return {
            "has_baseline": True, "baseline_completed": bool(baseline.get("completed", False)),
            "baseline_updated_at": baseline.get("updated_at"),
            "baseline_path": self.path, "full_build_required": False,
            "source_changed": bool(changed_source or selection_changed),
            "destination_changed": bool(changed_dest),
            "os_version_changed": bool(prev_ver and curr_ver and prev_ver != curr_ver),
            "changed_source_files": sorted(set(changed_source)), "changed_destination_files": sorted(set(changed_dest)),
            "pending_items": [p for p in (baseline.get("pending_items") or []) if isinstance(p, dict)],
            "divergences": [d for d in (baseline.get("divergences") or []) if isinstance(d, dict)],
        }

    def prepare_bank(
        self, session_dir: str, brief: dict[str, Any], *, completed: bool,
        watch_paths: list[str] | None = None, updated_at: str | None = None,
    ) -> dict[str, Any]:
        """Validate source provenance and build the baseline payload in memory without mutating disk."""
        session_abs = os.path.abspath(session_dir)
        dest = brief.get("destination") or {}
        source = brief.get("source") or {}
        project_path = str(dest.get("project_path") or os.getcwd())
        target = str(dest.get("target") or dest.get("name") or "app")
        platform = str(dest.get("platform") or "default")

        prev = _load_optional_json(self.path)

        src_paths = [str(p) for p in (source.get("paths") or []) if str(p).strip()]
        lock_manifest_path = os.path.join(session_abs, "source", "lock_manifest.json")
        lock_manifest: dict[str, Any] = {}
        if os.path.isfile(lock_manifest_path):
            try:
                lock_manifest = load_json(lock_manifest_path)
            except (OSError, ValueError) as exc:
                raise ValueError(f"Cannot bank baseline: corrupted lock_manifest.json at {lock_manifest_path}: {exc}") from exc
        locked_sha = str(lock_manifest.get("sha256") or source.get("sha256") or "").strip() or None
        entry_rel: str | None = None

        if source.get("self_reference"):
            repos, standalone = [], []
        elif os.path.isfile(lock_manifest_path):
            if lock_manifest.get("invalidated") or not lock_manifest.get("sha256"):
                raise ValueError(f"Cannot bank baseline: lock_manifest.json at {lock_manifest_path} is invalidated or missing sha256.")
            brief_local = list(dict.fromkeys(
                os.path.realpath(p) if os.path.exists(p) else os.path.abspath(p)
                for p in src_paths if not p.startswith(("http://", "https://"))
            ))
            lock_local = list(dict.fromkeys(
                os.path.realpath(str(p)) if os.path.exists(str(p)) else os.path.abspath(str(p))
                for p in (lock_manifest.get("paths") or [])
                if str(p).strip() and not str(p).startswith(("http://", "https://"))
            ))
            brief_sha = str(source.get("sha256") or "").strip()
            lock_sha = str(lock_manifest.get("sha256") or "").strip()
            brief_kind = str(source.get("kind") or "").strip()
            lock_kind = str(lock_manifest.get("kind") or "").strip()
            brief_entry_path = str(source.get("entry_path") or "").strip()
            brief_locked_path = str(source.get("locked_path") or "").strip()
            lock_locked_path = str(lock_manifest.get("locked_path") or "").strip()
            lock_entry_path = str(lock_manifest.get("entry_path") or "").strip()
            brief_entry_rel = (
                os.path.relpath(brief_entry_path, brief_locked_path).replace(os.sep, "/")
                if (brief_entry_path and brief_locked_path)
                else None
            )
            lock_entry_rel = str(lock_manifest.get("entry_rel") or "").strip() or None
            if (
                brief_local != lock_local
                or brief_sha != lock_sha
                or (brief_kind and lock_kind and brief_kind != lock_kind)
                or (brief_entry_rel and lock_entry_rel and brief_entry_rel != lock_entry_rel)
            ):
                raise ValueError(
                    "Cannot bank baseline: brief.json source selection does not match source/lock_manifest.json. "
                    "Re-lock source before banking baseline."
                )
            # Validate canonical entry_path and snapshot integrity so contradictory entry_path cannot be certified.
            if not lock_locked_path or not os.path.isdir(lock_locked_path):
                raise ValueError(
                    f"Cannot bank baseline: locked snapshot directory does not exist at '{lock_locked_path}'."
                )
            expected_entry_abs = os.path.realpath(
                os.path.join(lock_locked_path, lock_entry_rel) if lock_entry_rel else lock_locked_path
            )
            if not lock_entry_path or os.path.realpath(lock_entry_path) != expected_entry_abs:
                raise ValueError(
                    f"Cannot bank baseline: lock_manifest.json entry_path '{lock_entry_path}' contradicts "
                    f"locked snapshot entry '{expected_entry_abs}'."
                )
            if brief_entry_path and os.path.realpath(brief_entry_path) != expected_entry_abs:
                raise ValueError(
                    f"Cannot bank baseline: brief.json entry_path '{brief_entry_path}' contradicts "
                    f"locked snapshot entry '{expected_entry_abs}'."
                )
            if not SourceLocker._is_snapshot_dir_intact(lock_locked_path, lock_sha, entry_rel=lock_entry_rel):
                raise ValueError(
                    f"Cannot bank baseline: locked snapshot at '{lock_locked_path}' failed SHA-256 integrity check."
                )
            if isinstance(lock_manifest.get("vcs_repos"), list) and isinstance(lock_manifest.get("vcs_standalone_files"), list):
                repos = list(lock_manifest["vcs_repos"])
                standalone = list(lock_manifest["vcs_standalone_files"])
            else:
                repos, standalone = self.collect_source_vcs_snapshot(src_paths)
            if lock_entry_rel:
                entry_rel = lock_entry_rel
        else:
            repos, standalone = self.collect_source_vcs_snapshot(src_paths)
        dest_repo_root = _git_out(project_path, ["rev-parse", "--show-toplevel"]) if os.path.isdir(project_path) else None
        dest_commit = _git_out(dest_repo_root, ["rev-parse", "HEAD"]) if dest_repo_root else None

        prev_watch = (prev.get("destination") or {}).get("watch_paths")
        if watch_paths is not None:
            resolved_watch = [str(w).strip() for w in watch_paths if str(w).strip()]
        elif prev_watch:
            resolved_watch = list(prev_watch)
        elif dest_repo_root:
            rel_proj = os.path.relpath(os.path.realpath(project_path), os.path.realpath(dest_repo_root)).replace(os.sep, "/")
            resolved_watch = [rel_proj] if rel_proj != "." else ["."]
        else:
            resolved_watch = []

        pending_items: list[dict[str, Any]] = []
        if not completed:
            map_path = os.path.join(session_abs, "exploration_map.json")
            if os.path.isfile(map_path):
                data = load_map(map_path)
                progress = _load_optional_json(os.path.join(session_abs, "state.json")).get("journey_progress")
                if progress and not progress["current_coverage"]:
                    pending_items.extend({"kind": "journey", "journey_id": j["id"], "status": "pending"}
                                         for j in data.get("journeys", []))
                summary = summarize_behaviors_data(data) or {}
                for edge_id in summary.get("unrecorded_source_edges", []):
                    pending_items.append({"kind": "behavior", "edge_id": edge_id, "status": "unrecorded"})
                missing = summary.get("missing_behaviors") or []
                pending_items.extend({"kind": "behavior", **item} for item in missing)
                quality = ExplorationMap.summarize_quality(data)
                pending_items.extend({"kind": "quality", **item} for item in quality["pending"])
            def_path = os.path.join(session_abs, "defects.json")
            if os.path.isfile(def_path):
                open_defects = summarize_defects(def_path).get("open_defects") or []
                pending_items.extend({"kind": "defect", **item} for item in open_defects)

        if source.get("self_reference"):
            source_payload: dict[str, Any] = {"kind": "product", "self_reference": True}
        else:
            source_payload = {
                "kind": str(source.get("kind") or "prototype"),
                "paths": src_paths,
                "repos": repos,
                "standalone_files": standalone,
            }
            if locked_sha:
                source_payload["sha256"] = locked_sha
            if entry_rel:
                source_payload["entry_rel"] = entry_rel

        dest_payload: dict[str, Any] = {
            "kind": "product", "name": str(dest.get("name") or target), "target": target,
            "platform": platform, "commit": dest_commit, "watch_paths": resolved_watch,
        }
        if dest.get("version"):
            dest_payload["version"] = str(dest["version"])

        payload: dict[str, Any] = {
            "schema_version": BASELINE_SCHEMA_VERSION, "updated_at": updated_at or utc_now_iso(),
            "source": source_payload, "destination": dest_payload,
            "completed": bool(completed), "pending_items": pending_items,
            "divergences": list(prev.get("divergences") or []),
        }
        return payload

    def commit_prepared_bank(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Atomically persist a pre-validated baseline payload."""
        with locked_file(self.path):
            _save_baseline_json(self.path, payload)
            return {"baseline_path": self.path, **payload}

    def bank(
        self, session_dir: str, brief: dict[str, Any], *, completed: bool,
        watch_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Write or update this baseline file (`self.path`) from the session's locked source provenance."""
        with locked_file(self.path):
            payload = self.prepare_bank(session_dir, brief, completed=completed, watch_paths=watch_paths)
            _save_baseline_json(self.path, payload)
            return {"baseline_path": self.path, **payload}

    def record_divergence(
        self, *, divergence_id: str, summary: str, rationale: str = "", backport_suggestion: str = "",
        edge_id: str = "", defect_id: str = "", changed_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """Save an intentional difference between the source and destination in the target baseline."""
        if not summary.strip():
            raise ValueError("Divergence --summary must be non-empty.")

        with locked_file(self.path):
            now = utc_now_iso()
            data = _load_optional_json(self.path)
            if not data:
                data = {
                    "schema_version": BASELINE_SCHEMA_VERSION, "updated_at": now,
                    "source": {}, "destination": {}, "completed": False, "pending_items": [], "divergences": [],
                }

            divergences: list[dict[str, Any]] = data.setdefault("divergences", [])
            entry: dict[str, Any] = {
                "divergence_id": divergence_id.strip(), "summary": summary.strip(), "rationale": rationale.strip(),
                "backport_suggestion": backport_suggestion.strip(), "edge_id": edge_id.strip(), "defect_id": defect_id.strip(),
                "changed_files": [f.strip() for f in (changed_files or []) if f.strip()], "updated_at": now,
            }
            for idx, existing in enumerate(divergences):
                if isinstance(existing, dict) and existing.get("divergence_id") == entry["divergence_id"]:
                    entry["created_at"] = existing.get("created_at") or now
                    divergences[idx] = entry
                    break
            else:
                entry["created_at"] = now
                divergences.append(entry)

            data["updated_at"] = now
            _save_baseline_json(self.path, data)
            return entry


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

write_session_manifest = SessionBrief.write_manifest
discover_local_html_assets = SourceLocker.discover_local_html_assets
classify_runtime_family = CapabilityChecker.classify_runtime_family
canonical_platform_token = CapabilityChecker.canonical_platform_token
check_session_capabilities = CapabilityChecker.check
resolve_baseline_path = BaselineStore.resolve_path
collect_source_vcs_snapshot = BaselineStore.collect_source_vcs_snapshot


def bank_baseline(
    session_dir: str, brief: dict[str, Any], *, completed: bool,
    watch_paths: list[str] | None = None, baseline_path: str | None = None,
) -> dict[str, Any]:
    dest = brief.get("destination") or {}
    project_path = str(dest.get("project_path") or os.getcwd())
    target = str(dest.get("target") or dest.get("name") or "app")
    platform = str(dest.get("platform") or "default")
    resolved_path = os.path.abspath(baseline_path) if baseline_path else BaselineStore.resolve_path(project_path, target, platform)
    return BaselineStore(resolved_path).bank(session_dir, brief, completed=completed, watch_paths=watch_paths)


def guideline_matches_target(g: dict[str, Any], target: dict[str, Any]) -> bool:
    return GuidelineStore.matches_target(g, target)


def init_or_update_brief(
    brief_path: str, *, source_kind: str | None = None, source_paths: list[str] | None = None,
    self_reference: bool | None = None, instructions: list[str] | None = None,
    destination_name: str | None = None, project_path: str | None = None,
    destination_target: str | None = None, destination_platform: str | None = None,
    destination_version: str | None = None, named_references: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return SessionBrief(brief_path).init_or_update(
        source_kind=source_kind, source_paths=source_paths, self_reference=self_reference,
        instructions=instructions, destination_name=destination_name, project_path=project_path,
        destination_target=destination_target, destination_platform=destination_platform,
        destination_version=destination_version, named_references=named_references,
    )


def save_guideline_page(
    guidelines_root: str, platform: str, version: str, title: str, url: str, content: str, slug: str = "",
) -> dict[str, Any]:
    return GuidelineStore(guidelines_root).save_page(platform, version, title, url, content, slug=slug)


def lock_source_artifact(
    session_dir: str, source_path: str | list[str], kind: str = "prototype",
    self_reference: bool = False, git_commit: str | None = None, force: bool = False,
) -> dict[str, Any]:
    return SourceLocker(session_dir).lock(
        source_path, kind=kind, self_reference=self_reference, git_commit=git_commit, force=force,
    )


def compute_incremental_scope(baseline_path: str, brief: dict[str, Any]) -> dict[str, Any]:
    return BaselineStore(baseline_path).compute_incremental_scope(brief)


def record_baseline_divergence(
    baseline_path: str, *, divergence_id: str, summary: str, rationale: str = "",
    backport_suggestion: str = "", edge_id: str = "", defect_id: str = "",
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    return BaselineStore(baseline_path).record_divergence(
        divergence_id=divergence_id, summary=summary, rationale=rationale,
        backport_suggestion=backport_suggestion, edge_id=edge_id, defect_id=defect_id,
        changed_files=changed_files,
    )

# ---------------------------------------------------------------------------
# Config, pacing, active session pointer, and session controller
# ---------------------------------------------------------------------------

WRAP_UP_EXIT_CODE = 10
REQUIRED_CONFIG_KEYS = ("app_name", "platform", "design_principles", "ui_test_command", "full_test_command")
OPTIONAL_STRING_KEYS = (
    "record_command", "hig_standard", "auditor_model", "auditor_reasoning_effort",
    "static_check_command", "deploy_command", "ledger_path",
)
_NON_EMPTY_OPTIONAL_KEYS = frozenset({"record_command", "auditor_model", "auditor_reasoning_effort"})


class SessionIntegrityError(RuntimeError):
    """Raised when session ledgers, pointers, or capability gates fail closed."""


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _split_csv(raw: Any) -> list[str]:
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def _clean_optional_id(raw: Any) -> str:
    """Normalize an optional string identifier, treating falsy non-strings (e.g., 0, False) as omitted."""
    if not raw or isinstance(raw, bool):
        return ""
    return str(raw).strip()


def _parse_iso_utc(raw: str, tz: ZoneInfo) -> dt.datetime:
    """Parse an ISO-8601 timestamp (including trailing 'Z' or naive strings) into UTC."""
    parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    localized = parsed.replace(tzinfo=tz) if parsed.tzinfo is None else parsed
    return localized.astimezone(dt.timezone.utc)


def _state_tz_now(state: dict[str, Any], now_override: str | None) -> tuple[ZoneInfo, dt.datetime]:
    tz = ZoneInfo(state.get("timezone") or "UTC")
    return tz, resolve_now(now_override, tz)


def _find_auto_refine_root(path: str) -> str | None:
    cur = os.path.abspath(path)
    while os.path.basename(cur) != ".auto-refine":
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    return cur


def _load_checked_json(path: str, label: str, loader: Any = load_json) -> dict[str, Any]:
    try:
        return loader(path)
    except (OSError, ValueError) as exc:
        raise SessionIntegrityError(f"Corrupted {label} at {path}: {exc}") from exc


def _upsert_by_key(items: list[dict[str, Any]], key: str, value: Any, entry: dict[str, Any]) -> None:
    for idx, existing in enumerate(items):
        if existing.get(key) == value:
            items[idx] = entry
            return
    items.append(entry)


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class ActiveSessionPointer:
    """Reads, writes, and resolves the `<auto_refine_root>/active_session.json` pointer."""

    @classmethod
    def iter_run_state_paths(cls, auto_refine_root: str) -> list[str]:
        runs_dir = os.path.join(auto_refine_root, "runs")
        if not os.path.isdir(runs_dir):
            return []
        paths: list[str] = []
        for entry in sorted(os.listdir(runs_dir)):
            if entry.startswith("."):
                continue
            state_path = os.path.join(runs_dir, entry, "state.json")
            if os.path.isfile(state_path):
                paths.append(os.path.abspath(state_path))
        return paths

    @classmethod
    def read(
        cls, auto_refine_root: str, ptr_path: str, *, strict: bool = False
    ) -> tuple[str | None, dict[str, Any] | None]:
        try:
            data = load_json(ptr_path)
        except (OSError, ValueError) as exc:
            if strict:
                raise SessionIntegrityError(f"Corrupted active_session.json at {ptr_path}: {exc}") from exc
            return (None, None)

        raw_path = data.get("state_path") if isinstance(data, dict) else None
        if not isinstance(raw_path, str) or not raw_path.strip():
            if strict:
                raise SessionIntegrityError(f"Invalid active_session.json at {ptr_path}: missing 'state_path'.")
            return (None, data)

        resolved = raw_path if os.path.isabs(raw_path) else os.path.join(auto_refine_root, raw_path)
        return (os.path.abspath(resolved), data)

    @classmethod
    def write(cls, state_path: str, now_iso: str, *, finalized: bool = False) -> str | None:
        auto_refine_root = _find_auto_refine_root(state_path)
        if auto_refine_root is None:
            return None
        ptr_path = os.path.join(auto_refine_root, "active_session.json")
        save_json(ptr_path, {"state_path": os.path.abspath(state_path), "updated_at": now_iso, "finalized": bool(finalized)})
        return ptr_path

    @classmethod
    def list_unfinalized_runs(cls, auto_refine_root: str) -> list[str]:
        active: list[str] = []
        for state_path in cls.iter_run_state_paths(auto_refine_root):
            try:
                state_data = load_json(state_path)
                if isinstance(state_data, dict) and not state_data.get("finalized_at"):
                    active.append(state_path)
            except (OSError, ValueError):
                active.append(state_path)
        return active

    @classmethod
    def resolve_state_path(cls, start_dir: str | None = None) -> str | None:
        """Walk upward from `start_dir` to locate a single unfinalized `.auto-refine` session `state.json`."""
        cur = os.path.abspath(start_dir or os.getcwd())
        while True:
            candidate_root = os.path.join(cur, ".auto-refine")
            unfinalized = cls.list_unfinalized_runs(candidate_root)
            if len(unfinalized) > 1:
                names = [os.path.basename(os.path.dirname(p)) for p in unfinalized]
                runs_dir = os.path.join(candidate_root, "runs")
                raise SessionIntegrityError(
                    f"Multiple unfinalized sessions exist under '{runs_dir}' ({names}); "
                    "pass --session-dir or --state explicitly."
                )

            ptr_path = os.path.join(candidate_root, "active_session.json")
            if os.path.isfile(ptr_path):
                resolved, data = cls.read(candidate_root, ptr_path, strict=True)
                assert resolved is not None and data is not None
                if not os.path.isfile(resolved):
                    raise SessionIntegrityError(f"Active session state file referenced by {ptr_path} does not exist: {resolved}")
                state_obj = _load_checked_json(resolved, "state.json")
                if bool(data.get("finalized")) or (isinstance(state_obj, dict) and state_obj.get("finalized_at")):
                    raise SessionIntegrityError(
                        f"Active session at '{os.path.dirname(resolved)}' is already finalized; "
                        "bootstrap a new session or pass --session-dir explicitly."
                    )
                return resolved

            direct_state = os.path.join(candidate_root, "state.json")
            if os.path.isfile(direct_state):
                direct_obj = _load_checked_json(direct_state, "state.json")
                if isinstance(direct_obj, dict) and direct_obj.get("finalized_at"):
                    raise SessionIntegrityError(f"Session at '{candidate_root}' is already finalized; pass --state explicitly.")
                return os.path.abspath(direct_state)

            parent = os.path.dirname(cur)
            if parent == cur:
                return None
            cur = parent


class ProjectConfig:
    """Validates, loads, builds, and synchronizes `.auto-refine/config.json`."""

    @classmethod
    def validate(cls, cfg: dict[str, Any]) -> list[str]:
        """Return schema validation errors (empty list means valid)."""
        errors: list[str] = []
        for key in REQUIRED_CONFIG_KEYS:
            val = cfg.get(key)
            if key == "design_principles":
                if not isinstance(val, list) or not [x for x in val if isinstance(x, str) and x.strip()]:
                    errors.append("'design_principles' must be a non-empty list of strings")
            elif not isinstance(val, str) or not val.strip():
                errors.append(f"'{key}' must be a non-empty string")

        devices = cfg.get("target_devices")
        if "target_devices" in cfg and devices is not None:
            if not isinstance(devices, list) or not all(isinstance(x, str) and x.strip() for x in devices):
                errors.append("'target_devices' must be a list of non-empty strings when provided")

        for key in OPTIONAL_STRING_KEYS:
            if key not in cfg or cfg[key] is None:
                continue
            val = cfg[key]
            if not isinstance(val, str):
                errors.append(f"'{key}' must be a string or null when provided")
            elif key in _NON_EMPTY_OPTIONAL_KEYS and not val.strip():
                errors.append(f"'{key}' must be a non-empty string or null")
        return errors

    @classmethod
    def load(
        cls,
        config_path: str,
        *,
        exc_cls: type[Exception] = SystemExit,
        prefix: str = "Invalid or missing config",
        invalid_prefix: str = "Invalid config",
    ) -> dict[str, Any]:
        try:
            cfg = load_json(config_path)
        except (OSError, ValueError) as exc:
            raise exc_cls(f"{prefix} at {config_path}: {exc}") from exc
        errors = cls.validate(cfg)
        if errors:
            raise exc_cls(f"{invalid_prefix} at {config_path}: {'; '.join(errors)}")
        return cfg

    @classmethod
    def resolve_path_for_state(cls, state_path: str, stored_config_path: str | None) -> str | None:
        if not stored_config_path:
            return None
        if os.path.isabs(stored_config_path):
            return stored_config_path
        return os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(state_path)), stored_config_path))

    @classmethod
    def build_payload(
        cls, *, app_name: str, platform: str, target_devices: str, hig_standard: str, principles: list[str],
        auditor_model: str | None, auditor_reasoning_effort: str | None, record_command: str | None,
        ui_test_command: str, full_test_command: str, static_check_command: str | None,
        deploy_command: str | None, ledger_path: str | None, ledger_target: str | None,
    ) -> dict[str, Any]:
        default_ledger = f"qa-ledger-{slugify(ledger_target, 'target')}.md" if ledger_target else "qa-ledger.md"
        clean_opt = lambda v: v.strip() if isinstance(v, str) and v.strip() else None
        return {
            "app_name": app_name, "platform": platform, "target_devices": _split_csv(target_devices),
            "hig_standard": hig_standard, "design_principles": [p for p in principles if p.strip()],
            "auditor_model": clean_opt(auditor_model), "auditor_reasoning_effort": clean_opt(auditor_reasoning_effort),
            "record_command": record_command, "ui_test_command": ui_test_command, "full_test_command": full_test_command,
            "static_check_command": static_check_command, "deploy_command": deploy_command,
            "ledger_path": ledger_path or default_ledger,
        }

    @classmethod
    def clear_pending_sessions(cls, config_path: str) -> list[str]:
        """Clear `config_pending` on any session `state.json` waiting on `config_path`."""
        cfg_abs = os.path.abspath(config_path)
        root = _find_auto_refine_root(cfg_abs)
        if root is None or not os.path.isdir(root):
            return []

        ptr_path = os.path.join(root, "active_session.json")
        ptr_state = ActiveSessionPointer.read(root, ptr_path)[0] if os.path.isfile(ptr_path) else None
        raw_candidates = [os.path.join(root, "state.json"), ptr_state or "", *ActiveSessionPointer.iter_run_state_paths(root)]
        candidates = list(dict.fromkeys(os.path.abspath(p) for p in raw_candidates if p and os.path.isfile(p)))

        cleared: list[str] = []
        for state_path in candidates:
            try:
                with locked_file(state_path):
                    state_data = load_json(state_path)
                    if not isinstance(state_data, dict) or not state_data.get("config_pending"):
                        continue
                    resolved_cfg = cls.resolve_path_for_state(state_path, state_data.get("config_path"))
                    if resolved_cfg and os.path.abspath(resolved_cfg) == cfg_abs:
                        state_data["config_pending"] = False
                        save_json(state_path, state_data)
                        cleared.append(state_path)
            except (OSError, ValueError):
                continue
        return cleared


class SessionPacer:
    """UTC-canonical evaluator for stop policies, deadline budgets, and behavior completion."""

    def __init__(self, state: dict[str, Any], *, session_dir: str | None = None) -> None:
        self.state = state
        self.session_dir = os.path.abspath(session_dir) if session_dir else None

    @classmethod
    def avg_round_sec(
        cls,
        history: list[dict[str, Any]],
        default_sec: float,
        created_at_iso: str | None = None,
        tz: ZoneInfo | None = None,
    ) -> float:
        """Compute moving-average round duration from explicit durations or recorded UTC timestamps."""
        durations: list[float] = []
        for entry in history:
            raw = entry.get("total_duration_sec")
            if raw is None:
                raw = entry.get("duration_sec")
            if raw is not None and float(raw) > 0:
                durations.append(float(raw))
        if durations:
            recent = durations[-8:]
            return sum(recent) / len(recent)

        if history and created_at_iso:
            zone = tz or ZoneInfo("UTC")
            try:
                created_utc = _parse_iso_utc(str(created_at_iso), zone)
                recorded_utcs = [_parse_iso_utc(str(e["recorded_at"]), zone) for e in history if e.get("recorded_at")]
                if recorded_utcs:
                    elapsed = (max(recorded_utcs) - created_utc).total_seconds()
                    if elapsed > 0.0:
                        return elapsed / len(history)
            except ValueError:
                pass
        return default_sec

    @staticmethod
    def _check_capture_capabilities(brief: dict[str, Any] | None) -> None:
        caps = brief.get("capabilities") if isinstance(brief, dict) else None
        if isinstance(caps, dict) and caps.get("ready") is False:
            reasons = "; ".join(str(r) for r in (caps.get("reasons") or [])) or "capability check failed"
            raise SessionIntegrityError(f"Capture capability gate failed: {reasons}")

    @staticmethod
    def _artifact_summary(
        brief: dict[str, Any] | None, beh_summary: dict[str, Any] | None, def_summary: dict[str, Any] | None,
        map_edge_summary: dict[str, int] | None = None, *, map_doc: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        source = (brief or {}).get("source") or {}
        quality = ExplorationMap.summarize_quality(map_doc)
        # Explicit edge requirements determine scope. Preserve the discovery gate for unscoped sessions.
        is_paired = bool(
            (beh_summary or {}).get("unrecorded_source_edges")
            or (not quality["total"] and source.get("kind") == "prototype" and not source.get("self_reference"))
        )
        return {
            "brief": brief,
            "is_paired": is_paired,
            "beh_summary": beh_summary,
            "quality": quality,
            "def_summary": def_summary,
            "has_source_tracking": bool(is_paired or (beh_summary and beh_summary.get("total", 0) > 0)),
            "map_edge_summary": map_edge_summary,
        }

    @classmethod
    def inspect_artifacts(cls, session_dir: str) -> dict[str, Any]:
        """Inspect `brief.json`, `defects.json`, and `exploration_map.json` v3 (including embedded behaviors)."""
        s_abs = os.path.abspath(session_dir)

        brief_path = os.path.join(s_abs, "brief.json")
        brief = _load_checked_json(brief_path, "brief.json") if os.path.isfile(brief_path) else None
        cls._check_capture_capabilities(brief)

        def_path = os.path.join(s_abs, "defects.json")
        def_summary = _load_checked_json(def_path, "defects.json", summarize_defects) if os.path.isfile(def_path) else None

        map_path = os.path.join(s_abs, "exploration_map.json")
        map_data = _load_checked_json(map_path, "exploration_map.json", load_map) if os.path.isfile(map_path) else None
        beh_summary: dict[str, Any] | None = None
        map_edge_summary: dict[str, int] | None = None
        if isinstance(map_data, dict):
            beh_summary = _load_checked_json(
                map_path,
                "exploration_map.json",
                lambda p: ExplorationMap.summarize_behaviors_data(map_data, source_label=p),
            )
            edges = [e for e in (map_data.get("edges") or []) if isinstance(e, dict)]
            map_edge_summary = {
                "total": len(edges),
                "passed": sum(1 for e in edges if e.get("status") == "passed"),
                "pending_or_active": sum(1 for e in edges if e.get("status") in ("pending", "in_progress")),
            }

        return cls._artifact_summary(brief, beh_summary, def_summary, map_edge_summary, map_doc=map_data)

    def _evaluate_budget(
        self, *, mode: str, target_rounds: int | None, passed_rounds: int, wave_size: int,
        avg_round_sec: float, seconds_to_cutoff: float | None, estimated_additional: int | None,
    ) -> tuple[str, str, int]:
        if mode == "rounds":
            assert target_rounds is not None
            remaining = max(0, int(target_rounds) - passed_rounds)
            if remaining == 0:
                return ("wrap_up", f"target_rounds_reached ({passed_rounds}/{target_rounds})", 0)
            return ("continue", "within_budget", min(wave_size, remaining))

        if mode in ("until", "hybrid"):
            assert seconds_to_cutoff is not None
            if mode == "hybrid":
                assert target_rounds is not None
            met_target = mode == "hybrid" and passed_rounds >= int(target_rounds)

            if seconds_to_cutoff <= 0 or seconds_to_cutoff < avg_round_sec:
                expired = seconds_to_cutoff <= 0
                if mode == "until":
                    reason = "cutoff_reached" if expired else "insufficient_time_for_one_round"
                elif met_target:
                    reason = (
                        f"target_rounds_and_cutoff_reached ({passed_rounds}/{target_rounds})"
                        if expired else "target_rounds_met_insufficient_time_for_more"
                    )
                else:
                    reason = (
                        f"cutoff_reached_before_target ({passed_rounds}/{target_rounds})"
                        if expired else f"insufficient_time_before_target ({passed_rounds}/{target_rounds})"
                    )
                return ("wrap_up", reason, 0)

            cap = max(1, estimated_additional or 1)
            if mode == "until":
                return ("continue", "within_budget", min(wave_size, cap))
            if met_target:
                return ("continue", "extending_until_cutoff", min(wave_size, cap))
            return ("continue", "within_budget", min(wave_size, int(target_rounds) - passed_rounds, cap))

        raise ValueError(f"Unsupported mode: {mode}")

    @classmethod
    def inspect_artifacts_from_snapshot(
        cls, *, brief: dict[str, Any] | None, map_doc: dict[str, Any] | None, defects_list: list[dict[str, Any]] | None
    ) -> dict[str, Any]:
        """Derive artifact summary strictly from already-snapshotted in-memory documents."""
        cls._check_capture_capabilities(brief)
        beh_summary = summarize_behaviors_data(map_doc) if map_doc is not None else None
        def_summary = summarize_defects_data(defects_list) if defects_list is not None else None
        return cls._artifact_summary(brief, beh_summary, def_summary, map_doc=map_doc)

    def _apply_completion_gate(
        self, *, action: str, reason: str, recommended_wave_size: int, mode: str, wave_size: int,
        preloaded_artifacts: dict[str, Any] | None = None,
    ) -> tuple[str, str, int, dict[str, Any]]:
        if not self.session_dir and preloaded_artifacts is None:
            return (action, reason, recommended_wave_size, {})

        artifacts = preloaded_artifacts if preloaded_artifacts is not None else self.inspect_artifacts(self.session_dir or "")
        beh, df, is_paired = artifacts["beh_summary"], artifacts["def_summary"], artifacts["is_paired"]
        allow_zero = bool(self.state.get("incremental_zero_behavior_delta"))
        if allow_zero and isinstance(artifacts.get("brief"), dict):
            brief_obj = artifacts["brief"]
            qualifying = self.state.get("incremental_zero_behavior_qualifying")
            if not isinstance(qualifying, dict) or not str(qualifying.get("selection_fingerprint") or "").strip():
                allow_zero = False
            else:
                cur_src = brief_obj.get("source") or {}
                cur_fp = cur_src.get("selection_fingerprint") or SourceLocker.selection_fingerprint(
                    kind=str(cur_src.get("kind") or "prototype"),
                    self_reference=bool(cur_src.get("self_reference", False)),
                    paths=[str(p) for p in (cur_src.get("paths") or []) if str(p).strip()],
                )
                if cur_fp != qualifying.get("selection_fingerprint"):
                    allow_zero = False
                qual_sha = str(qualifying.get("source_sha256") or "").strip()
                cur_sha = str(cur_src.get("sha256") or "").strip()
                if qual_sha != cur_sha:
                    allow_zero = False
            dest = brief_obj.get("destination") or {}
            proj = str(dest.get("project_path") or "")
            tgt = str(dest.get("target") or dest.get("name") or "")
            plat = str(dest.get("platform") or "")
            if allow_zero and proj and tgt and plat:
                b_path = resolve_baseline_path(proj, tgt, plat)
                inc = compute_incremental_scope(b_path, brief_obj)
                allow_zero = BaselineStore.can_reuse_behavior_review(inc)
        open_defects = int((df or {}).get("open_count") or 0)
        has_source = bool(artifacts["has_source_tracking"])

        tot = int(beh["total"]) if (has_source and beh) else 0
        impl = int(beh["implemented_count"]) if (has_source and beh) else 0
        rem = int(beh["remaining_count"]) if (has_source and beh) else 0
        unrecorded = (beh or {}).get("unrecorded_source_edges", [])
        if unrecorded:
            beh_ready = False
        elif not has_source:
            beh_ready = True
        else:
            beh_ready = allow_zero if (is_paired and tot == 0) else (bool(beh and beh["all_implemented"]) if tot > 0 else True)

        quality = artifacts["quality"]
        remaining_checks = quality["remaining"]
        if beh_ready and not remaining_checks and open_defects == 0:
            completion_status = "complete" if action == "wrap_up" else "in_progress"
        elif action == "wrap_up" and mode == "rounds":
            action, completion_status = "continue", "in_progress"
            if unrecorded or (has_source and is_paired and tot == 0 and not allow_zero):
                reason = "behaviors_not_recorded_yet"
            elif has_source and not beh_ready:
                reason = f"behaviors_incomplete ({impl}/{tot} implemented)"
            elif remaining_checks:
                reason = f"quality_checks_incomplete ({quality['passed']}/{quality['total']} passed)"
            else:
                reason = f"open_defects_remaining ({open_defects})"
            recommended_wave_size = min(wave_size, max(1, rem or remaining_checks or open_defects or 1))
        else:
            completion_status = "incomplete" if action == "wrap_up" else "in_progress"

        extra: dict[str, Any] = {"completion_status": completion_status}
        if unrecorded:
            extra["unrecorded_source_edges"] = unrecorded
        if has_source:
            extra.update({
                "behaviors_implemented": impl,
                "behaviors_total": tot,
                "behaviors_remaining": rem,
            })
        if quality["total"]:
            extra.update(quality_checks_passed=quality["passed"], quality_checks_total=quality["total"],
                         quality_checks_remaining=remaining_checks)
            if remaining_checks:
                extra["pending_checks"] = quality["pending"]
        if has_source or quality["total"] or open_defects > 0:
            extra["open_defects"] = open_defects
        if has_source and beh and not beh_ready and completion_status == "incomplete":
            extra["missing_behaviors"] = beh["missing_behaviors"]
        return (action, reason, recommended_wave_size, extra)

    def evaluate(
        self, *, now_override: str | None = None, for_wave: bool = False,
        preloaded_artifacts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Evaluate stop policy, deadline budget, capability gates, and behavior completion."""
        tz, now = _state_tz_now(self.state, now_override)
        now_utc = now.astimezone(dt.timezone.utc)

        mode = self.state["mode"]
        target_rounds = self.state.get("target_rounds")
        wave_size = int(self.state.get("wave_size") or 5)
        history = self.state.get("rounds", [])
        passed_rounds = sum(1 for r in history if r.get("status") == "pass")
        avg_sec = self.avg_round_sec(
            history, float(self.state.get("default_round_sec") or 180.0),
            created_at_iso=self.state.get("created_at"), tz=tz,
        )

        deadline_iso, cutoff_iso = self.state.get("deadline"), self.state.get("cutoff")
        cutoff_utc = _parse_iso_utc(str(cutoff_iso), tz) if cutoff_iso else None
        seconds_to_cutoff = (cutoff_utc - now_utc).total_seconds() if cutoff_utc is not None else None
        estimated_additional = max(0, int(seconds_to_cutoff // max(30.0, avg_sec))) if seconds_to_cutoff is not None else None

        action, reason, rec_wave = self._evaluate_budget(
            mode=mode, target_rounds=target_rounds, passed_rounds=passed_rounds, wave_size=wave_size,
            avg_round_sec=avg_sec, seconds_to_cutoff=seconds_to_cutoff, estimated_additional=estimated_additional,
        )
        action, reason, rec_wave, extra = self._apply_completion_gate(
            action=action, reason=reason, recommended_wave_size=rec_wave, mode=mode, wave_size=wave_size,
            preloaded_artifacts=preloaded_artifacts,
        )
        if progress := self.state.get("journey_progress"):
            rec_wave = min(1, rec_wave)
            extra["progress"] = progress
            if not progress["current_coverage"]:
                if mode == "rounds" and action == "wrap_up":
                    action, reason, rec_wave = "continue", "journey_coverage_incomplete", 1
                extra["completion_status"] = "incomplete" if action == "wrap_up" else "in_progress"
        if not for_wave and action == "continue":
            rec_wave = 1

        return {
            "action": action, "reason": reason, "mode": mode, "timezone": str(tz), "now": now.isoformat(),
            "deadline": deadline_iso, "cutoff": cutoff_iso, "passed_rounds": passed_rounds, "target_rounds": target_rounds,
            "banked_waves": len(self.state.get("waves", [])),
            "seconds_to_cutoff": round(seconds_to_cutoff, 1) if seconds_to_cutoff is not None else None,
            "avg_round_sec": round(avg_sec, 1), "estimated_additional_rounds": estimated_additional,
            "recommended_wave_size": rec_wave, **extra,
        }

    @classmethod
    def evaluate_completion(
        cls, session_dir: str, now_override: str | None = None,
        *, state_doc: dict[str, Any] | None = None, brief_doc: dict[str, Any] | None = None,
        map_doc: dict[str, Any] | None = None, defects_list: list[dict[str, Any]] | None = None,
        use_snapshot: bool = False,
    ) -> dict[str, Any]:
        """Evaluate session completion status for report rendering and finalizers."""
        s_abs = os.path.abspath(session_dir)
        if use_snapshot:
            artifacts = cls.inspect_artifacts_from_snapshot(
                brief=brief_doc, map_doc=map_doc, defects_list=defects_list
            )
            # A report without a state file passes an empty snapshot.
            state = state_doc or None
        else:
            state_path = os.path.join(s_abs, "state.json")
            state = load_json(state_path) if os.path.isfile(state_path) else None
            artifacts = None

        if state is not None:
            ev = cls(state, session_dir=s_abs).evaluate(
                now_override=now_override, for_wave=True, preloaded_artifacts=artifacts,
            )
            status = ev.get("completion_status") or ("complete" if ev["action"] == "wrap_up" else "in_progress")
            return {"completion_status": status, "evaluation": ev}

        if artifacts is None:
            artifacts = cls.inspect_artifacts(s_abs)
        beh, df = artifacts["beh_summary"], artifacts["def_summary"]
        if artifacts["is_paired"] and (not beh or beh.get("total", 0) == 0):
            return {"completion_status": "in_progress", "evaluation": None}
        if (artifacts["quality"]["remaining"] or (beh and beh.get("total", 0) > 0 and not beh["all_implemented"])
                or (df and int(df.get("open_count") or 0) > 0)):
            return {"completion_status": "incomplete", "evaluation": None}
        return {"completion_status": "complete", "evaluation": None}


class SessionController:
    """Manages session bootstrap, round/wave recording, and deadline extensions for one `state.json`."""

    def __init__(self, state_path: str) -> None:
        self.state_path = os.path.abspath(state_path)
        self.session_dir = os.path.dirname(self.state_path)

    @classmethod
    def validate_policy_args(cls, args: argparse.Namespace) -> tuple[ZoneInfo, dt.datetime]:
        tz = ZoneInfo(args.tz)
        now = resolve_now(args.now, tz)
        checks = (
            (args.mode in ("until", "hybrid") and not args.until, "--until is required for modes 'until' and 'hybrid'"),
            (args.mode in ("rounds", "hybrid") and args.rounds is None, "--rounds is required for modes 'rounds' and 'hybrid'"),
            (args.rounds is not None and args.rounds <= 0, "--rounds must be a positive integer"),
            (args.wave_size <= 0, "--wave-size must be a positive integer"),
            (args.buffer_minutes < 0, "--buffer-minutes must be >= 0"),
            (args.default_round_sec <= 0, "--default-round-sec must be > 0"),
        )
        for is_invalid, message in checks:
            if is_invalid:
                raise SystemExit(message)
        return tz, now

    @classmethod
    def build_initial_state(
        cls, args: argparse.Namespace, state_path: str, *, allow_pending_config: bool = False
    ) -> tuple[dict[str, Any], dt.datetime]:
        tz, now = cls.validate_policy_args(args)
        config_pending = bool(args.config and allow_pending_config and not os.path.isfile(args.config))
        if args.config and not config_pending:
            ProjectConfig.load(args.config)

        config_path = (
            os.path.relpath(os.path.abspath(args.config), os.path.dirname(os.path.abspath(state_path)))
            if args.config else None
        )
        deadline_utc = parse_clock_or_iso(args.until, tz, now).astimezone(dt.timezone.utc) if args.until else None
        cutoff_utc = (deadline_utc - dt.timedelta(minutes=args.buffer_minutes)) if deadline_utc is not None else None
        deadline_dt = deadline_utc.astimezone(tz) if deadline_utc is not None else None
        cutoff_dt = cutoff_utc.astimezone(tz) if cutoff_utc is not None else None

        state: dict[str, Any] = {
            "version": 2, "config_path": config_path, "config_pending": config_pending, "mode": args.mode,
            "timezone": args.tz, "created_at": now.isoformat(), "target_rounds": args.rounds, "wave_size": args.wave_size,
            "buffer_minutes": args.buffer_minutes if deadline_dt else 0, "default_round_sec": args.default_round_sec,
            "deadline": deadline_dt.isoformat() if deadline_dt else None,
            "cutoff": cutoff_dt.isoformat() if cutoff_dt else None, "waves": [], "rounds": [],
        }
        return state, now

    @classmethod
    def bootstrap(cls, args: argparse.Namespace) -> dict[str, Any]:
        _tz, now = cls.validate_policy_args(args)
        raw_src = getattr(args, "source_path", None) or []
        src_paths = [raw_src] if isinstance(raw_src, str) else [str(p) for p in raw_src if str(p).strip()]
        for sp in src_paths:
            if not sp.startswith(("http://", "https://")) and not os.path.exists(sp):
                raise SystemExit(f"Source artifact not found at {sp}")

        cfg: dict[str, Any] = {}
        allow_pending = bool(getattr(args, "allow_pending_config", False))
        if allow_pending and not os.path.isfile(args.config):
            if not args.product.strip() or not args.platform.strip():
                raise SystemExit("--allow-pending-config requires explicit --product and --platform flags.")
        else:
            cfg = ProjectConfig.load(args.config)

        product = args.product.strip() or str(cfg.get("app_name") or "")
        platform = args.platform.strip() or str(cfg.get("platform") or "")
        target_name = str(getattr(args, "target", None) or "").strip() or product
        project_path = os.path.abspath(str(getattr(args, "project_path", None) or os.getcwd()))
        if os.path.isdir(project_path):
            Worktree.resolve(project_path).check_available()
        devices = cfg.get("target_devices") or []
        device = args.device.strip() or (str(devices[0]) if isinstance(devices, list) and devices else "")

        base_session_id = format_session_id(args.task, product, platform, args.tz, now=now)
        session_id, session_dir = reserve_new_session_dir(args.runs_root, base_session_id)
        state_path = os.path.join(session_dir, "state.json")

        try:
            manifest = allocate_session_and_run(
                runs_root=args.runs_root, task=args.task, product=product,
                platform=platform, tz_name=args.tz, session_id=session_id,
                session_dir=session_dir, device=device,
            )
            state, now = cls.build_initial_state(args, state_path, allow_pending_config=allow_pending)
            ensure_auto_refine_gitignore(state_path)

            map_path = os.path.join(session_dir, "exploration_map.json")
            defects_path = os.path.join(session_dir, "defects.json")
            brief_path = os.path.join(session_dir, "brief.json")
            init_exploration_map(map_path)
            init_defects_file(defects_path)

            src_kind = getattr(args, "source_kind", None) or ("prototype" if src_paths else "product")
            brief_obj = init_or_update_brief(
                brief_path, source_kind=src_kind, source_paths=src_paths or None, self_reference=not src_paths,
                instructions=getattr(args, "instruction", None) or [], destination_name=product,
                project_path=project_path, destination_target=target_name,
                destination_platform=platform, destination_version=getattr(args, "target_version", None),
            )

            local_paths = [p for p in src_paths if not p.startswith(("http://", "https://"))]
            if local_paths:
                SourceLocker(session_dir).lock_and_update_brief(
                    local_paths, brief_path=brief_path, kind=src_kind, self_reference=False,
                )
                brief_obj = load_json(brief_path)

            baseline_path = resolve_baseline_path(project_path, target_name, platform)
            inc_scope = compute_incremental_scope(baseline_path, brief_obj)
            if BaselineStore.can_reuse_behavior_review(inc_scope):
                src_block = brief_obj.get("source") or {}
                state["incremental_zero_behavior_delta"] = True
                state["incremental_zero_behavior_qualifying"] = {
                    "selection_fingerprint": SourceLocker.selection_fingerprint(
                        kind=str(src_block.get("kind") or "prototype"),
                        self_reference=bool(src_block.get("self_reference", False)),
                        paths=[str(p) for p in (src_block.get("paths") or []) if str(p).strip()],
                    ),
                    "source_sha256": src_block.get("sha256"),
                    "baseline_updated_at": inc_scope.get("baseline_updated_at"),
                }

            save_json(state_path, state)
            baseline_ref = (
                os.path.relpath(baseline_path, project_path).replace(os.sep, "/")
                if os.path.isdir(project_path) else baseline_path
            )
            manifest_payload = write_session_manifest(session_dir, baseline_ref=baseline_ref)
        except BaseException:
            if os.path.isdir(session_dir):
                shutil.rmtree(session_dir, ignore_errors=True)
            raise

        ActiveSessionPointer.write(state_path, now.isoformat())
        evaluation = SessionPacer(state, session_dir=session_dir).evaluate(now_override=args.now, for_wave=True)
        return {
            "session_id": str(manifest["session_id"]), "session_dir": session_dir,
            "run_dir": os.path.abspath(manifest["run_dir"]), "state_path": state_path,
            "manifest_path": os.path.join(session_dir, "manifest.json"), "manifest": manifest_payload,
            "config_path": os.path.abspath(args.config),
            "config_pending": allow_pending and not os.path.isfile(args.config),
            "exploration_map_path": map_path, "defects_path": defects_path, "brief_path": brief_path,
            "baseline_path": baseline_path, "incremental_scope": inc_scope, "evaluation": evaluation,
        }

    def _ensure_config_ready(self, state: dict[str, Any]) -> None:
        if not state.get("config_pending"):
            return
        resolved_cfg = ProjectConfig.resolve_path_for_state(self.state_path, state.get("config_path"))
        if resolved_cfg and os.path.isfile(resolved_cfg):
            ProjectConfig.load(
                resolved_cfg, exc_cls=SessionIntegrityError,
                prefix="Invalid pending config", invalid_prefix="Invalid pending config",
            )
            state["config_pending"] = False
            return
        raise SessionIntegrityError(
            f"Project config is still pending at '{resolved_cfg or state.get('config_path')}'; "
            "run autorefine.py session init-config before starting or recording rounds or waves."
        )

    def reconcile_progress(self, now_override: str | None = None, *, stale_after: int | None = None,
                           finalizing: bool = False) -> dict[str, Any]:
        """Recover a milestone from durable build outcomes, including after an interrupted write."""
        map_path = os.path.join(self.session_dir, "exploration_map.json")
        defects_path = os.path.join(self.session_dir, "defects.json")
        with locked_files(self.state_path, map_path, defects_path):
            state = load_json(self.state_path)
            if state.get("finalized_at") or not os.path.isfile(map_path):
                return state
            data = _load_checked_json(map_path, "exploration_map.json", load_map)
            if not data.get("journeys"):
                # Source metadata marks a new session before the first confirmed journey exists.
                if os.path.isfile(os.path.join(self.session_dir, "source", "metadata.json")) and not state.get("rounds"):
                    cursor = _load_optional_json(os.path.join(self.session_dir, "source", "discovery.json"))
                    progress = {"phase": "discover" if cursor or data.get("edges") else "prepare_baseline",
                                "iteration": 1, "journeys": 0, "active_tasks": 0, "current_coverage": False}
                    if state.get("journey_progress") != progress:
                        state["journey_progress"] = progress
                        save_json(self.state_path, state)
                return state
            if state.get("active_rounds") or any("build_id" not in r for r in state.get("rounds", [])):
                raise SessionIntegrityError("Legacy rounds and journey milestones require separate sessions.")
            tz, now = _state_tz_now(state, now_override)
            registry = TaskRegistry(data)
            previous_tasks = dict(registry.tasks)
            released = registry.recover(now, stale_after) if stale_after is not None else []
            if finalizing:
                released.extend(data["task_registry"])
                data["task_registry"].clear()
            defects = load_defects(defects_path) if os.path.isfile(defects_path) else []
            open_ids = [d["defect_id"] for d in defects if d.get("status", "open") == "open"]
            history = registry.history
            build = history.latest
            changed = bool(released)
            open_edges = {eid for d in defects if d.get("status", "open") == "open" for eid in d.get("edge_ids", [])}
            for edge in data["edges"]:
                if edge["id"] in open_edges and edge.get("status") == "passed":
                    edge["status"] = "in_progress"
                    changed = True
            diag = ExplorationMap.validate_data(data, defects_list=defects)
            uncovered = diag["uncovered_edge_ids"]
            if (build and build["status"] == "verifying" and len(build["outcomes"]) == len(history.journeys)
                    and diag["valid"] and not uncovered and not open_ids and not state.get("config_pending")
                    and not data.get("implementation_pending") and not registry.active()
                    and not any(history.ready(j) for j in history.journeys)):
                if ExplorationMap(map_path).verified_cases(history):
                    build.update(status="passed", verified_at=now.isoformat())
                    changed = True
                    for edge in data["edges"]:
                        if edge.get("review", {}).get("scope", {}).get("build_id") == build["id"]:
                            ExplorationMap._reconcile_edge_status(edge, {}, promote=True)
            if changed:
                # The map is authoritative. Recovery below can recreate a missing state entry.
                ExplorationMap(map_path).save(data)
                for task_id in released:
                    Worktree.forget(map_path, previous_tasks[task_id])
            existing = {r["build_id"] for r in state["rounds"]}
            for verified in history.builds:
                if verified["status"] != "passed" or verified["id"] in existing:
                    continue
                rid = verified["round_id"]
                started = state["rounds"][-1]["recorded_at"] if state["rounds"] else state["created_at"]
                elapsed = self._resolve_round_duration(None, {"started_at": started}, tz,
                                                       dt.datetime.fromisoformat(verified["verified_at"]))
                state["rounds"].append({
                    "round_id": rid, "build_id": verified["id"], "wave": len(state["rounds"]) + 1,
                    "path_ids": [j["id"] for j in verified["journeys"]], "status": "pass",
                    "recorded_at": verified["verified_at"], "duration_sec": elapsed, "total_duration_sec": elapsed,
                    "defect_ids": [d["defect_id"] for d in defects if d.get("round_id") == rid],
                })
                changed = True
            active = registry.active()
            ready = sum(history.ready(jid) for jid in history.journeys)
            iteration = 1 + len(state["rounds"])
            cursor = _load_optional_json(os.path.join(self.session_dir, "source", "discovery.json"))
            in_discovery = cursor.get("iteration") == iteration
            current = bool(build and build["status"] == "passed" and diag["valid"]
                           and not (active or ready or uncovered or open_ids or data.get("implementation_pending")
                                    or in_discovery)
                           and all(history.current(jid) for jid in history.journeys))
            phase = "prepare_baseline"
            if uncovered or not diag["valid"] or (in_discovery and cursor.get("phase") != "discovered"):
                phase = "discover"
            elif active or ready:
                phase = "implement" if active or any(history.needs_work(j) for j in history.journeys) else "integrate"
            elif build and build["status"] != "passed":
                if any(not history.current(jid) for jid in history.journeys):
                    phase = "dispatch"
                elif len(build["outcomes"]) != len(history.journeys):
                    phase = "verify"
                else:
                    phase = "repair" if build["status"] == "failed" or open_ids else "verify"
            elif not current:
                phase = "dispatch"
            progress = {
                "iteration": iteration, "phase": phase, "journeys": len(history.journeys), "current_coverage": current,
                "active_tasks": len(active), "ready_for_integration": ready,
                "build_id": build["id"] if build else None, "open_defect_ids": open_ids,
                "uncovered_edge_ids": uncovered,
                "verified_on_build": sum(v == "passed" for v in build["outcomes"].values()) if build else 0,
                "evaluated_on_build": len(build["outcomes"]) if build else 0,
            }
            if state.get("journey_progress") != progress or changed:
                state["journey_progress"] = progress
                save_json(self.state_path, state)
            return state

    @staticmethod
    def _require_legacy_map(map_path: str) -> None:
        if ((os.path.isfile(map_path) and load_map(map_path).get("journeys"))
                or os.path.isfile(os.path.join(os.path.dirname(map_path), "source", "metadata.json"))):
            raise SessionIntegrityError("Journey sessions advance automatically after a fully verified build.")

    def start_round(self, args: argparse.Namespace) -> dict[str, Any]:
        """Compatibility for old edge-only sessions."""
        map_path = os.path.join(self.session_dir, "exploration_map.json")
        with locked_files(self.state_path, map_path):
            state = load_json(self.state_path)
            self._ensure_config_ready(state)
            self._require_legacy_map(map_path)
            _, now = _state_tz_now(state, args.now)
            entry = {"round_id": args.round_id, "wave": args.wave, "started_at": now.isoformat()}
            for field in ("edge_id", "run_dir"):
                if value := _clean_optional_id(getattr(args, field, None)):
                    entry[field] = value
            state.setdefault("active_rounds", {})[args.round_id] = entry
            save_json(self.state_path, state)
        return {"state_path": self.state_path, **entry}

    def _resolve_round_duration(
        self, explicit_dur: float | None, active_entry: dict[str, Any] | None, tz: ZoneInfo, now: dt.datetime
    ) -> float | None:
        if explicit_dur is not None:
            return explicit_dur
        if not isinstance(active_entry, dict) or not active_entry.get("started_at"):
            return None
        try:
            started_utc = _parse_iso_utc(str(active_entry["started_at"]), tz)
            elapsed = (now.astimezone(dt.timezone.utc) - started_utc).total_seconds()
            return round(elapsed, 2) if elapsed > 0.0 else None
        except ValueError:
            return None

    def record_round(self, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
        audited_frames = _split_csv(args.audited_frames)
        if getattr(args, "validate_audited_frames", False):
            missing = [
                f for f in audited_frames
                if not any(os.path.isfile(c) for c in (f, os.path.join(self.session_dir, f), os.path.abspath(f)))
            ]
            if missing:
                return (2, {"valid": False, "missing_audited_frames": missing})

        map_path = os.path.join(self.session_dir, "exploration_map.json")
        with locked_files(self.state_path, map_path):
            state = load_json(self.state_path)
            self._ensure_config_ready(state)
            self._require_legacy_map(map_path)
            tz, now = _state_tz_now(state, args.now)

            rounds: list[dict[str, Any]] = state.setdefault("rounds", [])
            active_rounds = state.get("active_rounds")
            active_peek = active_rounds.get(args.round_id) if isinstance(active_rounds, dict) else None
            prev = next((r for r in rounds if r.get("round_id") == args.round_id), None) or {}

            def pick_field(field: str) -> str:
                cleaned = _clean_optional_id(getattr(args, field, None))
                if cleaned:
                    return cleaned
                return _clean_optional_id((active_peek or {}).get(field)) or _clean_optional_id(prev.get(field))

            resolved_edge_id = pick_field("edge_id")
            if resolved_edge_id and os.path.isfile(map_path):
                map_data = _load_checked_json(map_path, "exploration_map.json", load_map)
                registered_edges = {
                    str(e.get("id") or "") for e in (map_data.get("edges") or []) if isinstance(e, dict) and e.get("id")
                }
                if resolved_edge_id not in registered_edges:
                    raise SessionIntegrityError(
                        f"Cannot record round '{args.round_id}': edge_id '{resolved_edge_id}' is not registered in {map_path}."
                    )

            active_entry = active_rounds.pop(args.round_id, None) if isinstance(active_rounds, dict) else None
            resolved_dur = self._resolve_round_duration(args.duration_sec, active_entry, tz, now)

            attempts = (int(prev.get("attempts") or 1) + 1) if prev else 1
            prev_total = prev.get("total_duration_sec")
            if prev_total is None:
                prev_total = prev.get("duration_sec")

            if prev and resolved_dur is not None:
                total_dur: float | None = float(prev_total or 0.0) + float(resolved_dur)
            elif resolved_dur is not None:
                total_dur = float(resolved_dur)
            elif prev_total is not None:
                total_dur = float(prev_total)
            else:
                total_dur = None

            defect_ids = _split_csv(getattr(args, "defect_ids", ""))
            if not defect_ids and isinstance(prev.get("defect_ids"), list):
                defect_ids = [str(d).strip() for d in prev["defect_ids"] if str(d).strip()]

            entry: dict[str, Any] = {
                "round_id": args.round_id, "wave": args.wave, "status": args.status, "attempts": attempts,
                "duration_sec": resolved_dur, "total_duration_sec": total_dur,
                "audited_frames": audited_frames, "notes": args.notes, "recorded_at": now.isoformat(),
            }
            if resolved_edge_id:
                entry["edge_id"] = resolved_edge_id
            resolved_run_dir = pick_field("run_dir")
            if resolved_run_dir:
                entry["run_dir"] = resolved_run_dir
            if defect_ids:
                entry["defect_ids"] = defect_ids

            _upsert_by_key(rounds, "round_id", args.round_id, entry)
            save_json(self.state_path, state)
            write_session_manifest(self.session_dir)

        return (0, SessionPacer(state, session_dir=self.session_dir).evaluate(now_override=args.now, for_wave=True))

    def record_wave(self, args: argparse.Namespace) -> dict[str, Any]:
        with locked_file(self.state_path):
            state = load_json(self.state_path)
            self._ensure_config_ready(state)
            _, now = _state_tz_now(state, args.now)
            if state.get("journey_progress"):
                ids = _split_csv(args.rounds)
                if len(ids) != 1 or not any(r["round_id"] == ids[0] and r["wave"] == args.wave for r in state["rounds"]):
                    raise SessionIntegrityError("Checkpoint one automatically verified round under its assigned wave.")
            wave_entry = {
                "wave": args.wave, "commit": args.commit, "rounds": _split_csv(args.rounds),
                "notes": args.notes, "banked_at": now.isoformat(),
            }
            _upsert_by_key(state.setdefault("waves", []), "wave", args.wave, wave_entry)
            save_json(self.state_path, state)
            write_session_manifest(self.session_dir)
        return SessionPacer(state, session_dir=self.session_dir).evaluate(now_override=args.now, for_wave=True)

    def _extend_deadline(
        self, state: dict[str, Any], args: argparse.Namespace, tz: ZoneInfo,
        now: dt.datetime, buf_min: int, explicit_mode: str | None,
    ) -> None:
        if explicit_mode == "rounds":
            raise SystemExit("Cannot pass --mode rounds while extending --until or --hours.")

        old_iso = state.get("deadline")
        old_utc = _parse_iso_utc(str(old_iso), tz) if old_iso else None
        if args.until:
            new_utc = parse_clock_or_iso(args.until, tz, now).astimezone(dt.timezone.utc)
            new_deadline = new_utc.astimezone(tz)
            if old_utc is not None and new_utc < old_utc:
                raise SystemExit(
                    f"Refusing to shrink existing deadline ({old_iso}) to earlier time ({new_deadline.isoformat()})."
                )
        else:
            if float(args.hours) <= 0:
                raise SystemExit("--hours must be > 0")
            now_utc = now.astimezone(dt.timezone.utc)
            anchor_utc = old_utc if (old_utc is not None and old_utc >= now_utc) else now_utc
            new_utc = anchor_utc + dt.timedelta(seconds=round(float(args.hours) * 3600.0))
            new_deadline = new_utc.astimezone(tz)

        state["deadline"] = new_deadline.isoformat()
        state["cutoff"] = (new_utc - dt.timedelta(minutes=buf_min)).astimezone(tz).isoformat()
        state["buffer_minutes"] = buf_min
        if explicit_mode is None and state.get("mode") == "rounds":
            state["mode"] = "hybrid"

    def _extend_rounds(self, state: dict[str, Any], args: argparse.Namespace, explicit_mode: str | None) -> None:
        if explicit_mode == "until":
            raise SystemExit("Cannot pass --mode until while extending --add-rounds.")
        if int(args.add_rounds) <= 0:
            raise SystemExit("--add-rounds must be a positive integer")
        passed = sum(1 for r in (state.get("rounds") or []) if r.get("status") == "pass")
        prev_target = state.get("target_rounds")
        base_rounds = max(int(prev_target), passed) if prev_target is not None else passed
        state["target_rounds"] = base_rounds + int(args.add_rounds)
        if explicit_mode is None and state.get("mode") == "until":
            state["mode"] = "hybrid"

    def _apply_explicit_mode(self, state: dict[str, Any], explicit_mode: str) -> None:
        if explicit_mode == "rounds" and state.get("target_rounds") is None:
            raise SystemExit("--mode rounds requires target_rounds (pass --add-rounds).")
        if explicit_mode == "until" and not state.get("deadline"):
            raise SystemExit("--mode until requires an active deadline (pass --until or --hours).")
        if explicit_mode == "hybrid" and (state.get("target_rounds") is None or not state.get("deadline")):
            raise SystemExit("--mode hybrid requires both target_rounds and an active deadline.")

        if explicit_mode == "rounds":
            state["deadline"], state["cutoff"], state["buffer_minutes"] = None, None, 0
        elif explicit_mode == "until":
            state["target_rounds"] = None
        state["mode"] = explicit_mode

    def extend(self, args: argparse.Namespace) -> dict[str, Any]:
        explicit_mode = getattr(args, "mode", None)
        if not args.until and args.hours is None and args.add_rounds is None and not explicit_mode:
            raise SystemExit("extend requires at least one of --until, --hours, --add-rounds, or --mode")

        with locked_file(self.state_path):
            state = load_json(self.state_path)
            prev_mode = str(state.get("mode") or "rounds")
            tz, now = _state_tz_now(state, args.now)

            stored_buf = state.get("buffer_minutes")
            buf_min = args.buffer_minutes if args.buffer_minutes is not None else (int(stored_buf) if stored_buf is not None else 20)
            if buf_min < 0:
                raise SystemExit("--buffer-minutes must be >= 0")

            if args.until or args.hours is not None:
                self._extend_deadline(state, args, tz, now, buf_min, explicit_mode)
            if args.add_rounds is not None:
                self._extend_rounds(state, args, explicit_mode)
            if explicit_mode is not None:
                self._apply_explicit_mode(state, explicit_mode)

            mode_changed = state.get("mode") != prev_mode
            if mode_changed:
                state.setdefault("mode_transitions", []).append(
                    {"from_mode": prev_mode, "to_mode": state["mode"], "changed_at": now.isoformat()}
                )
            save_json(self.state_path, state)

        evaluation = SessionPacer(state, session_dir=self.session_dir).evaluate(now_override=args.now, for_wave=True)
        evaluation["previous_mode"] = prev_mode
        evaluation["mode_changed"] = mode_changed
        return evaluation


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

write_active_session_pointer = ActiveSessionPointer.write
resolve_active_session_state_path = ActiveSessionPointer.resolve_state_path
resolve_config_path_for_status = ProjectConfig.resolve_path_for_state
clear_pending_config_for_sessions = ProjectConfig.clear_pending_sessions
validate_config_dict = ProjectConfig.validate
init_config_payload = ProjectConfig.build_payload
evaluate_session_completion = SessionPacer.evaluate_completion
build_initial_state = SessionController.build_initial_state
bootstrap_session_state = SessionController.bootstrap


def evaluate_state(
    state: dict[str, Any], now_override: str | None = None, for_wave: bool = False, session_dir: str | None = None
) -> dict[str, Any]:
    return SessionPacer(state, session_dir=session_dir).evaluate(now_override=now_override, for_wave=for_wave)


def start_round_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    return SessionController(state_path).start_round(args)


def record_round_state(state_path: str, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    return SessionController(state_path).record_round(args)


def record_wave_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    return SessionController(state_path).record_wave(args)


def extend_session_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    return SessionController(state_path).extend(args)

# ---------------------------------------------------------------------------
# CLI subcommand handlers (`autorefine.py session ...`)
# ---------------------------------------------------------------------------


def _resolve_state_path(args: argparse.Namespace) -> str:
    if getattr(args, "state", None):
        return str(args.state)
    if getattr(args, "session_dir", None):
        return os.path.join(str(args.session_dir), "state.json")
    active = resolve_active_session_state_path()
    if active:
        return active
    raise SystemExit("Either --state/--state-file, --session-dir, or an active .auto-refine session must be present")


def cmd_init_config(args: argparse.Namespace) -> int:
    cfg = init_config_payload(
        app_name=args.app_name,
        platform=args.platform,
        target_devices=args.target_devices,
        hig_standard=args.hig_standard,
        principles=args.principle,
        auditor_model=args.auditor_model,
        auditor_reasoning_effort=args.auditor_reasoning_effort,
        record_command=args.record_command,
        ui_test_command=args.ui_test_command,
        full_test_command=args.full_test_command,
        static_check_command=args.static_check_command,
        deploy_command=args.deploy_command,
        ledger_path=args.ledger_path,
        ledger_target=args.ledger_target,
    )
    errors = validate_config_dict(cfg)
    if errors:
        print(json.dumps({"valid": False, "errors": errors}, indent=2), file=sys.stderr)
        return 1
    with Worktree.project_edit(args.config):
        save_json(args.config, cfg)
        ensure_auto_refine_gitignore(args.config)
    clear_pending_config_for_sessions(args.config)
    print(json.dumps({"valid": True, "config": os.path.abspath(args.config), **cfg}, indent=2))
    return 0


def cmd_validate_config(args: argparse.Namespace) -> int:
    errors = validate_config_dict(load_json(args.config))
    print(json.dumps({"valid": not errors, "errors": errors, "config": os.path.abspath(args.config)}, indent=2))
    return 0 if not errors else 1


def cmd_init(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state, now = build_initial_state(args, state_path)
    save_json(state_path, state)
    ensure_auto_refine_gitignore(state_path)
    write_active_session_pointer(state_path, now.isoformat())
    sdir = os.path.dirname(os.path.abspath(state_path))
    print(json.dumps(evaluate_state(state, args.now, for_wave=True, session_dir=sdir), indent=2))
    return 0


def cmd_bootstrap_session(args: argparse.Namespace) -> int:
    print(json.dumps(bootstrap_session_state(args), indent=2))
    return 0




def cmd_start_round(args: argparse.Namespace) -> int:
    print(json.dumps(start_round_state(_resolve_state_path(args), args), indent=2))
    return 0


def cmd_record_round(args: argparse.Namespace) -> int:
    rc, payload = record_round_state(_resolve_state_path(args), args)
    print(json.dumps(payload, indent=2), file=sys.stderr if rc != 0 else sys.stdout)
    return rc


def cmd_record_wave(args: argparse.Namespace) -> int:
    print(json.dumps(record_wave_state(_resolve_state_path(args), args), indent=2))
    return 0


def sync_session(path: str) -> None:
    """After a CLI transaction, project journey progress for the canonical session only."""
    state = os.path.join(os.path.dirname(os.path.abspath(path)), "state.json")
    if os.path.basename(path) in ("exploration_map.json", "defects.json") and os.path.isfile(state):
        SessionController(state).reconcile_progress()


def cmd_check(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = SessionController(state_path).reconcile_progress(args.now, stale_after=args.stale_after)
    result = evaluate_state(state, args.now, for_wave=args.for_wave, session_dir=os.path.dirname(os.path.abspath(state_path)))
    print(json.dumps(result, indent=2))
    return 0 if result["action"] == "continue" else WRAP_UP_EXIT_CODE


def cmd_status(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = SessionController(state_path).reconcile_progress(args.now)
    resolved_cfg = resolve_config_path_for_status(state_path, state.get("config_path"))
    cfg = load_json(resolved_cfg) if (resolved_cfg and os.path.exists(resolved_cfg)) else None
    summary = {
        "evaluation": evaluate_state(state, args.now, for_wave=True, session_dir=os.path.dirname(os.path.abspath(state_path))),
        "config_path": state.get("config_path"),
        "config": cfg,
        "waves": state.get("waves", []),
        "rounds": state.get("rounds", []),
    }
    if state.get("journey_progress"):
        summary["tasks"] = TaskRegistry(load_map(os.path.join(os.path.dirname(state_path), "exploration_map.json"))).active()
    print(json.dumps(summary, indent=2))
    return 0


def cmd_extend(args: argparse.Namespace) -> int:
    print(json.dumps(extend_session_state(_resolve_state_path(args), args), indent=2))
    return 0


def _add_state_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state", "--state-file", dest="state", default=None,
                        help="Use this state.json file. Overrides --session-dir.")
    parser.add_argument("--session-dir", default=None,
                        help="Read or write state.json here. Defaults to the active session.")
    parser.add_argument("--now", default=None, help="Override the current time with HH:MM or an ISO 8601 timestamp.")


def _add_stop_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", required=True, choices=["rounds", "until", "hybrid"],
                        help="Choose a round target, a deadline or both. Hybrid requires both options.")
    parser.add_argument("--rounds", type=int, default=None, help="Set the minimum passing rounds for rounds or hybrid (> 0).")
    parser.add_argument("--until", default=None,
                        help="Set the deadline for until or hybrid. Use the next HH:MM in --tz or an ISO 8601 timestamp.")
    parser.add_argument("--tz", default="UTC", help="Use this IANA time zone for local times (default: %(default)s).")
    parser.add_argument("--buffer-minutes", type=int, default=20,
                        help="Reserve this many minutes before the deadline for wrap-up (default: %(default)s, minimum 0).")
    parser.add_argument("--wave-size", type=int, default=5,
                        help="Group this many rounds per wave (default: %(default)s, minimum 1).")
    parser.add_argument("--default-round-sec", type=float, default=180.0,
                        help="Estimate seconds per round before timing data exists (default: %(default)s, must be positive).")


def _add_round_options(parser: argparse.ArgumentParser) -> None:
    _add_state_options(parser)
    parser.add_argument("--round-id", required=True, help="Identify the round. Reuse this ID when retrying it.")
    parser.add_argument("--wave", type=int, default=None, help="Associate this round with a wave number.")
    parser.add_argument("--edge-id", default=None, help="Link this round to a registered exploration map edge.")
    parser.add_argument("--run-dir", default=None, help="Identify the run-N directory containing the captured evidence.")


_INSTRUCTION_HELP = "Store the user's exact words. Repeat for multiple instructions."


def build_controller_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autorefine.py session",
        description="Set up a project, track refinement rounds and preserve evidence across sessions.",
        epilog="Use COMMAND --help for examples. Commands print JSON on success. Invalid arguments exit 2.",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p_cfg = add_command(
        sub, "init-config", "Create or replace the project configuration.",
        "Include at least one nonempty --principle. Print the validated JSON and clear pending setup for "
        "sessions using this file. Invalid configuration exits 1.",
        usage="%(prog)s --config FILE --app-name NAME --platform PLATFORM\n"
              "       --principle TEXT --ui-test-command CMD --full-test-command CMD [options]",
        example='--config .auto-refine/config.json --app-name Notes --platform macos '
                '--principle "Keep text legible." --ui-test-command "./test-ui" --full-test-command "./test-all"',
    )
    p_cfg.add_argument("--config", required=True, help="Write JSON here (usually .auto-refine/config.json).")
    p_cfg.add_argument("--app-name", required=True, help="Set the destination display name.")
    p_cfg.add_argument("--platform", required=True, help="Name the platform and optionally its UI toolkit.")
    p_cfg.add_argument("--target-devices", default="", help="List device names or viewports, separated by commas.")
    p_cfg.add_argument("--hig-standard", default="", help="Name the applicable design standard, such as Apple HIG.")
    p_cfg.add_argument("--principle", action="append", default=[],
                       help="Required at least once. Add this invariant to design_principles. Repeat for each principle.")
    p_cfg.add_argument("--auditor-model", default=None,
                       help="Store a legacy value for compatibility. Reviewers use the highest available model tier.")
    p_cfg.add_argument("--auditor-reasoning-effort", default=None,
                       help="Store a legacy value for compatibility. Reviewers use the highest supported effort when configurable.")
    p_cfg.add_argument("--record-command", default=None,
                       help="Store a separate recording command with {{VIDEO_PATH}}. Omit when the UI test records video.")
    p_cfg.add_argument("--ui-test-command", required=True,
                       help="Store the command for one scenario. Templates may use {{SCENARIO_ID}} and {{LOG_PATH}}.")
    p_cfg.add_argument("--full-test-command", required=True, help="Store the regression command to run before each wave commit.")
    p_cfg.add_argument("--static-check-command", default=None, help="Store the optional lint or invariant check command.")
    p_cfg.add_argument("--deploy-command", default=None, help="Store the optional deployment command for wrap-up.")
    p_cfg.add_argument("--ledger-path", default=None, help="Override qa-ledger.md or the target-specific ledger path.")
    p_cfg.add_argument("--ledger-target", default=None, help="Select qa-ledger-<target>.md for parallel targets.")
    p_cfg.set_defaults(func=cmd_init_config)

    p_val = add_command(
        sub, "validate-config", "Check a project configuration without changing it.",
        f"Required fields are {', '.join(REQUIRED_CONFIG_KEYS)}. Use nonempty strings and a nonempty "
        "array of strings for design_principles. Optional target_devices is an array of device names. "
        f"Optional strings are {', '.join(OPTIONAL_STRING_KEYS)}. Use null for unset options. "
        "See init-config --help for command templates. Print valid and errors as JSON. "
        "Exit 0 means valid, 1 means schema errors and 2 means missing or malformed JSON.",
        example="--config .auto-refine/config.json",
    )
    p_val.add_argument("--config", required=True, help="Read this existing project JSON file.")
    p_val.set_defaults(func=cmd_validate_config)

    p_init = add_command(
        sub, "init-state", "Initialize or replace controller state and mark it active.",
        "This resets the round and wave history and prints the pacing evaluation as JSON. "
        "Use bootstrap to allocate a complete new session.",
        example='--session-dir "$session_dir" --mode until --until 08:00 --tz America/Los_Angeles',
    )
    _add_state_options(p_init)
    p_init.add_argument("--config", default=None, help="Validate and link an existing project configuration.")
    _add_stop_options(p_init)
    p_init.set_defaults(func=cmd_init)

    p_start = add_command(
        sub, "start-round", "Legacy edge-only sessions. Journey progress is automatic.",
        example='--session-dir "$session_dir" --round-id r1 --wave 1 --edge-id e0',
    )
    _add_round_options(p_start)
    p_start.set_defaults(func=cmd_start_round)

    p_rec = add_command(
        sub, "record-round", "Legacy edge-only sessions. Journey milestones cannot be set manually.",
        "Retries update the same round and accumulate time. An unknown edge or a failed frame check exits 2.",
        example='--session-dir "$session_dir" --round-id r1 --wave 1 --edge-id e0 --status pass '
                '--audited-frames run-1/inbox.png --validate-audited-frames',
    )
    _add_round_options(p_rec)
    p_rec.add_argument("--defect-ids", default="", help="List linked defect IDs, separated by commas.")
    p_rec.add_argument("--status", required=True, choices=["pass", "fail", "deferred"],
                       help="Record the outcome. Only passing rounds count toward the target.")
    p_rec.add_argument("--duration-sec", type=float, default=None, help="Override elapsed seconds since start-round.")
    p_rec.add_argument("--audited-frames", default="", help="List inspected image paths, separated by commas.")
    p_rec.add_argument("--validate-audited-frames", action="store_true",
                       help="Check each frame exists relative to the session or current directory before saving.")
    p_rec.add_argument("--notes", default="", help="Record findings and verification notes.")
    p_rec.set_defaults(func=cmd_record_round)

    p_wave = add_command(
        sub, "record-wave", "Save a wave checkpoint and print the updated JSON pacing evaluation.",
        "Record an existing commit. Reusing the wave number replaces its checkpoint.",
        example='--session-dir "$session_dir" --wave 1 --commit "$commit" --rounds r1',
    )
    _add_state_options(p_wave)
    p_wave.add_argument("--wave", type=int, required=True, help="Identify the completed wave by number.")
    p_wave.add_argument("--commit", required=True, help="Supply the verified Git commit ID.")
    p_wave.add_argument("--rounds", default="", help="List round IDs in this wave, separated by commas.")
    p_wave.add_argument("--notes", default="", help="Record regression results or other checkpoint notes.")
    p_wave.set_defaults(func=cmd_record_wave)

    p_chk = add_command(
        sub, "check", "Decide whether another round or wave fits the stop policy.",
        "Read action and recommended_wave_size in the JSON evaluation. Exit 0 means continue. "
        "Exit 10 means wrap_up even if work remains.",
        example='--session-dir "$session_dir" --for-wave',
    )
    _add_state_options(p_chk)
    p_chk.add_argument("--for-wave", action="store_true", help="Evaluate a whole wave instead of a single round.")
    p_chk.add_argument("--stale-after", type=int, help="Release claims inactive for this many seconds only after "
                       "confirming those writers have stopped. Omit to keep live claims.")
    p_chk.set_defaults(func=cmd_check)

    p_st = add_command(
        sub, "status", "Print the JSON evaluation, project config, waves and rounds.",
        "Use this to resume a session. Check the action in evaluation for the stop decision.",
        example='--session-dir "$session_dir"',
    )
    _add_state_options(p_st)
    p_st.set_defaults(func=cmd_status)

    p_boot = add_command(
        sub, "bootstrap", "Create an active session, its brief, map, defect ledger and first run.",
        "Lock local source files and compare the destination with its baseline. Save session_dir and run_dir from the JSON "
        "result and review incremental_scope and evaluation before starting.",
        example='--task sync --product Notes --platform macos --mode rounds --rounds 5 '
                '--source-path prototype.html --instruction "Build the app from my prototype."',
    )
    p_boot.add_argument("--config", default=".auto-refine/config.json", help="Load project settings (default: %(default)s).")
    p_boot.add_argument("--allow-pending-config", action="store_true",
                        help="Start without a config if --product and --platform are explicit. Run init-config before rounds.")
    p_boot.add_argument("--runs-root", default=".auto-refine/runs", help="Create the session under this directory (default: %(default)s).")
    p_boot.add_argument("--task", required=True, help="Use this task name in the session ID.")
    p_boot.add_argument("--product", default="", help="Set the destination name, overriding app_name in the project config.")
    p_boot.add_argument("--target", default="", help="Name the build target for its baseline. Defaults to the destination name.")
    p_boot.add_argument("--project-path", default=None, help="Set the destination project root. Defaults to the current directory.")
    p_boot.add_argument("--platform", default="", help="Override the destination platform from the project config.")
    p_boot.add_argument("--device", default="", help="Override the first configured device for run-1.")
    _add_stop_options(p_boot)
    p_boot.add_argument("--source-path", action="append", default=[],
                        help="Specify a source file or directory to lock. Repeat for multiple paths. Omit to use the destination as its own source.")
    p_boot.add_argument("--source-kind", default=None, help="Set the source kind to prototype (default with paths) or product (an app, default without paths).")
    p_boot.add_argument("--instruction", action="append", default=[], help=_INSTRUCTION_HELP)
    p_boot.add_argument("--target-version", default=None, help="Record the destination OS version for guidelines and comparisons.")
    p_boot.add_argument("--now", default=None, help="Override the current time with HH:MM or an ISO 8601 timestamp.")
    p_boot.set_defaults(func=cmd_bootstrap_session)

    p_ext = add_command(
        sub, "extend", "Update an active stop policy without losing recorded rounds.",
        "Supply --until, --hours, --add-rounds or --mode. Adding a second boundary selects hybrid by default. "
        "Print the revised JSON evaluation and mode transition.",
        example='--session-dir "$session_dir" --hours 2 --add-rounds 5',
    )
    _add_state_options(p_ext)
    p_ext.add_argument("--until", default=None, help="Set a nondecreasing deadline as HH:MM or ISO 8601. Overrides --hours.")
    p_ext.add_argument("--hours", type=float, default=None, help="Add positive hours to the later of now and the current deadline.")
    p_ext.add_argument("--add-rounds", type=int, default=None, help="Add a positive count to the greater of the target and passed rounds.")
    p_ext.add_argument("--mode", choices=["rounds", "until", "hybrid"], default=None,
                       help="Select the active boundaries. A single-boundary mode removes the other target.")
    p_ext.add_argument("--buffer-minutes", type=int, default=None, help="Override the wrap-up reserve when extending the deadline (minimum 0).")
    p_ext.set_defaults(func=cmd_extend)

    return parser


def _resolve_brief_path(args: argparse.Namespace) -> str:
    if getattr(args, "brief", None):
        return os.path.abspath(args.brief)
    return os.path.abspath(os.path.join(args.session_dir, "brief.json"))


def _brief_cmd_init(args: argparse.Namespace) -> int:
    brief_path = _resolve_brief_path(args)
    instructions = list(args.instruction or [])
    for inst_file in args.instruction_file or []:
        with open(inst_file, "r", encoding="utf-8") as fh:
            instructions.append(fh.read())
    named_refs: list[dict[str, Any]] | None = None
    if args.named_references_json:
        raw = args.named_references_json.strip()
        if os.path.isfile(raw):
            with open(raw, "r", encoding="utf-8") as fh:
                named_refs = json.load(fh)
        else:
            named_refs = json.loads(raw)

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


def _brief_cmd_lock_source(args: argparse.Namespace) -> int:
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
        raise ValueError("--source-path is required (or pass --self-reference to use the destination as the source).")

    lock_targets = src_paths
    explicit_urls: list[str] = []
    if not self_ref:
        explicit_urls = [str(p) for p in src_paths if str(p).startswith(("http://", "https://"))]
        local_paths = [p for p in src_paths if not str(p).startswith(("http://", "https://"))]
        if not local_paths:
            raise ValueError("No local --source-path to lock (only remote URLs provided).")
        lock_targets = local_paths

    kind = args.kind or ((brief or {}).get("source") or {}).get("kind") or ("product" if self_ref else "prototype")
    meta = SourceLocker(session_dir).lock_and_update_brief(
        lock_targets,
        brief_path=brief_path,
        kind=str(kind),
        self_reference=self_ref,
        git_commit=args.git_commit,
        force=args.force,
        extra_remote_urls=explicit_urls,
    )
    write_session_manifest(session_dir)
    print(json.dumps(meta, indent=2))
    return 0


def _brief_cmd_save_guideline(args: argparse.Namespace) -> int:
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
            SessionBrief(brief_path).attach_guideline(entry)
    print(json.dumps(entry, indent=2))
    return 0


def _brief_cmd_check_capabilities(args: argparse.Namespace) -> int:
    brief_path = _resolve_brief_path(args)
    if not os.path.isfile(brief_path):
        raise FileNotFoundError(f"brief.json not found at {brief_path}")
    store = SessionBrief(brief_path)
    with locked_file(brief_path):
        brief = load_json(brief_path)
        expected_sig = SessionBrief._capability_input_signature(brief)
    ws = args.workspace_dir or (brief.get("destination") or {}).get("project_path") or os.getcwd()
    res = check_session_capabilities(
        brief,
        workspace_dir=str(ws),
        skip_live_doctor=args.skip_live_doctor,
        source_driver=args.source_driver,
        destination_driver=args.destination_driver,
    )
    updated_brief = store.merge_capabilities(expected_sig, res)
    merged_caps = updated_brief.get("capabilities") if isinstance(updated_brief.get("capabilities"), dict) else {}
    superseded_by_authoritative = (
        bool(res.get("preliminary", False))
        and bool(merged_caps)
        and not bool(merged_caps.get("preliminary", False))
    )
    if SessionBrief._capability_input_signature(updated_brief) != expected_sig or superseded_by_authoritative:
        stale_payload = {
            **res,
            "stale": True,
            "error": (
                "Preliminary capability probe was superseded by an authoritative verified check."
                if superseded_by_authoritative
                else "brief.json changed while capability check was running; re-run check-capabilities."
            ),
        }
        print(json.dumps(stale_payload, indent=2), file=sys.stderr)
        return 2
    print(json.dumps(res, indent=2))
    return 0 if res["ready"] else 2


def _brief_cmd_show(args: argparse.Namespace) -> int:
    brief_path = _resolve_brief_path(args)
    if not os.path.isfile(brief_path):
        raise FileNotFoundError(f"brief.json not found at {brief_path}")
    print(json.dumps(load_json(brief_path), indent=2))
    return 0


def _brief_cmd_refresh_manifest(args: argparse.Namespace) -> int:
    payload = write_session_manifest(args.session_dir, baseline_ref=args.baseline_ref)
    print(json.dumps(payload, indent=2))
    return 0


def _brief_cmd_diff_baseline(args: argparse.Namespace) -> int:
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


def _brief_cmd_bank_baseline(args: argparse.Namespace) -> int:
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


def _brief_cmd_record_divergence(args: argparse.Namespace) -> int:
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


def _brief_cmd_list_divergences(args: argparse.Namespace) -> int:
    data = load_json(args.baseline) if os.path.isfile(args.baseline) else {}
    divs = [d for d in (data.get("divergences") or []) if isinstance(d, dict)]
    print(json.dumps({"baseline_path": os.path.abspath(args.baseline), "count": len(divs), "divergences": divs}, indent=2))
    return 0


def _add_brief_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session-dir", default=".", help="Locate brief.json in this directory (default: current directory).")
    parser.add_argument("--brief", default=None, help="Use this brief.json path instead of --session-dir.")


def _add_brief_subcommands(sub: argparse._SubParsersAction) -> None:
    p_init = add_command(
        sub, "init-brief", "Create or update the session brief and refresh its manifest.",
        "Print the merged brief as JSON. Changing the source selection can invalidate an existing lock. "
        "Run lock-source before inspecting a changed source.",
        example='--session-dir "$session_dir" --source-kind prototype --source-path prototype.html '
                '--instruction "Build the app from my prototype."',
    )
    _add_brief_options(p_init)
    p_init.add_argument("--source-kind", choices=list(VALID_SOURCE_KINDS), default=None,
                        help="Set the source kind. New briefs infer prototype with paths and product without paths.")
    p_init.add_argument("--source-path", action="append", default=[],
                        help="Replace the source selection. Repeat for multiple files or directories.")
    p_init.add_argument("--self-reference", action="store_true", default=None, help="Use the destination as the source for behavior discovery.")
    p_init.add_argument("--instruction", action="append", default=[], help=_INSTRUCTION_HELP)
    p_init.add_argument("--instruction-file", action="append", default=[],
                        help="Append the complete text of a UTF-8 file. Repeat for multiple files.")
    p_init.add_argument("--destination-name", default=None, help="Name the destination to build, sync or refine.")
    p_init.add_argument("--project-path", default=None, help="Set the destination project root.")
    p_init.add_argument("--destination-target", default=None, help="Identify the build target for baseline comparisons.")
    p_init.add_argument("--destination-platform", default=None, help="Name the destination platform, such as macos.")
    p_init.add_argument("--destination-version", default=None, help="Record the OS version used for guideline matching.")
    p_init.add_argument("--named-references-json", default=None,
                        help="Merge a JSON array or file by name. Entries may include notes and images with path and source_url.")
    p_init.set_defaults(func=_brief_cmd_init)

    p_lock = add_command(
        sub, "lock-source", "Lock the source selection and print its JSON metadata.",
        "Store the local files under source/snapshots/<sha16>/ and update source/lock_manifest.json "
        "and the existing brief. Use locked_path and entry_path for subsequent capture.",
        example='--session-dir "$session_dir" --source-path prototype.html',
    )
    p_lock.add_argument("--session-dir", required=True, help="Select the session containing source/ and brief.json.")
    p_lock.add_argument("--source-path", action="append", default=[],
                        help="Override the brief's paths. Repeat for more inputs. Snapshots require at least one local path.")
    p_lock.add_argument("--kind", choices=list(VALID_SOURCE_KINDS), default=None, help="Override the source kind from the brief.")
    p_lock.add_argument("--self-reference", action="store_true",
                        help="Track the destination in place as the source without copying it.")
    p_lock.add_argument("--git-commit", default=None, help="Record this Git revision as source provenance.")
    p_lock.add_argument("--force", action="store_true", help="Allow replacement of a lock whose content digest differs.")
    p_lock.set_defaults(func=_brief_cmd_lock_source)

    p_guide = add_command(
        sub, "save-guideline", "Cache the supplied vendor guideline text and print its JSON index entry.",
        "Provide --content or --content-file. Supply the vendor page URL and fetch the page separately.",
        example='--session-dir "$session_dir" --platform macos --version 15 --title "Layout" '
                '--url "$vendor_url" --content-file layout.md',
    )
    p_guide.add_argument("--guidelines-root", default=".auto-refine/guidelines", help="Store versioned Markdown here (default: %(default)s).")
    p_guide.add_argument("--session-dir", default=None, help="Attach the entry to an existing brief in this session.")
    p_guide.add_argument("--platform", required=True, help="Use the platform from the brief.")
    p_guide.add_argument("--version", default="current", help="Identify the target OS version (default: %(default)s).")
    p_guide.add_argument("--title", required=True, help="Supply the vendor page title.")
    p_guide.add_argument("--url", required=True, help="Supply the official HTTP or HTTPS guideline URL.")
    p_guide.add_argument("--slug", default="", help="Override the filename stem derived from the title.")
    p_guide.add_argument("--content", default=None, help="Pass the page text inline.")
    p_guide.add_argument("--content-file", default=None, help="Read UTF-8 text from this file. Overrides --content.")
    p_guide.set_defaults(func=_brief_cmd_save_guideline)

    p_cap = add_command(
        sub, "check-capabilities", "Check the source and destination execution environments.",
        "Save capabilities in the brief and print JSON. Web checks verify browser launch and leave recorder "
        "selection to ui-capture. Exit 2 means a capability is unavailable, the brief "
        "changed during the check or a live result superseded this check. Require verified=true before capture.",
        example='--session-dir "$session_dir" --workspace-dir "$PWD"',
    )
    _add_brief_options(p_cap)
    p_cap.add_argument("--workspace-dir", default=None, help="Resolve tools here. Defaults to the project path or current directory.")
    p_cap.add_argument("--source-driver", default=None, help="Override source driver selection with web, macos, ios or ipados.")
    p_cap.add_argument("--destination-driver", default=None, help="Override destination driver selection with web, macos, ios or ipados.")
    p_cap.add_argument("--skip-live-doctor", action="store_true",
                       help="Run a preliminary check only (verified=false). Repeat without this flag on the execution host.")
    p_cap.set_defaults(func=_brief_cmd_check_capabilities)

    p_show = add_command(
        sub, "show-brief", "Print the current session brief as JSON.",
        "The output includes the user's verbatim instructions.", example='--session-dir "$session_dir"',
    )
    _add_brief_options(p_show)
    p_show.set_defaults(func=_brief_cmd_show)

    p_man = add_command(
        sub, "refresh-manifest", "Rebuild manifest.json from session artifacts and print the JSON index.",
        example='--session-dir "$session_dir"',
    )
    p_man.add_argument("--session-dir", required=True, help="Scan this session's artifacts and run-N directories.")
    p_man.add_argument("--baseline-ref", default=None, help="Record the path to the corresponding project baseline.")
    p_man.set_defaults(func=_brief_cmd_refresh_manifest)

    baseline_help = "Override the baseline path derived from the destination project, target and platform."
    p_diff = add_command(
        sub, "diff-baseline", "Compare current source and destination paths with a saved baseline.",
        "Print the incremental scope as JSON, including pending work from earlier sessions.",
        example='--session-dir "$session_dir"',
    )
    _add_brief_options(p_diff)
    p_diff.add_argument("--baseline", default=None, help=baseline_help)
    p_diff.set_defaults(func=_brief_cmd_diff_baseline)

    p_bank = add_command(
        sub, "bank-baseline", "Save a target baseline and print its path and contents as JSON.",
        "Check source provenance and refresh the session manifest. Commit the resulting baseline in the destination repository.",
        example='--session-dir "$session_dir" --watch-paths Sources,Resources',
    )
    _add_brief_options(p_bank)
    p_bank.add_argument("--baseline", default=None, help=baseline_help)
    p_bank.add_argument("--watch-paths", default=None, help="List repository-relative paths for future comparisons, separated by commas.")
    p_bank.add_argument("--incomplete", action="store_true", help="Mark the baseline incomplete and preserve pending_items for the next session.")
    p_bank.set_defaults(func=_brief_cmd_bank_baseline)

    p_div = add_command(
        sub, "record-divergence", "Preserve an intentional change unique to the destination in the baseline.",
        "Print the saved entry as JSON. Reusing its ID updates that entry.",
        example='--baseline "$baseline" --divergence-id focus --summary "Show a focus ring during keyboard navigation."',
    )
    p_div.add_argument("--baseline", required=True, help="Create or update this target baseline JSON file.")
    p_div.add_argument("--divergence-id", required=True, help="Assign a stable identifier to this difference.")
    p_div.add_argument("--summary", required=True, help="Describe the visible change in the destination in plain language.")
    p_div.add_argument("--rationale", default="", help="Explain why future syncs from the source should preserve it.")
    p_div.add_argument("--backport-suggestion", default="", help="Describe the corresponding improvement for the source.")
    p_div.add_argument("--edge-id", default="", help="Link the affected exploration map transition.")
    p_div.add_argument("--defect-id", default="", help="Link the associated defect.")
    p_div.add_argument("--changed-files", default="", help="List modified file paths, separated by commas.")
    p_div.set_defaults(func=_brief_cmd_record_divergence)

    p_ldiv = add_command(
        sub, "list-divergences", "Print the JSON count and list of intentional differences between source and destination.",
        "A missing baseline gives an empty list.", example='--baseline "$baseline"',
    )
    p_ldiv.add_argument("--baseline", required=True, help="Read this target baseline JSON file.")
    p_ldiv.set_defaults(func=_brief_cmd_list_divergences)


def build_session_parser(*, finalize_handler: Any = None) -> argparse.ArgumentParser:
    parser = build_controller_parser()
    sub = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    _add_brief_subcommands(sub)
    if finalize_handler is not None:
        p_fin = add_command(
            sub, "finalize", "Close the session, publish its report and update the target baseline.",
            "Print completion_status, report paths and server URLs as JSON. Check for incomplete even on exit 0. "
            "Invalid map data exits 2.",
            example='--session-dir "$session_dir" --no-serve',
        )
        _add_state_options(p_fin)
        p_fin.add_argument("--no-serve", action="store_true", help="Skip starting or reusing the HTTP report hub.")
        p_fin.add_argument("--host", default="0.0.0.0", help="Bind a new hub to this address (default: %(default)s, all interfaces).")
        p_fin.add_argument("--port", type=int, default=None, help="Bind a new hub to this port. Defaults to a project-specific port.")
        p_fin.set_defaults(func=finalize_handler)
    return parser


def cli_main(argv: list[str] | None = None, *, finalize_handler: Any = None) -> int:
    args = build_session_parser(finalize_handler=finalize_handler).parse_args(argv)
    try:
        return args.func(args)
    except SessionIntegrityError as exc:
        print(json.dumps({"valid": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 2
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(f"Error: {exc.code}", file=sys.stderr)
            return 2
        raise
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
