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

BRIEF_SCHEMA_VERSION, MANIFEST_SCHEMA_VERSION, BASELINE_SCHEMA_VERSION = 2, 1, 1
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
    "macos": "macos", "cua-driver": "macos", "cua": "macos", "ipados": "ipados", "ipad": "ipados",
    "ios": "ios", "iphone": "ios", "ios-simulator": "ios", "simulator": "ios", "xcuitest": "ios",
}
HTML_ATTR_RE = re.compile(r"""\b(srcset|src|href|poster)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
CSS_URL_RE = re.compile(
    r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^"')]+))\s*\)|@import\s+(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE,
)
IGNORED_SCHEME_PREFIXES = (
    "data:", "http://", "https://", "mailto:", "tel:", "javascript:", "about:", "blob:", "file://", "//",
)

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
        for d in sorted(dirnames):
            if d in _EXCLUDED_DIRS:
                continue
            full_d = os.path.join(dirpath, d)
            if strict_links:
                assert_within_real_root(real_root, full_d)
                if os.path.islink(full_d):
                    raise ValueError(f"Refusing directory symlink inside source artifact: {full_d}")
            kept.append(d)
        dirnames[:] = kept
        for fn in sorted(filenames):
            if fn == ".DS_Store" or fn.endswith(".pyc"):
                continue
            full = os.path.join(dirpath, fn)
            if strict_links:
                assert_within_real_root(real_root, full)
            if strict_links or os.path.isfile(full):
                yield full, os.path.relpath(full, root_dir)

def _normalize_paths(raw_paths: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in raw_paths or []:
        if s := str(raw or "").strip():
            norm = s if s.startswith(("http://", "https://")) else os.path.abspath(s)
            if norm not in out:
                out.append(norm)
    return out


def init_or_update_brief(
    brief_path: str, *, source_kind: str | None = None, source_paths: list[str] | None = None,
    self_reference: bool | None = None, instructions: list[str] | None = None,
    destination_name: str | None = None, project_path: str | None = None,
    destination_target: str | None = None, destination_platform: str | None = None,
    destination_version: str | None = None, named_references: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create or incrementally update `<session_dir>/brief.json` with Prototype / Product schemas."""
    now, existing = utc_now_iso(), _load_optional_json(brief_path)
    prev_source = dict(existing.get("source") or {})
    prev_source_sig = (prev_source.get("kind"), tuple(prev_source.get("paths") or []), prev_source.get("self_reference"))
    resolved_paths = _normalize_paths(source_paths) if source_paths is not None else list(prev_source.get("paths") or [])

    if source_kind is not None:
        if source_kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"Invalid source_kind '{source_kind}'; expected one of {VALID_SOURCE_KINDS}")
        kind = source_kind
    else:
        kind = str(prev_source["kind"]) if prev_source.get("kind") in VALID_SOURCE_KINDS else (
            "prototype" if (resolved_paths and not self_reference) else "product"
        )

    if kind == "prototype":
        source: dict[str, Any] = {"kind": "prototype", "paths": resolved_paths}
    else:
        is_self = bool(self_reference) if self_reference is not None else (
            bool(prev_source.get("self_reference", True)) if not resolved_paths else False
        )
        source = {"kind": "product", "self_reference": is_self, **({"paths": resolved_paths} if not is_self else {})}
    for k in _LOCK_KEYS:
        if k in prev_source:
            source[k] = prev_source[k]

    inst_list = [dict(item) for item in (existing.get("instructions") or []) if isinstance(item, dict)]
    for raw_q in instructions or []:
        if str(raw_q).strip():
            inst_list.append({"sequence": len(inst_list) + 1, "quote": str(raw_q), "added_at": now})

    prev_dest = dict(existing.get("destination") or {})
    prev_dest_sig = (str(prev_dest.get("platform") or "").strip(), str(prev_dest.get("version") or "").strip())
    platform_changed = (
        destination_platform is not None and bool(prev_dest.get("platform"))
        and slugify(destination_platform, "") != slugify(str(prev_dest.get("platform") or ""), "")
    )
    resolved_platform = destination_platform.strip() if destination_platform is not None else str(prev_dest.get("platform") or "")
    resolved_version = destination_version.strip() if destination_version is not None else ("" if platform_changed else str(prev_dest.get("version") or ""))
    resolved_project = (
        os.path.abspath(project_path) if (project_path is not None and project_path.strip())
        else ("" if project_path is not None else str(prev_dest.get("project_path") or os.getcwd()))
    )
    destination: dict[str, Any] = {
        "kind": "product", "project_path": resolved_project, "platform": resolved_platform,
        "name": destination_name.strip() if destination_name is not None else str(prev_dest.get("name") or ""),
        "target": destination_target.strip() if destination_target is not None else str(prev_dest.get("target") or ""),
        **({"version": resolved_version} if resolved_version else {}),
    }

    target_changed = bool(any(prev_dest_sig) and prev_dest_sig != (resolved_platform, resolved_version))
    source_changed = bool(existing and prev_source_sig != (source.get("kind"), tuple(source.get("paths") or []), source.get("self_reference")))
    guidelines_list = [g for g in (existing.get("guidelines") or []) if isinstance(g, dict)]
    if target_changed:
        guidelines_list = [g for g in guidelines_list if guideline_matches_target(g, destination)]

    refs = list(existing.get("named_references") or [])
    if named_references:
        by_name = {str(r.get("name") or ""): r for r in refs if isinstance(r, dict)}
        for ref in named_references:
            if isinstance(ref, dict) and (name := str(ref.get("name") or "").strip()):
                by_name[name] = ref
        refs = list(by_name.values())

    brief: dict[str, Any] = {
        "schema_version": BRIEF_SCHEMA_VERSION, "created_at": existing.get("created_at") or now, "updated_at": now,
        "source": source, "instructions": inst_list, "named_references": refs, "destination": destination,
        "guidelines": guidelines_list,
        "capabilities": None if (target_changed or source_changed) else existing.get("capabilities"),
    }
    save_json(brief_path, brief)
    return brief


