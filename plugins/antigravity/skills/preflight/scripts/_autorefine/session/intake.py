"""Session brief, guidelines, manifest index, source locking, capability checks, and per-target baselines (Layer 3)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Iterator
from urllib.parse import unquote, urlparse, urlsplit

from _autorefine.common import (
    assert_within_real_root, compute_tree_manifest, ensure_auto_refine_gitignore,
    load_json, locked_file, nearest_existing_dir, save_json, sha256_bytes, sha256_file, slugify, utc_now_iso,
)
from _autorefine.ledger import summarize_behaviors, summarize_defects

BRIEF_SCHEMA_VERSION = 2
MANIFEST_SCHEMA_VERSION = 1
BASELINE_SCHEMA_VERSION = 1
VALID_SOURCE_KINDS = ("prototype", "product")
SCRIPTS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
UNSUPPORTED_OS_TOKENS = ("android", "windows", "win32", "winui", "linux", "gtk", "flutter", "electron")
WEB_EXTENSIONS = (".html", ".htm", ".xhtml", ".svg")
_EXCLUDED_DIRS = frozenset({".git", ".auto-refine", "node_modules", "__pycache__"})
_ENTRY_HTML_NAMES = frozenset({"index.html", "prototype.html", "wireframe.html"})
_LOCK_KEYS = ("locked_path", "entry_path", "sha256", "locked_at")
_RUN_DIR_RE = re.compile(r"^run-([1-9][0-9]*)$")
_MANIFEST_ARTIFACTS = (
    ("brief", "brief.json"), ("state", "state.json"), ("source_lock", "source/lock_manifest.json"),
    ("environment", "source/environment.json"), ("data_schema", "source/data_schema.json"),
    ("data_flow", "source/data_flow.json"), ("behaviors", "behaviors.json"),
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
    ) -> dict[str, Any]:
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

        for lock_key in _LOCK_KEYS:
            if lock_key in prev_source:
                source[lock_key] = prev_source[lock_key]
        return source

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
        """Create or incrementally update `<session_dir>/brief.json` with Prototype / Product schemas."""
        now = utc_now_iso()
        existing = _load_optional_json(self.brief_path)
        prev_source = dict(existing.get("source") or {})
        prev_source_sig = (prev_source.get("kind"), tuple(prev_source.get("paths") or []), prev_source.get("self_reference"))

        source = self._resolve_source(
            prev_source, source_kind=source_kind, source_paths=source_paths, self_reference=self_reference,
        )
        new_source_sig = (source.get("kind"), tuple(source.get("paths") or []), source.get("self_reference"))
        source_changed = bool(existing and prev_source_sig != new_source_sig)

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

        brief: dict[str, Any] = {
            "schema_version": BRIEF_SCHEMA_VERSION, "created_at": existing.get("created_at") or now,
            "updated_at": now, "source": source, "instructions": inst_list, "named_references": refs,
            "destination": destination, "guidelines": guidelines_list,
            "capabilities": None if (target_changed or source_changed) else existing.get("capabilities"),
        }
        save_json(self.brief_path, brief)
        return brief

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

        payload: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION, "session_id": os.path.basename(session_abs),
            "updated_at": utc_now_iso(),
            "baseline_ref": baseline_ref if baseline_ref is not None else prev.get("baseline_ref"),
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
    def _stage_file_and_assets(cls, src_abs: str, rel: str, base_anchor: str, tmp_snap: str) -> None:
        assert_within_real_root(os.path.realpath(base_anchor), src_abs)
        dst = os.path.join(tmp_snap, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src_abs, dst)
        if src_abs.lower().endswith((".html", ".htm")):
            for rel_asset, abs_asset in cls.discover_local_html_assets(src_abs, allowed_root=base_anchor):
                dst_asset = os.path.join(tmp_snap, rel_asset)
                os.makedirs(os.path.dirname(dst_asset), exist_ok=True)
                shutil.copy2(abs_asset, dst_asset)

    @classmethod
    def _check_existing_lock(cls, existing: dict[str, Any] | None, digest: str, force: bool, msg: str) -> bool:
        if existing and not force:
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

    def _stage_paths_into(self, abs_paths: list[str], tmp_snap: str) -> str | None:
        if len(abs_paths) == 1 and os.path.isdir(abs_paths[0]):
            return self._copy_directory_into(abs_paths[0], tmp_snap)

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
                self._stage_file_and_assets(src_abs, rel, base_anchor, tmp_snap)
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
                if sub_entry and entry_rel is None:
                    entry_rel = f"{sub_rel}/{sub_entry}" if sub_rel != "." else sub_entry
        return entry_rel

    @classmethod
    def _is_snapshot_intact(cls, lock_meta: dict[str, Any], expected_sha: str) -> bool:
        locked_path = str(lock_meta.get("locked_path") or "").strip()
        entry_path = str(lock_meta.get("entry_path") or "").strip()
        if not locked_path or not os.path.isdir(locked_path):
            return False
        if entry_path and not os.path.exists(entry_path):
            return False
        try:
            actual_sha = compute_tree_manifest(locked_path, include_build_dirs=True)["sha256"]
        except (OSError, FileNotFoundError):
            return False
        return actual_sha == expected_sha

    def _publish_versioned_snapshot(
        self, tmp_snap: str, snapshot_dir: str, lock_meta: dict[str, Any], previous_locked_path: str | None
    ) -> str:
        """Publish an immutable snapshot directory and atomically commit `lock_manifest.json`."""
        os.makedirs(self.snapshots_dir, exist_ok=True)
        existing_backup: str | None = None
        placed_new = False

        if os.path.exists(snapshot_dir):
            existing_backup = tempfile.mkdtemp(prefix=".snapshot_old_", dir=self.snapshots_dir)
            os.rmdir(existing_backup)
            os.replace(snapshot_dir, existing_backup)

        try:
            os.replace(tmp_snap, snapshot_dir)
            placed_new = True
            save_json(self.manifest_path, lock_meta)
        except BaseException:
            if placed_new and os.path.exists(snapshot_dir):
                shutil.rmtree(snapshot_dir, ignore_errors=True)
            if existing_backup and os.path.exists(existing_backup):
                os.replace(existing_backup, snapshot_dir)
                existing_backup = None
            raise

        if existing_backup and os.path.exists(existing_backup):
            shutil.rmtree(existing_backup, ignore_errors=True)
        if previous_locked_path and os.path.abspath(previous_locked_path) != os.path.abspath(snapshot_dir):
            real_lock_dir = os.path.realpath(self.lock_dir)
            try:
                prev_real = assert_within_real_root(real_lock_dir, previous_locked_path)
            except ValueError:
                prev_real = ""
            if prev_real and os.path.isdir(prev_real) and prev_real != real_lock_dir:
                shutil.rmtree(prev_real, ignore_errors=True)
        return snapshot_dir

    def lock(
        self, source_path: str | list[str], kind: str = "prototype", self_reference: bool = False,
        git_commit: str | None = None, force: bool = False,
    ) -> dict[str, Any]:
        """Copy and lock one or more source paths into `<session_dir>/source/snapshots/<sha16>` without symlinks."""
        if kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"Unsupported source kind '{kind}'; expected one of {VALID_SOURCE_KINDS}")

        raw_list = [source_path] if isinstance(source_path, str) else source_path
        abs_paths = [os.path.abspath(p) for p in raw_list if str(p or "").strip()]
        if not abs_paths:
            raise ValueError("lock_source_artifact requires at least one source path.")
        for path in abs_paths:
            if not os.path.exists(path):
                raise FileNotFoundError(f"Source artifact not found: {path}")

        primary_abs = abs_paths[0]
        git_dir = primary_abs if os.path.isdir(primary_abs) else os.path.dirname(primary_abs)
        resolved_commit = git_commit or _git_out(git_dir, ["rev-parse", "HEAD"])
        now = utc_now_iso()

        with locked_file(self.manifest_path):
            existing_lock = load_json(self.manifest_path) if os.path.isfile(self.manifest_path) else None

            if self_reference:
                return self._lock_self_reference(
                    abs_paths=abs_paths, primary_abs=primary_abs, git_dir=git_dir, kind=kind,
                    git_commit=git_commit, resolved_commit=resolved_commit,
                    existing_lock=existing_lock, force=force, now=now,
                )

            os.makedirs(self.lock_dir, exist_ok=True)
            tmp_snap = tempfile.mkdtemp(prefix=".snapshot_stage_", dir=self.lock_dir)
            try:
                entry_rel = self._stage_paths_into(abs_paths, tmp_snap)
                tree = compute_tree_manifest(tmp_snap, include_build_dirs=True)
                digest = str(tree["sha256"])
                is_identical = self._check_existing_lock(
                    existing_lock, digest, force,
                    "Session already has a locked source artifact with a different SHA-256; pass --force.",
                )
                if is_identical and existing_lock is not None and self._is_snapshot_intact(existing_lock, digest):
                    shutil.rmtree(tmp_snap, ignore_errors=True)
                    return existing_lock

                snapshot_dir = os.path.join(self.snapshots_dir, digest[:16])
                lock_meta: dict[str, Any] = {
                    "kind": kind, "self_reference": False, "paths": abs_paths, "locked_path": snapshot_dir,
                    "entry_path": os.path.join(snapshot_dir, entry_rel) if entry_rel else snapshot_dir,
                    "entry_rel": entry_rel, "git_commit": resolved_commit, "sha256": digest,
                    "file_count": tree["file_count"], "files": tree["files"], "locked_at": now,
                }
                prev_path = str(existing_lock.get("locked_path") or "") if isinstance(existing_lock, dict) else None
                self._publish_versioned_snapshot(tmp_snap, snapshot_dir, lock_meta, prev_path)
                return lock_meta
            except BaseException:
                if os.path.exists(tmp_snap):
                    shutil.rmtree(tmp_snap, ignore_errors=True)
                raise

    def lock_and_update_brief(
        self, source_path: str | list[str], *, brief_path: str | None = None, kind: str = "prototype",
        self_reference: bool = False, git_commit: str | None = None, force: bool = False,
    ) -> dict[str, Any]:
        """Atomically lock source artifacts and synchronize `brief.json` under the source-lock mutex."""
        target_brief = os.path.abspath(brief_path or os.path.join(self.session_dir, "brief.json"))
        with locked_file(self.manifest_path):
            meta = self.lock(
                source_path, kind=kind, self_reference=self_reference, git_commit=git_commit, force=force,
            )
            if os.path.isfile(target_brief):
                with locked_file(target_brief):
                    brief = load_json(target_brief)
                    source_obj = brief.setdefault("source", {})
                    source_obj.update(
                        {
                            "kind": meta["kind"],
                            "locked_path": meta["locked_path"],
                            "entry_path": meta["entry_path"],
                            "sha256": meta["sha256"],
                            "locked_at": meta["locked_at"],
                        }
                    )
                    if not self_reference:
                        source_obj["paths"] = meta["paths"]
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
        node_bin = shutil.which("node")
        if not node_bin:
            return cls._cap_result("web", "playwright", "html_capture.mjs", ready=False, reason="Node.js ('node') is not installed on PATH.")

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
            return cls._cap_result("web", "playwright", "html_capture.mjs", ready=True, verified=not skip_live_doctor, node=node_bin)

        if proc.returncode == 3:
            reason = f"Playwright browser launch check failed: {(proc.stderr or '').strip()}"
        else:
            reason = (
                f"Playwright is not installed or resolvable from '{cwd}'. "
                "Install Playwright (e.g. 'npm install -D playwright') or set NODE_PATH before starting."
            )
        return cls._cap_result("web", "playwright", "html_capture.mjs", ready=False, reason=reason)

    @classmethod
    def _probe_platform(
        cls, family: str, platform_label: str, workspace_dir: str | None = None, skip_live_doctor: bool = False,
    ) -> dict[str, Any]:
        if family == "web":
            return cls._probe_playwright(workspace_dir, skip_live_doctor=skip_live_doctor)

        has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        has_cua = bool(shutil.which("cua-driver")) or any(os.path.isdir(os.path.expanduser(p)) for p in _CUA_PLUGIN_DIRS)

        if family in ("ios", "ipados"):
            driver, recorder = "ios-simulator", "record_ios_probe.py"
            checks = (("xcrun", bool(shutil.which("xcrun"))), ("ffmpeg/ffprobe", has_ffmpeg))
            missing_label, doctor_args = "iOS/iPadOS capture tools", ["doctor", "--platform", family]
            doctor_fail = "iOS/iPadOS capture preflight exited {code}."
        elif family == "macos":
            driver, recorder = "cua-driver", "record_macos_probe.py"
            checks = (("ffmpeg/ffprobe", has_ffmpeg), ("cua-driver", has_cua or skip_live_doctor))
            missing_label, doctor_args = "macOS capture/input tools", ["doctor"]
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
    """Manages committed per-target baselines, incremental scope diffs, and product divergences."""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)

    @classmethod
    def resolve_path(cls, project_path: str, target: str, platform: str) -> str:
        """Return `<project_path>/.auto-refine/baselines/<slug(target)>-<slug(platform)>.json`."""
        filename = f"{slugify(target or 'app', 'app')}-{slugify(platform or 'default', 'default')}.json"
        return os.path.abspath(os.path.join(project_path, ".auto-refine", "baselines", filename))

    @classmethod
    def collect_source_vcs_snapshot(cls, source_paths: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """Cluster source paths by Git repository root, returning `(repos, standalone_files)`."""
        by_repo: dict[str, dict[str, Any]] = {}
        standalone: list[dict[str, str]] = []

        for raw in source_paths:
            if str(raw).startswith(("http://", "https://")):
                standalone.append({"path": str(raw), "sha256": ""})
                continue
            abs_path = os.path.abspath(raw)
            if not os.path.exists(abs_path):
                continue

            probe_dir = abs_path if os.path.isdir(abs_path) else os.path.dirname(abs_path)
            repo_root = _git_out(probe_dir, ["rev-parse", "--show-toplevel"])
            commit = _git_out(repo_root, ["rev-parse", "HEAD"]) if repo_root else None

            if repo_root and commit:
                repo_real = os.path.realpath(repo_root)
                real_src = os.path.realpath(abs_path)
                rel_path = os.path.relpath(real_src, repo_real).replace(os.sep, "/")
                entry = by_repo.setdefault(repo_real, {
                    "root": repo_real, "remote": _git_out(repo_real, ["remote", "get-url", "origin"]) or "",
                    "commit": commit, "dirty": False, "paths": [], "files": {},
                })
                if rel_path not in entry["paths"]:
                    entry["paths"].append(rel_path)
                    if (_git_out(repo_real, ["status", "--porcelain", "--", rel_path]) or "").strip():
                        entry["dirty"] = True
                entry["files"].update(_hash_files_under(real_src, repo_real))
            elif os.path.isfile(abs_path):
                standalone.append({"path": abs_path, "sha256": sha256_file(abs_path)})
            else:
                for rel, digest in sorted(_hash_files_under(abs_path, abs_path).items()):
                    standalone.append({"path": os.path.join(abs_path, rel), "sha256": digest})

        repos = [by_repo[key] for key in sorted(by_repo)]
        for repo in repos:
            repo["paths"].sort()
        return repos, standalone

    def compute_incremental_scope(self, brief: dict[str, Any]) -> dict[str, Any]:
        """Compare current source and destination state against committed baseline via path-scoped `git diff`."""
        if not os.path.isfile(self.path):
            return {
                "has_baseline": False, "baseline_path": self.path, "full_build_required": True,
                "source_changed": True, "destination_changed": False, "os_version_changed": False,
                "changed_source_files": [], "changed_destination_files": [], "pending_items": [], "divergences": [],
            }

        baseline = load_json(self.path)
        src_base = baseline.get("source") or {}
        dest_base = baseline.get("destination") or {}
        curr_dest = brief.get("destination") or {}

        changed_source: list[str] = []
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
            "has_baseline": True, "baseline_path": self.path, "full_build_required": False,
            "source_changed": bool(changed_source), "destination_changed": bool(changed_dest),
            "os_version_changed": bool(prev_ver and curr_ver and prev_ver != curr_ver),
            "changed_source_files": sorted(set(changed_source)), "changed_destination_files": sorted(set(changed_dest)),
            "pending_items": [p for p in (baseline.get("pending_items") or []) if isinstance(p, dict)],
            "divergences": [d for d in (baseline.get("divergences") or []) if isinstance(d, dict)],
        }

    def bank(
        self, session_dir: str, brief: dict[str, Any], *, completed: bool,
        watch_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Write or update this baseline file (`self.path`) from the current session."""
        session_abs = os.path.abspath(session_dir)
        dest = brief.get("destination") or {}
        source = brief.get("source") or {}
        project_path = str(dest.get("project_path") or os.getcwd())
        target = str(dest.get("target") or dest.get("name") or "app")
        platform = str(dest.get("platform") or "default")
        prev = _load_optional_json(self.path)

        src_paths = [str(p) for p in (source.get("paths") or []) if str(p).strip()]
        repos, standalone = ([], []) if source.get("self_reference") else self.collect_source_vcs_snapshot(src_paths)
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
            beh_path = os.path.join(session_abs, "behaviors.json")
            if os.path.isfile(beh_path):
                missing = (summarize_behaviors(beh_path) or {}).get("missing_behaviors") or []
                pending_items.extend({"kind": "behavior", **item} for item in missing)
            def_path = os.path.join(session_abs, "defects.json")
            if os.path.isfile(def_path):
                open_defects = summarize_defects(def_path).get("open_defects") or []
                pending_items.extend({"kind": "defect", **item} for item in open_defects)

        if source.get("self_reference"):
            source_payload: dict[str, Any] = {"kind": "product", "self_reference": True}
        else:
            source_payload = {"kind": str(source.get("kind") or "prototype"), "repos": repos, "standalone_files": standalone}

        dest_payload: dict[str, Any] = {
            "kind": "product", "name": str(dest.get("name") or target), "target": target,
            "platform": platform, "commit": dest_commit, "watch_paths": resolved_watch,
        }
        if dest.get("version"):
            dest_payload["version"] = str(dest["version"])

        payload: dict[str, Any] = {
            "schema_version": BASELINE_SCHEMA_VERSION, "updated_at": utc_now_iso(),
            "source": source_payload, "destination": dest_payload,
            "completed": bool(completed), "pending_items": pending_items,
            "divergences": list(prev.get("divergences") or []),
        }
        _save_baseline_json(self.path, payload)
        return {"baseline_path": self.path, **payload}

    def record_divergence(
        self, *, divergence_id: str, summary: str, rationale: str = "", backport_suggestion: str = "",
        edge_id: str = "", defect_id: str = "", changed_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """Record or update a product-only divergence in a committed per-target baseline file."""
        if not summary.strip():
            raise ValueError("Divergence --summary must be non-empty.")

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