def guideline_matches_target(g: dict[str, Any], target: dict[str, Any]) -> bool:
    """Return True when guideline metadata matches the active `(platform, version)` tuple."""
    tp, gp = canonical_platform_token(str(target.get("platform") or "")), canonical_platform_token(str(g.get("platform") or ""))
    tv, gv = slugify(str(target.get("version") or ""), ""), slugify(str(g.get("version") or ""), "")
    return not ((tp and gp and tp != gp) or (tv and gv and tv != gv))


def save_guideline_page(
    guidelines_root: str, platform: str, version: str, title: str, url: str, content: str, slug: str = "",
) -> dict[str, Any]:
    """Save an official design guideline page as `<slug>-<sha12>.md` with exact persisted-byte SHA-256."""
    clean_url = (url or "").strip()
    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid guideline URL '{url}': expected an http:// or https:// URL.")
    if not (title or "").strip():
        raise ValueError("Guideline --title must be non-empty.")

    target_dir = os.path.abspath(os.path.join(guidelines_root, f"{slugify(platform, 'platform')}-{slugify(version, 'current')}"))
    os.makedirs(target_dir, exist_ok=True)
    persisted_bytes = (content if content.endswith("\n") else content + "\n").encode("utf-8")
    digest, doc_slug = sha256_bytes(persisted_bytes), slugify(slug or title, "guideline")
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
        index_data = _load_optional_json(index_path, ignore_errors=True) or {
            "platform": platform.strip(), "version": version.strip(), "pages": [],
        }
        pages = [p for p in (index_data.get("pages") or []) if isinstance(p, dict) and p.get("saved_path") != md_path]
        pages.append(entry)
        index_data["pages"] = pages
        save_json(index_path, index_data)
    return entry


def write_session_manifest(session_dir: str, *, baseline_ref: str | None = None) -> dict[str, Any]:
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
    capture_runs = sorted(
        (int(m.group(1)), f"{entry}/run_manifest.json")
        for entry in os.listdir(session_abs)
        if (m := _RUN_DIR_RE.match(entry)) and os.path.isfile(os.path.join(session_abs, entry, "run_manifest.json"))
    )
    artifacts: dict[str, Any] = {
        key: (rel if os.path.isfile(os.path.join(session_abs, rel)) else None) for key, rel in _MANIFEST_ARTIFACTS
    }
    artifacts["datasets"], artifacts["capture_runs"] = datasets, [rel for _, rel in capture_runs]
    payload: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION, "session_id": os.path.basename(session_abs),
        "updated_at": utc_now_iso(),
        "baseline_ref": baseline_ref if baseline_ref is not None else prev.get("baseline_ref"),
        "artifacts": artifacts,
    }
    save_json(manifest_path, payload)
    return payload


def _clean_local_ref(raw_ref: str) -> str | None:
    val = (raw_ref or "").strip()
    if not val or val.startswith("#") or val.lower().startswith(IGNORED_SCHEME_PREFIXES):
        return None
    parsed = urlsplit(val)
    if parsed.scheme or parsed.netloc:
        return None
    decoded = unquote(parsed.path).strip()
    return None if (not decoded or os.path.isabs(decoded)) else decoded

def _extract_refs_from_css(css_text: str) -> list[str]:
    return [c for m in CSS_URL_RE.finditer(css_text) if (c := _clean_local_ref(next((g for g in m.groups() if g is not None), "")))]

def _extract_refs_from_html(html_text: str) -> list[str]:
    refs: list[str] = []
    for m in HTML_ATTR_RE.finditer(html_text):
        attr, val = (m.group(1) or "").lower(), (m.group(2) if m.group(2) is not None else (m.group(3) or ""))
        items = [tok.split()[0] for tok in val.split(",") if tok.strip()] if attr == "srcset" else [val]
        refs.extend(c for item in items if (c := _clean_local_ref(item)))
    return [*refs, *_extract_refs_from_css(html_text)]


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
                    queue.extend((os.path.dirname(cand_lex), nested) for nested in _extract_refs_from_css(cfh.read()))
            except OSError:
                pass
    return sorted(found.items())


def _copy_directory_into(src_dir: str, dst_dir: str) -> str | None:
    entry_rel: str | None = None
    for full, rel in _walk_source_files(src_dir, strict_links=True):
        dst = os.path.join(dst_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(full, dst)
        if entry_rel is None and os.path.basename(full).lower() in _ENTRY_HTML_NAMES:
            entry_rel = rel.replace(os.sep, "/")
    return entry_rel

def _stage_file_and_assets(src_abs: str, rel: str, base_anchor: str, tmp_snap: str) -> None:
    assert_within_real_root(os.path.realpath(base_anchor), src_abs)
    dst = os.path.join(tmp_snap, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(src_abs, dst)
    if src_abs.lower().endswith((".html", ".htm")):
        for rel_asset, abs_asset in discover_local_html_assets(src_abs, allowed_root=base_anchor):
            dst_asset = os.path.join(tmp_snap, rel_asset)
            os.makedirs(os.path.dirname(dst_asset), exist_ok=True)
            shutil.copy2(abs_asset, dst_asset)

def _check_existing_lock(existing: dict[str, Any] | None, digest: str, force: bool, msg: str) -> bool:
    if existing and not force:
        if existing.get("sha256") == digest:
            return True
        raise ValueError(msg)
    return False


def lock_source_artifact(
    session_dir: str, source_path: str | list[str], kind: str = "prototype",
    self_reference: bool = False, git_commit: str | None = None, force: bool = False,
) -> dict[str, Any]:
    """Copy and lock one or more source paths into `<session_dir>/source/snapshot` without wiping sibling files."""
    if kind not in VALID_SOURCE_KINDS:
        raise ValueError(f"Unsupported source kind '{kind}'; expected one of {VALID_SOURCE_KINDS}")
    abs_paths = [os.path.abspath(p) for p in ([source_path] if isinstance(source_path, str) else source_path) if str(p or "").strip()]
    if not abs_paths:
        raise ValueError("lock_source_artifact requires at least one source path.")
    for p in abs_paths:
        if not os.path.exists(p):
            raise FileNotFoundError(f"Source artifact not found: {p}")

    primary_abs = abs_paths[0]
    git_dir = primary_abs if os.path.isdir(primary_abs) else os.path.dirname(primary_abs)
    resolved_commit = git_commit or _git_out(git_dir, ["rev-parse", "HEAD"])
    lock_dir = os.path.join(os.path.abspath(session_dir), "source")
    manifest_path = os.path.join(lock_dir, "lock_manifest.json")
    existing_lock = load_json(manifest_path) if os.path.isfile(manifest_path) else None
    now = utc_now_iso()

    if self_reference:
        dirty = "" if git_commit else (_git_out(git_dir, ["status", "--porcelain"]) or "")
        if os.path.isfile(primary_abs):
            digest = sha256_file(primary_abs)
        elif resolved_commit and not dirty.strip():
            digest = sha256_bytes(resolved_commit.encode("utf-8"))
        else:
            digest = compute_tree_manifest(primary_abs, include_build_dirs=False)["sha256"]
        if _check_existing_lock(existing_lock, digest, force, "Session already has a locked source with a different SHA-256; pass --force."):
            return existing_lock  # type: ignore[return-value]
        lock_meta = {
            "kind": kind, "self_reference": True, "paths": abs_paths, "locked_path": primary_abs,
            "entry_path": primary_abs, "git_commit": resolved_commit, "sha256": digest,
            "file_count": 0, "files": [], "locked_at": now,
        }
        save_json(manifest_path, lock_meta)
        return lock_meta

    os.makedirs(lock_dir, exist_ok=True)
    tmp_snap = tempfile.mkdtemp(prefix=".snapshot_stage_", dir=lock_dir)
    entry_rel: str | None = None
    try:
        if len(abs_paths) == 1 and os.path.isdir(primary_abs):
            entry_rel = _copy_directory_into(primary_abs, tmp_snap)
        else:
            try:
                common_root = os.path.commonpath([os.path.dirname(p) if os.path.isfile(p) else p for p in abs_paths])
            except ValueError:
                common_root = ""
            use_common = len(abs_paths) > 1 and bool(common_root and common_root != os.path.sep)
            for idx, src_abs in enumerate(abs_paths):
                if os.path.isfile(src_abs):
                    base_anchor = common_root if use_common else os.path.dirname(src_abs)
                    rel = os.path.relpath(src_abs, common_root).replace(os.sep, "/") if use_common else os.path.basename(src_abs)
                    _stage_file_and_assets(src_abs, rel, base_anchor, tmp_snap)
                    if entry_rel is None and (len(abs_paths) == 1 or src_abs.lower().endswith((".html", ".htm"))):
                        entry_rel = rel
                else:
                    sub_rel = os.path.relpath(src_abs, common_root).replace(os.sep, "/") if (use_common and src_abs != common_root) else f"src_{idx}_{os.path.basename(src_abs)}"
                    sub_dst = os.path.join(tmp_snap, sub_rel) if sub_rel != "." else tmp_snap
                    os.makedirs(sub_dst, exist_ok=True)
                    if (sub_entry := _copy_directory_into(src_abs, sub_dst)) and entry_rel is None:
                        entry_rel = f"{sub_rel}/{sub_entry}" if sub_rel != "." else sub_entry

        tree = compute_tree_manifest(tmp_snap, include_build_dirs=True)
        if _check_existing_lock(existing_lock, tree["sha256"], force, "Session already has a locked source artifact with a different SHA-256; pass --force."):
            shutil.rmtree(tmp_snap, ignore_errors=True)
            return existing_lock  # type: ignore[return-value]

        snapshot_root, old_backup = os.path.join(lock_dir, "snapshot"), None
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
        shutil.rmtree(tmp_snap, ignore_errors=True)
        raise

    lock_meta = {
        "kind": kind, "self_reference": False, "paths": abs_paths, "locked_path": snapshot_root,
        "entry_path": os.path.join(snapshot_root, entry_rel) if entry_rel else snapshot_root, "entry_rel": entry_rel,
        "git_commit": resolved_commit, "sha256": tree["sha256"], "file_count": tree["file_count"], "files": tree["files"], "locked_at": now,
    }
    save_json(manifest_path, lock_meta)
    return lock_meta


def classify_runtime_family(
    platform: str = "", *, paths: list[str] | None = None, explicit_driver: str | None = None,
) -> str:
    """Resolve driver family (`web`, `macos`, `ipados`, `ios`, or `unsupported`) without tech enums."""
    if explicit_driver:
        return _DRIVER_FAMILIES.get(explicit_driver.strip().lower(), "unsupported")
    p = (platform or "").strip().lower()
    if any(tok in p for tok in UNSUPPORTED_OS_TOKENS):
        return "unsupported"
    if p in ("web", "webapp", "web app") or any(tok in p for tok in ("web", "html", "playwright", "browser")):
        return "web"
    for family, tokens in (("macos", ("macos", "mac os", "catalyst")), ("ipados", ("ipados", "ipad")), ("ios", ("ios", "iphone"))):
        if any(tok in p for tok in tokens):
            return family
    for raw in paths or []:
        s = str(raw or "").strip().lower()
        if s.startswith(("http://", "https://")) or s.endswith(WEB_EXTENSIONS):
            return "web"
        if s.endswith(".app"):
            return "macos"
        if os.path.isdir(raw) and any(os.path.isfile(os.path.join(raw, e)) for e in (*_ENTRY_HTML_NAMES, "package.json")):
            return "web"
    return "unsupported"


def canonical_platform_token(raw_platform: str) -> str:
    """Return canonical platform token for target/guideline matching."""
    fam = classify_runtime_family(raw_platform)
    return fam if fam != "unsupported" else slugify(raw_platform, "")

def _cap_result(family: str, driver: str | None, recorder: str | None, *, ready: bool, verified: bool = False, **extra: Any) -> dict[str, Any]:
    return {"ready": ready, "verified": verified, "family": family, "driver": driver, "recorder": recorder, **extra}

def _probe_playwright_available(workspace_dir: str | None = None, skip_live_doctor: bool = False) -> dict[str, Any]:
    node_bin = shutil.which("node")
    if not node_bin:
        return _cap_result("web", "playwright", "html_capture.mjs", ready=False, reason="Node.js ('node') is not installed on PATH.")
    cwd = nearest_existing_dir(workspace_dir)
    launch_snippet = "console.log('OK'); process.exit(0);" if skip_live_doctor else (
        "const sys=['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome','/Applications/Chromium.app/Contents/MacOS/Chromium','/usr/bin/google-chrome','/usr/bin/chromium'];"
        "const launch=async(pw)=>{try{const b=await pw.chromium.launch({headless:true});await b.close();return true;}"
        "catch(e){for(const x of sys){if(fs.existsSync(x)){const b=await pw.chromium.launch({headless:true,executablePath:x});await b.close();return true;}}throw e;}};"
        "launch(pwMod).then(()=>{console.log('OK');process.exit(0);}).catch((e)=>{console.error(String(e));process.exit(3);});"
    )
    check_js = (
        "Promise.all([import('node:module'),import('node:fs'),import('node:path')]).then(async([mod,fs,path])=>{"
        "let pwMod=null;const dirs=[process.cwd(),...(process.env.NODE_PATH?process.env.NODE_PATH.split(path.delimiter):[])];"
        "for(const d of dirs){for(const c of[path.join(d,'playwright','package.json'),path.join(d,'node_modules','playwright','package.json'),path.join(d,'package.json')]){"
        "if(fs.existsSync(c)){try{pwMod=mod.createRequire(c)('playwright');break;}catch{}}}if(pwMod)break;}"
        "if(!pwMod){try{pwMod=await import('playwright');}catch{process.exit(2);}}" + launch_snippet + "});"
    )
    proc = subprocess.run([node_bin, "--input-type=module", "-e", check_js], cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode == 0 and "OK" in (proc.stdout or ""):
        return _cap_result("web", "playwright", "html_capture.mjs", ready=True, verified=not skip_live_doctor, node=node_bin)
    reason = (
        f"Playwright browser launch check failed: {(proc.stderr or '').strip()}" if proc.returncode == 3
        else f"Playwright is not installed or resolvable from '{cwd}'. Install Playwright (e.g. 'npm install -D playwright') or set NODE_PATH before starting."
    )
    return _cap_result("web", "playwright", "html_capture.mjs", ready=False, reason=reason)

def _probe_platform_capability(family: str, platform_label: str, workspace_dir: str | None = None, skip_live_doctor: bool = False) -> dict[str, Any]:
    if family == "web":
        return _probe_playwright_available(workspace_dir, skip_live_doctor=skip_live_doctor)
    has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    has_cua = bool(shutil.which("cua-driver")) or any(
        os.path.isdir(os.path.expanduser(p))
        for p in ("~/.gemini/config/plugins/cua-driver", "~/.claude/plugins/cua-driver", "~/.codex/plugins/cua-driver")
    )
    if family in ("ios", "ipados"):
        driver, recorder, checks, missing_label, doctor_args, doctor_fail = (
            "ios-simulator", "record_ios_probe.py", (("xcrun", bool(shutil.which("xcrun"))), ("ffmpeg/ffprobe", has_ffmpeg)),
            "iOS/iPadOS capture tools", ["doctor", "--platform", family], "iOS/iPadOS capture preflight exited {code}.",
        )
    elif family == "macos":
        driver, recorder, checks, missing_label, doctor_args, doctor_fail = (
            "cua-driver", "record_macos_probe.py", (("ffmpeg/ffprobe", has_ffmpeg), ("cua-driver", has_cua or skip_live_doctor)),
            "macOS capture/input tools", ["doctor"], "macOS capture doctor exited {code}; complete preflight setup before running.",
        )
    else:
        return _cap_result(
            "unsupported", None, None, ready=False,
            reason=f"No hardware-input driver and synchronized screen recorder are available for '{platform_label}'. Supported drivers are Web (Playwright), macOS (cua-driver), and iOS/iPadOS (iOS Simulator).",
        )
    if missing := [name for name, ok in checks if not ok]:
        return _cap_result(family, driver, recorder, ready=False, reason=f"Missing required {missing_label}: {', '.join(missing)}.")
    if not skip_live_doctor:
        proc = subprocess.run([sys.executable, os.path.join(SCRIPTS_ROOT, recorder), *doctor_args], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return _cap_result(family, driver, recorder, ready=False, doctor_exit_code=proc.returncode, reason=doctor_fail.format(code=proc.returncode))
    return _cap_result(family, driver, recorder, ready=True, verified=not skip_live_doctor)


def check_session_capabilities(
    brief: dict[str, Any], workspace_dir: str | None = None, skip_live_doctor: bool = False,
    *, source_driver: str | None = None, destination_driver: str | None = None,
) -> dict[str, Any]:
    """Fail-closed capability check for both source and destination using NLU-selected or inferred drivers."""
    source, destination = brief.get("source") or {}, brief.get("destination") or {}
    dest_platform = str(destination.get("platform") or "").strip()
    dest_res = _probe_platform_capability(
        classify_runtime_family(dest_platform, explicit_driver=destination_driver),
        dest_platform or "unspecified", workspace_dir=workspace_dir, skip_live_doctor=skip_live_doctor,
    )
    if bool(source.get("self_reference", False)):
        src_res = dict(dest_res)
    else:
        src_paths = [str(p) for p in (source.get("paths") or []) if str(p).strip()]
        src_plat = str(source.get("platform") or "").strip()
        src_res = _probe_platform_capability(
            classify_runtime_family(src_plat, paths=src_paths, explicit_driver=source_driver),
            source_driver or src_plat or (src_paths[0] if src_paths else str(source.get("kind") or "prototype")),
            workspace_dir=workspace_dir, skip_live_doctor=skip_live_doctor,
        )
    ready = bool(src_res.get("ready") and dest_res.get("ready"))
    return {
        "ready": ready, "verified": bool(ready and src_res.get("verified") and dest_res.get("verified") and not skip_live_doctor),
        "preliminary": bool(skip_live_doctor), "source": src_res, "destination": dest_res, "checked_at": utc_now_iso(),
        "reasons": [
            f"{label} capture unavailable: {res['reason']}"
            for label, res in (("Source", src_res), ("Destination", dest_res)) if not res.get("ready") and res.get("reason")
        ],
    }


def resolve_baseline_path(project_path: str, target: str, platform: str) -> str:
    """Return `<project_path>/.auto-refine/baselines/<slug(target)>-<slug(platform)>.json`."""
    return os.path.abspath(os.path.join(
        project_path, ".auto-refine", "baselines", f"{slugify(target or 'app', 'app')}-{slugify(platform or 'default', 'default')}.json",
    ))

def _hash_files_under(path: str, root: str) -> dict[str, str]:
    if os.path.isfile(path):
        return {os.path.relpath(path, root).replace(os.sep, "/"): sha256_file(path)}
    return {os.path.relpath(full, root).replace(os.sep, "/"): sha256_file(full) for full, _ in _walk_source_files(path)} if os.path.isdir(path) else {}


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
        repo_root = _git_out(abs_p if os.path.isdir(abs_p) else os.path.dirname(abs_p), ["rev-parse", "--show-toplevel"])
        commit = _git_out(repo_root, ["rev-parse", "HEAD"]) if repo_root else None
        if repo_root and commit:
            repo_real = os.path.realpath(repo_root)
            rel_p = os.path.relpath(os.path.realpath(abs_p), repo_real).replace(os.sep, "/")
            entry = by_repo.setdefault(repo_real, {
                "root": repo_real, "remote": _git_out(repo_real, ["remote", "get-url", "origin"]) or "",
                "commit": commit, "dirty": False, "paths": [], "files": {},
            })
            if rel_p not in entry["paths"]:
                entry["paths"].append(rel_p)
                if (_git_out(repo_real, ["status", "--porcelain", "--", rel_p]) or "").strip():
                    entry["dirty"] = True
            entry["files"].update(_hash_files_under(os.path.realpath(abs_p), repo_real))
        elif os.path.isfile(abs_p):
            standalone.append({"path": abs_p, "sha256": sha256_file(abs_p)})
        else:
            standalone.extend({"path": os.path.join(abs_p, rel), "sha256": d} for rel, d in sorted(_hash_files_under(abs_p, abs_p).items()))
    repos = [by_repo[k] for k in sorted(by_repo)]
    for r in repos:
        r["paths"].sort()
    return (repos, standalone)


def compute_incremental_scope(baseline_path: str, brief: dict[str, Any]) -> dict[str, Any]:
    """Compare current source and destination state against committed baseline via path-scoped `git diff`."""
    abs_baseline = os.path.abspath(baseline_path)
    if not os.path.isfile(abs_baseline):
        return {
            "has_baseline": False, "baseline_path": abs_baseline, "full_build_required": True,
            "source_changed": True, "destination_changed": False, "os_version_changed": False,
            "changed_source_files": [], "changed_destination_files": [], "pending_items": [], "divergences": [],
        }

    baseline = load_json(abs_baseline)
    src_base, dest_base, curr_dest = baseline.get("source") or {}, baseline.get("destination") or {}, brief.get("destination") or {}
    changed_source: list[str] = []
    for repo in src_base.get("repos") or []:
        if not isinstance(repo, dict):
            continue
        root, commit = str(repo.get("root") or ""), str(repo.get("commit") or "")
        paths = [str(p) for p in (repo.get("paths") or []) if str(p).strip()]
        if root and os.path.isdir(root) and commit and paths:
            if diff_out := _git_out(root, ["diff", "--name-only", commit, "--", *paths]):
                changed_source.extend(ln.strip() for ln in diff_out.splitlines() if ln.strip())
            if repo.get("dirty") and isinstance(stored := repo.get("files"), dict):
                changed_source.extend(
                    rel for rel, prev_sha in stored.items()
                    if (not os.path.isfile(full := os.path.join(root, rel)) or sha256_file(full) != prev_sha) and rel not in changed_source
                )
    for sf in src_base.get("standalone_files") or []:
        if isinstance(sf, dict):
            sp, prev_sha = str(sf.get("path") or ""), str(sf.get("sha256") or "")
            if sp and prev_sha and (not os.path.isfile(sp) or sha256_file(sp) != prev_sha):
                changed_source.append(sp)

    changed_dest: list[str] = []
    proj_path, dest_commit = str(curr_dest.get("project_path") or ""), str(dest_base.get("commit") or "")
    watch_paths = [str(p) for p in (dest_base.get("watch_paths") or []) if str(p).strip()]
    if proj_path and os.path.isdir(proj_path) and dest_commit and (repo_root := _git_out(proj_path, ["rev-parse", "--show-toplevel"])):
        if diff_out := _git_out(repo_root, ["diff", "--name-only", dest_commit, *(["--", *watch_paths] if watch_paths else [])]):
            changed_dest = [ln.strip() for ln in diff_out.splitlines() if ln.strip()]

    prev_ver, curr_ver = str(dest_base.get("version") or "").strip(), str(curr_dest.get("version") or "").strip()
    return {
        "has_baseline": True, "baseline_path": abs_baseline, "full_build_required": False,
        "source_changed": bool(changed_source), "destination_changed": bool(changed_dest),
        "os_version_changed": bool(prev_ver and curr_ver and prev_ver != curr_ver),
        "changed_source_files": sorted(set(changed_source)), "changed_destination_files": sorted(set(changed_dest)),
        "pending_items": [p for p in (baseline.get("pending_items") or []) if isinstance(p, dict)],
        "divergences": [d for d in (baseline.get("divergences") or []) if isinstance(d, dict)],
    }


def bank_baseline(
    session_dir: str, brief: dict[str, Any], *, completed: bool,
    watch_paths: list[str] | None = None, baseline_path: str | None = None,
) -> dict[str, Any]:
    """Write or update `<product_root>/.auto-refine/baselines/<target>-<platform>.json` from current session."""
    session_abs = os.path.abspath(session_dir)
    dest, source = brief.get("destination") or {}, brief.get("source") or {}
    project_path = str(dest.get("project_path") or os.getcwd())
    target, platform = str(dest.get("target") or dest.get("name") or "app"), str(dest.get("platform") or "default")
    resolved_path = os.path.abspath(baseline_path) if baseline_path else resolve_baseline_path(project_path, target, platform)
    prev = _load_optional_json(resolved_path)

    src_paths = [str(p) for p in (source.get("paths") or []) if str(p).strip()]
    repos, standalone = ([], []) if source.get("self_reference") else collect_source_vcs_snapshot(src_paths)
    dest_repo_root = _git_out(project_path, ["rev-parse", "--show-toplevel"]) if os.path.isdir(project_path) else None
    dest_commit = _git_out(dest_repo_root, ["rev-parse", "HEAD"]) if dest_repo_root else None

    if watch_paths is not None:
        resolved_watch = [str(w).strip() for w in watch_paths if str(w).strip()]
    elif prev_watch := (prev.get("destination") or {}).get("watch_paths"):
        resolved_watch = list(prev_watch)
    elif dest_repo_root:
        rel_proj = os.path.relpath(os.path.realpath(project_path), os.path.realpath(dest_repo_root)).replace(os.sep, "/")
        resolved_watch = [rel_proj] if rel_proj != "." else ["."]
    else:
        resolved_watch = []

    pending_items: list[dict[str, Any]] = []
    if not completed:
        if os.path.isfile(bp := os.path.join(session_abs, "behaviors.json")):
            pending_items.extend({"kind": "behavior", **item} for item in ((summarize_behaviors(bp) or {}).get("missing_behaviors") or []))
        if os.path.isfile(dp := os.path.join(session_abs, "defects.json")):
            pending_items.extend({"kind": "defect", **item} for item in (summarize_defects(dp).get("open_defects") or []))

    payload: dict[str, Any] = {
        "schema_version": BASELINE_SCHEMA_VERSION, "updated_at": utc_now_iso(),
        "source": (
            {"kind": "product", "self_reference": True} if source.get("self_reference")
            else {"kind": str(source.get("kind") or "prototype"), "repos": repos, "standalone_files": standalone}
        ),
        "destination": {
            "kind": "product", "name": str(dest.get("name") or target), "target": target, "platform": platform,
            **({"version": str(dest["version"])} if dest.get("version") else {}),
            "commit": dest_commit, "watch_paths": resolved_watch,
        },
        "completed": bool(completed), "pending_items": pending_items, "divergences": list(prev.get("divergences") or []),
    }
    _save_baseline_json(resolved_path, payload)
    return {"baseline_path": resolved_path, **payload}


def record_baseline_divergence(
    baseline_path: str, *, divergence_id: str, summary: str, rationale: str = "",
    backport_suggestion: str = "", edge_id: str = "", defect_id: str = "", changed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Record or update a product-only divergence in a committed per-target baseline file."""
    abs_path = os.path.abspath(baseline_path)
    if not summary.strip():
        raise ValueError("Divergence --summary must be non-empty.")
    now = utc_now_iso()
    data = _load_optional_json(abs_path) or {
        "schema_version": BASELINE_SCHEMA_VERSION, "updated_at": now,
        "source": {}, "destination": {}, "completed": False, "pending_items": [], "divergences": [],
    }
    divs: list[dict[str, Any]] = data.setdefault("divergences", [])
    entry: dict[str, Any] = {
        "divergence_id": divergence_id.strip(), "summary": summary.strip(), "rationale": rationale.strip(),
        "backport_suggestion": backport_suggestion.strip(), "edge_id": edge_id.strip(), "defect_id": defect_id.strip(),
        "changed_files": [f.strip() for f in (changed_files or []) if f.strip()], "updated_at": now,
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
    _save_baseline_json(abs_path, data)
    return entry
