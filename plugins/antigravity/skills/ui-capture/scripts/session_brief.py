#!/usr/bin/env python3
"""
Internal session brief, source locking, versioned official guideline caching,
and fail-closed capability checks for auto-refine sessions.

Every session (converting a prototype/wireframe, syncing an edited prototype,
or refining an existing app) normalizes user intent into `<session_dir>/brief.json`
without exposing internal schema terms ("Product A", "Product B") to the user.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from urllib.parse import unquote, urlparse, urlsplit

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

VALID_SOURCE_KINDS = ("html_prototype", "html_wireframe", "prototype", "wireframe", "app")
HTML_ATTR_RE = re.compile(
    r"""\b(srcset|src|href|poster)\s*=\s*(?:"([^"]*)"|'([^']*)')""",
    re.IGNORECASE,
)
CSS_URL_RE = re.compile(
    r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^"')]+))\s*\)|@import\s+(?:"([^"]*)"|'([^']*)')""",
    re.IGNORECASE,
)
IGNORED_SCHEME_PREFIXES = ("data:", "http://", "https://", "mailto:", "tel:", "javascript:", "about:", "blob:", "file://", "//")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(raw: str, fallback: str = "item") -> str:
    """Convert arbitrary text into a lowercase ASCII hyphenated slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned or fallback


def load_json(path: str) -> dict[str, Any]:
    """Read a UTF-8 JSON object from disk."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def save_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically write a UTF-8 JSON object to disk."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)


def sha256_bytes(data: bytes) -> str:
    """Compute hex SHA-256 of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str) -> str:
    """Compute hex SHA-256 of a file on disk."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_tree_manifest(root_path: str, *, include_build_dirs: bool = True) -> dict[str, Any]:
    """Compute deterministic per-file and aggregate SHA-256 manifest for a file or directory."""
    abs_root = os.path.abspath(root_path)
    if os.path.isfile(abs_root):
        digest = sha256_file(abs_root)
        rel = os.path.basename(abs_root)
        return {
            "entry_file": rel,
            "file_count": 1,
            "files": [{"path": rel, "sha256": digest, "bytes": os.path.getsize(abs_root)}],
            "sha256": digest,
        }

    if not os.path.isdir(abs_root):
        raise FileNotFoundError(f"Source path does not exist: {abs_root}")

    excluded_dirs = {".git", ".auto-refine", "node_modules", "__pycache__"}
    if not include_build_dirs:
        excluded_dirs.update({".build", "DerivedData"})

    entries: list[dict[str, Any]] = []
    agg = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(abs_root):
        dirnames[:] = sorted(d for d in dirnames if d not in excluded_dirs)
        for fn in sorted(filenames):
            if fn == ".DS_Store" or fn.endswith(".pyc"):
                continue
            full = os.path.join(dirpath, fn)
            if os.path.islink(full) and not os.path.exists(full):
                continue
            rel = os.path.relpath(full, abs_root).replace(os.sep, "/")
            f_hash = sha256_file(full)
            f_size = os.path.getsize(full)
            entries.append({"path": rel, "sha256": f_hash, "bytes": f_size})
            agg.update(f"{rel}\0{f_hash}\n".encode("utf-8"))

    return {
        "entry_file": None,
        "file_count": len(entries),
        "files": entries,
        "sha256": agg.hexdigest(),
    }


def _assert_within_real_root(real_root: str, candidate_path: str) -> str:
    """Verify `candidate_path` resolves inside `real_root` after following symlinks."""
    real_cand = os.path.realpath(candidate_path)
    try:
        common = os.path.commonpath([real_root, real_cand])
    except ValueError as exc:
        raise ValueError(f"Refusing path outside source root: {candidate_path}") from exc
    if common != real_root:
        raise ValueError(
            f"Refusing to lock asset '{candidate_path}' whose real path '{real_cand}' escapes source root '{real_root}'."
        )
    return real_cand


def _clean_local_ref(raw_ref: str) -> str | None:
    val = (raw_ref or "").strip()
    if not val or val.startswith("#"):
        return None
    low = val.lower()
    if low.startswith(IGNORED_SCHEME_PREFIXES):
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


def _discover_local_html_assets(html_path: str) -> list[tuple[str, str]]:
    """
    Find local relative assets referenced by an HTML file (`src`, `href`, `poster`,
    `srcset`, inline `url(...)`, and recursive CSS `url(...)`/`@import`) while
    failing closed if any referenced local path or symlink escapes the HTML root.
    """
    abs_html = os.path.abspath(html_path)
    base_dir = os.path.dirname(abs_html)
    real_root = os.path.realpath(base_dir)
    _assert_within_real_root(real_root, abs_html)

    try:
        with open(abs_html, "r", encoding="utf-8", errors="replace") as fh:
            html_text = fh.read()
    except OSError:
        return []

    found: dict[str, str] = {}
    queue: list[tuple[str, str]] = [(base_dir, ref) for ref in _extract_refs_from_html(html_text)]
    visited_css: set[str] = set()

    while queue:
        anchor_dir, rel_ref = queue.pop(0)
        cand_lex = os.path.abspath(os.path.normpath(os.path.join(anchor_dir, rel_ref)))
        if os.path.commonpath([base_dir, cand_lex]) != base_dir:
            raise ValueError(f"Asset reference '{rel_ref}' escapes source directory '{base_dir}'.")
        if os.path.lexists(cand_lex):
            _assert_within_real_root(real_root, cand_lex)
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


def lock_source_artifact(
    session_dir: str,
    source_path: str,
    kind: str = "html_wireframe",
    label: str = "",
    self_reference: bool = False,
    git_commit: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """
    Copy and lock Product A into `<session_dir>/product-a/snapshot` and record its SHA-256
    without deleting sibling files in `<session_dir>/product-a/` (such as `scenarios.json`
    or `captures/`). Idempotent when re-locking the exact same content; rejects divergent
    re-locks unless `force=True`.
    """
    if kind not in VALID_SOURCE_KINDS:
        raise ValueError(f"Unsupported source kind '{kind}'; expected one of {VALID_SOURCE_KINDS}")

    src_abs = os.path.abspath(source_path)
    if not os.path.exists(src_abs):
        raise FileNotFoundError(f"Source artifact not found: {src_abs}")

    session_abs = os.path.abspath(session_dir)
    lock_dir = os.path.join(session_abs, "product-a")
    manifest_path = os.path.join(lock_dir, "lock_manifest.json")
    existing_lock = load_json(manifest_path) if os.path.isfile(manifest_path) else None
    now = utc_now_iso()

    if self_reference:
        resolved_commit = git_commit
        git_dir = src_abs if os.path.isdir(src_abs) else os.path.dirname(src_abs)
        dirty_status = ""
        if not resolved_commit:
            proc = subprocess.run(
                ["git", "-C", git_dir, "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                resolved_commit = proc.stdout.strip()
                st_proc = subprocess.run(
                    ["git", "-C", git_dir, "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                dirty_status = st_proc.stdout or ""

        if os.path.isfile(src_abs):
            digest = sha256_file(src_abs)
        elif resolved_commit and not dirty_status.strip():
            digest = sha256_bytes(resolved_commit.encode("utf-8"))
        elif os.path.isdir(src_abs):
            digest = compute_tree_manifest(src_abs, include_build_dirs=False)["sha256"]
        else:
            raise FileNotFoundError(f"Source app path not found: {src_abs}")

        if existing_lock and existing_lock.get("sha256") == digest and not force:
            return existing_lock
        if existing_lock and existing_lock.get("sha256") != digest and not force:
            raise ValueError(
                "Session already has a locked source with a different SHA-256; start a new session or pass --force."
            )

        os.makedirs(lock_dir, exist_ok=True)
        lock_meta = {
            "kind": kind,
            "label": label or "current app",
            "self_reference": True,
            "source_path": src_abs,
            "locked_path": src_abs,
            "entry_path": src_abs,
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
        if os.path.isfile(src_abs):
            real_parent = os.path.realpath(os.path.dirname(src_abs))
            _assert_within_real_root(real_parent, src_abs)
            entry_rel = os.path.basename(src_abs)
            shutil.copy2(src_abs, os.path.join(tmp_snap, entry_rel))
            if src_abs.lower().endswith((".html", ".htm")):
                for rel_asset, abs_asset in _discover_local_html_assets(src_abs):
                    dst_asset = os.path.join(tmp_snap, rel_asset)
                    os.makedirs(os.path.dirname(dst_asset), exist_ok=True)
                    shutil.copy2(abs_asset, dst_asset)
        else:
            real_src_root = os.path.realpath(src_abs)
            for dirpath, dirnames, filenames in os.walk(src_abs, followlinks=False):
                kept_dirs: list[str] = []
                for d in sorted(dirnames):
                    if d in (".git", ".auto-refine", "node_modules", "__pycache__"):
                        continue
                    full_d = os.path.join(dirpath, d)
                    _assert_within_real_root(real_src_root, full_d)
                    if os.path.islink(full_d):
                        raise ValueError(f"Refusing directory symlink inside source artifact: {full_d}")
                    kept_dirs.append(d)
                dirnames[:] = kept_dirs
                for fn in sorted(filenames):
                    if fn == ".DS_Store" or fn.endswith(".pyc"):
                        continue
                    full = os.path.join(dirpath, fn)
                    _assert_within_real_root(real_src_root, full)
                    rel = os.path.relpath(full, src_abs)
                    dst = os.path.join(tmp_snap, rel)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(full, dst)
                    if entry_rel is None and fn.lower() in ("index.html", "prototype.html", "wireframe.html"):
                        entry_rel = rel.replace(os.sep, "/")

        tree = compute_tree_manifest(tmp_snap, include_build_dirs=True)
        if existing_lock and existing_lock.get("sha256") == tree["sha256"] and not force:
            shutil.rmtree(tmp_snap, ignore_errors=True)
            return existing_lock
        if existing_lock and existing_lock.get("sha256") != tree["sha256"] and not force:
            shutil.rmtree(tmp_snap, ignore_errors=True)
            raise ValueError(
                "Session already has a locked source artifact with a different SHA-256; "
                "start a new session or pass --force."
            )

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

    resolved_commit = git_commit
    if not resolved_commit:
        git_dir = src_abs if os.path.isdir(src_abs) else os.path.dirname(src_abs)
        proc = subprocess.run(
            ["git", "-C", git_dir, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            resolved_commit = proc.stdout.strip()

    resolved_entry = os.path.join(snapshot_root, entry_rel) if entry_rel else snapshot_root
    default_label = (
        "reference app"
        if kind == "app"
        else ("HTML wireframe" if "wireframe" in kind else ("HTML prototype" if "html" in kind else "prototype"))
    )
    lock_meta = {
        "kind": kind,
        "label": label or default_label,
        "self_reference": False,
        "source_path": src_abs,
        "locked_path": snapshot_root,
        "entry_path": resolved_entry,
        "entry_rel": entry_rel,
        "git_commit": resolved_commit,
        "sha256": tree["sha256"],
        "file_count": tree["file_count"],
        "files": tree["files"],
        "locked_at": now,
    }
    save_json(manifest_path, lock_meta)
    return lock_meta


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
    """
    Save an official platform vendor design guideline document under
    `<guidelines_root>/<platform>-<version>[-<tech>]/` as an immutable
    content-addressed file `<slug>-<sha12>.md` whose recorded SHA-256
    matches the exact persisted bytes on disk.
    """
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
    pages = [
        p
        for p in (index_data.get("pages") or [])
        if isinstance(p, dict) and p.get("saved_path") != md_path
    ]
    pages.append(entry)
    index_data["pages"] = pages
    save_json(index_path, index_data)
    return entry


def _nearest_existing_dir(path: str | None) -> str:
    cur = os.path.abspath(path or os.getcwd())
    while not os.path.isdir(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            return os.getcwd()
        cur = parent
    return cur


def _classify_runtime_family(platform: str, kind: str = "") -> str:
    """Map free-form platform + source kind strings onto a capture capability family."""
    k = (kind or "").strip().lower()
    if k in ("html_prototype", "html_wireframe"):
        return "web_html"
    p = (platform or "").strip().lower()
    if any(tok in p for tok in ("android", "windows", "win32", "winui", "linux", "gtk", "flutter", "electron")):
        return "unsupported"
    if any(tok in p for tok in ("html", "playwright", "browser")) or p in ("web", "webapp", "web app"):
        return "web_html"
    if "macos" in p or "appkit" in p or "catalyst" in p or "mac os" in p:
        return "macos"
    if "ipados" in p or "ipad" in p:
        return "ipados"
    if "ios" in p or "iphone" in p or "uikit" in p:
        return "ios"
    return "unsupported"


def _probe_playwright_available(workspace_dir: str | None = None, skip_live_doctor: bool = False) -> dict[str, Any]:
    """Check whether Node.js, Playwright, and (in live mode) a Chromium browser are usable."""
    node_bin = shutil.which("node")
    if not node_bin:
        return {
            "ready": False,
            "verified": False,
            "family": "web_html",
            "driver": "playwright",
            "recorder": "html_capture.mjs",
            "reason": "Node.js ('node') is not installed on PATH.",
        }

    cwd = _nearest_existing_dir(workspace_dir)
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
        + launch_snippet +
        "});"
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
            "family": "web_html",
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
        "family": "web_html",
        "driver": "playwright",
        "recorder": "html_capture.mjs",
        "reason": reason,
    }


def _has_cua_driver() -> bool:
    if shutil.which("cua-driver"):
        return True
    plugin_roots = [
        os.path.expanduser("~/.gemini/config/plugins/cua-driver"),
        os.path.expanduser("~/.claude/plugins/cua-driver"),
        os.path.expanduser("~/.codex/plugins/cua-driver"),
    ]
    return any(os.path.isdir(p) for p in plugin_roots)


def _probe_platform_capability(
    family: str,
    platform_label: str,
    workspace_dir: str | None = None,
    skip_live_doctor: bool = False,
) -> dict[str, Any]:
    """Verify whether a driver and recorder exist for `family`; fail closed when unsupported."""
    if family == "web_html":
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
                "driver": "xcuitest",
                "recorder": "record_ios_probe.py",
                "reason": f"Missing required iOS/iPadOS capture tools: {', '.join(missing)}.",
            }
        if not skip_live_doctor:
            proc = subprocess.run(
                [sys.executable, os.path.join(SCRIPT_DIR, "record_ios_probe.py"), "doctor", "--platform", family],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                return {
                    "ready": False,
                    "verified": False,
                    "family": family,
                    "driver": "xcuitest",
                    "recorder": "record_ios_probe.py",
                    "doctor_exit_code": proc.returncode,
                    "reason": f"iOS/iPadOS capture preflight exited {proc.returncode}.",
                }
        return {
            "ready": True,
            "verified": not skip_live_doctor,
            "family": family,
            "driver": "xcuitest",
            "recorder": "record_ios_probe.py",
        }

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
                [sys.executable, os.path.join(SCRIPT_DIR, "record_macos_probe.py"), "doctor"],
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
        return {
            "ready": True,
            "verified": not skip_live_doctor,
            "family": "macos",
            "driver": "cua-driver",
            "recorder": "record_macos_probe.py",
        }

    return {
        "ready": False,
        "verified": False,
        "family": "unsupported",
        "driver": None,
        "recorder": None,
        "reason": (
            f"No hardware-input driver and synchronized screen recorder are available for target platform "
            f"'{platform_label}'. Tell the user and stop the process."
        ),
    }


def check_session_capabilities(
    brief: dict[str, Any],
    workspace_dir: str | None = None,
    skip_live_doctor: bool = False,
) -> dict[str, Any]:
    """
    Fail-closed capability check for both Product A (when distinct from B) and Product B.
    """
    prod_a = brief.get("product_a") or {}
    target_b = brief.get("product_b_target") or {}
    b_platform = str(target_b.get("platform") or "").strip()
    b_tech = str(target_b.get("ui_technology") or "").strip()
    b_combined = f"{b_platform} {b_tech}".strip()
    b_family = _classify_runtime_family(b_combined)
    b_res = _probe_platform_capability(
        b_family,
        b_combined or "unspecified",
        workspace_dir=workspace_dir,
        skip_live_doctor=skip_live_doctor,
    )

    self_ref = bool(prod_a.get("self_reference", True))
    if self_ref:
        a_res = dict(b_res)
    else:
        a_kind = str(prod_a.get("kind") or "html_wireframe")
        a_plat = str(prod_a.get("platform") or a_kind)
        a_family = _classify_runtime_family(a_plat, kind=a_kind)
        a_res = _probe_platform_capability(
            a_family,
            a_plat,
            workspace_dir=workspace_dir,
            skip_live_doctor=skip_live_doctor,
        )

    ready = bool(a_res.get("ready") and b_res.get("ready"))
    verified = bool(ready and a_res.get("verified") and b_res.get("verified") and not skip_live_doctor)
    reasons: list[str] = []
    if not a_res.get("ready") and a_res.get("reason"):
        reasons.append(f"Source artifact capture unavailable: {a_res['reason']}")
    if not b_res.get("ready") and b_res.get("reason"):
        reasons.append(f"Target app capture unavailable: {b_res['reason']}")

    return {
        "ready": ready,
        "verified": verified,
        "preliminary": bool(skip_live_doctor),
        "product_a": a_res,
        "product_b": b_res,
        "reasons": reasons,
        "checked_at": utc_now_iso(),
    }


def _canonical_platform_token(raw: str) -> str:
    fam = _classify_runtime_family(raw)
    if fam != "unsupported":
        return fam
    return slugify(raw, "")


def _guideline_matches_target(g: dict[str, Any], target: dict[str, Any]) -> bool:
    t_plat = _canonical_platform_token(str(target.get("platform") or ""))
    t_ver = slugify(str(target.get("version") or ""), "")
    t_tech = slugify(str(target.get("ui_technology") or ""), "")
    g_plat = _canonical_platform_token(str(g.get("platform") or ""))
    g_ver = slugify(str(g.get("version") or ""), "")
    g_tech = slugify(str(g.get("ui_technology") or ""), "")
    if t_plat and g_plat and t_plat != g_plat:
        return False
    if t_ver and g_ver and t_ver != g_ver:
        return False
    if t_tech and g_tech and t_tech != g_tech:
        return False
    return True


def init_or_update_brief(
    brief_path: str,
    *,
    source_kind: str | None = None,
    source_platform: str | None = None,
    source_label: str | None = None,
    source_path: str | None = None,
    self_reference: bool | None = None,
    scenarios_path: str | None = None,
    instructions: list[str] | None = None,
    target_platform: str | None = None,
    target_version: str | None = None,
    ui_technology: str | None = None,
    target_label: str | None = None,
    project_path: str | None = None,
    created_from_scratch: bool | None = None,
    scenario_launch_template: str | None = None,
    named_references: list[dict[str, Any]] | None = None,
    previous_session_dir: str | None = None,
) -> dict[str, Any]:
    """
    Create or incrementally update `<session_dir>/brief.json`.
    Verbatim instructions are appended strictly in chronological order (never deduplicated,
    paraphrased, or overwritten) so iterative user rulings preserve full sequence.
    """
    now = utc_now_iso()
    existing: dict[str, Any] = load_json(brief_path) if os.path.isfile(brief_path) else {}

    prod_a: dict[str, Any] = dict(existing.get("product_a") or {})
    prev_a_sig = (prod_a.get("kind"), prod_a.get("platform"), prod_a.get("self_reference"))
    if self_reference is not None:
        prod_a["self_reference"] = bool(self_reference)
    elif "self_reference" not in prod_a:
        prod_a["self_reference"] = source_kind in (None, "app") and not source_path
    if source_kind:
        if source_kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"Invalid source_kind '{source_kind}'; expected one of {VALID_SOURCE_KINDS}")
        prod_a["kind"] = source_kind
    else:
        prod_a.setdefault("kind", "app" if prod_a.get("self_reference") else "html_wireframe")
    if source_platform is not None:
        prod_a["platform"] = source_platform.strip()
    if source_label is not None:
        prod_a["label"] = source_label.strip()
    else:
        prod_a.setdefault("label", "your app" if prod_a.get("self_reference") else "your wireframe")
    if source_path is not None:
        prod_a["source_path"] = os.path.abspath(source_path) if source_path.strip() else ""
    if scenarios_path is not None:
        prod_a["scenarios_path"] = os.path.abspath(scenarios_path) if scenarios_path.strip() else ""

    inst_list: list[dict[str, Any]] = [
        dict(item) for item in (existing.get("instructions") or []) if isinstance(item, dict)
    ]
    for raw_q in instructions or []:
        q = str(raw_q)
        if q.strip():
            inst_list.append({"sequence": len(inst_list) + 1, "quote": q, "added_at": now})

    prev_target = dict(existing.get("product_b_target") or {})
    prev_b_sig = (
        str(prev_target.get("platform") or "").strip(),
        str(prev_target.get("version") or "").strip(),
        str(prev_target.get("ui_technology") or "").strip(),
    )

    target_b: dict[str, Any] = dict(prev_target)
    platform_changed = (
        target_platform is not None
        and bool(prev_target.get("platform"))
        and slugify(target_platform, "") != slugify(str(prev_target.get("platform") or ""), "")
    )
    if target_platform is not None:
        target_b["platform"] = target_platform.strip()
    else:
        target_b.setdefault("platform", "")
    if target_version is not None:
        target_b["version"] = target_version.strip()
    elif platform_changed:
        target_b["version"] = ""
    else:
        target_b.setdefault("version", "")
    if ui_technology is not None:
        target_b["ui_technology"] = ui_technology.strip()
    elif platform_changed:
        target_b["ui_technology"] = ""
    else:
        target_b.setdefault("ui_technology", "")
    if target_label is not None:
        target_b["label"] = target_label.strip()
    else:
        target_b.setdefault("label", "your app")

    new_b_sig = (target_b["platform"], target_b["version"], target_b["ui_technology"])
    target_changed = bool(any(prev_b_sig) and prev_b_sig != new_b_sig)
    source_changed = bool(existing and prev_a_sig != (prod_a.get("kind"), prod_a.get("platform"), prod_a.get("self_reference")))

    guidelines_list = [g for g in (existing.get("guidelines") or []) if isinstance(g, dict)]
    if target_changed:
        guidelines_list = [g for g in guidelines_list if _guideline_matches_target(g, target_b)]

    capabilities = None if (target_changed or source_changed) else existing.get("capabilities")

    proj_b: dict[str, Any] = dict(existing.get("product_b_project") or {})
    if project_path is not None:
        proj_b["path"] = os.path.abspath(project_path) if project_path.strip() else ""
    else:
        proj_b.setdefault("path", os.getcwd())
    if created_from_scratch is not None:
        proj_b["created_from_scratch"] = bool(created_from_scratch)
    else:
        proj_b.setdefault("created_from_scratch", False)
    if scenario_launch_template is not None:
        proj_b["scenario_launch_template"] = scenario_launch_template
    else:
        proj_b.setdefault("scenario_launch_template", "")

    refs: list[dict[str, Any]] = list(existing.get("named_references") or [])
    if named_references:
        by_name = {str(r.get("name") or ""): r for r in refs if isinstance(r, dict)}
        for ref in named_references:
            if isinstance(ref, dict) and str(ref.get("name") or "").strip():
                by_name[str(ref["name"]).strip()] = ref
        refs = list(by_name.values())

    brief: dict[str, Any] = {
        "schema_version": 1,
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
        "product_a": prod_a,
        "instructions": inst_list,
        "named_references": refs,
        "product_b_target": target_b,
        "product_b_project": proj_b,
        "guidelines": guidelines_list,
        "capabilities": capabilities,
        "previous_session_dir": (
            os.path.abspath(previous_session_dir)
            if previous_session_dir
            else existing.get("previous_session_dir")
        ),
    }
    save_json(brief_path, brief)
    return brief


def cmd_init(args: argparse.Namespace) -> int:
    brief_path = args.brief or os.path.join(args.session_dir, "brief.json")
    refs = json.loads(args.named_references_json) if args.named_references_json else None
    all_instructions: list[str] = list(args.instruction or [])
    for fpath in args.instruction_file or []:
        with open(fpath, "r", encoding="utf-8") as fh:
            all_instructions.append(fh.read().strip())
    brief = init_or_update_brief(
        brief_path,
        source_kind=args.source_kind,
        source_platform=args.source_platform,
        source_label=args.source_label,
        source_path=args.source_path,
        self_reference=args.self_reference if args.self_reference else (False if args.source_path else None),
        scenarios_path=args.scenarios_path,
        instructions=all_instructions,
        target_platform=args.target_platform,
        target_version=args.target_version,
        ui_technology=args.ui_technology,
        target_label=args.target_label,
        project_path=args.project_path,
        created_from_scratch=True if args.created_from_scratch else None,
        scenario_launch_template=args.scenario_launch_template,
        named_references=refs,
        previous_session_dir=args.previous_session_dir,
    )
    print(json.dumps({"brief_path": os.path.abspath(brief_path), "brief": brief}, indent=2))
    return 0


def cmd_lock_source(args: argparse.Namespace) -> int:
    session_dir = os.path.abspath(args.session_dir)
    brief_path = os.path.join(session_dir, "brief.json")
    brief = load_json(brief_path) if os.path.isfile(brief_path) else {}
    prod_a = dict(brief.get("product_a") or {})
    source_path = args.source_path or prod_a.get("source_path")
    if not source_path:
        raise SystemExit("--source-path is required (or initialize brief.json with --source-path first)")
    kind = args.kind or prod_a.get("kind") or "html_wireframe"
    label = args.label or prod_a.get("label") or ""
    self_ref = bool(args.self_reference or prod_a.get("self_reference", False))

    lock_meta = lock_source_artifact(
        session_dir=session_dir,
        source_path=source_path,
        kind=kind,
        label=label,
        self_reference=self_ref,
        git_commit=args.git_commit,
        force=args.force,
    )
    prod_a.update(
        {
            "kind": lock_meta["kind"],
            "label": lock_meta["label"],
            "self_reference": lock_meta["self_reference"],
            "source_path": lock_meta["source_path"],
            "locked_path": lock_meta["locked_path"],
            "entry_path": lock_meta["entry_path"],
            "sha256": lock_meta["sha256"],
            "git_commit": lock_meta.get("git_commit"),
            "locked_at": lock_meta["locked_at"],
        }
    )
    brief["product_a"] = prod_a
    brief["updated_at"] = utc_now_iso()
    if os.path.isfile(brief_path) or args.update_brief:
        brief.setdefault("schema_version", 1)
        brief.setdefault("created_at", brief["updated_at"])
        brief.setdefault("instructions", [])
        brief.setdefault("named_references", [])
        brief.setdefault("product_b_target", {})
        brief.setdefault("product_b_project", {})
        brief.setdefault("guidelines", [])
        save_json(brief_path, brief)
    print(json.dumps(lock_meta, indent=2))
    return 0


def cmd_save_guideline(args: argparse.Namespace) -> int:
    if args.content_file:
        with open(args.content_file, "r", encoding="utf-8") as fh:
            content = fh.read()
    elif args.content is not None:
        content = args.content
    else:
        content = sys.stdin.read()

    entry = save_guideline_page(
        guidelines_root=args.guidelines_root,
        platform=args.platform,
        version=args.version,
        title=args.title,
        url=args.url,
        content=content,
        ui_technology=args.ui_technology,
        slug=args.slug,
    )
    if args.session_dir:
        brief_path = os.path.join(os.path.abspath(args.session_dir), "brief.json")
        if os.path.isfile(brief_path):
            brief = load_json(brief_path)
            target_b = brief.get("product_b_target") or {}
            if not _guideline_matches_target(entry, target_b):
                raise ValueError(
                    f"Guideline ({entry['platform']} {entry['version']} {entry['ui_technology']}) "
                    f"does not match active brief target ({target_b.get('platform')} {target_b.get('version')} {target_b.get('ui_technology')})."
                )
            guidelines = [
                g
                for g in (brief.get("guidelines") or [])
                if isinstance(g, dict) and g.get("slug") != entry["slug"]
            ]
            guidelines.append(entry)
            brief["guidelines"] = guidelines
            brief["updated_at"] = utc_now_iso()
            save_json(brief_path, brief)
    print(json.dumps(entry, indent=2))
    return 0


def cmd_check_capabilities(args: argparse.Namespace) -> int:
    brief_path = args.brief or os.path.join(args.session_dir, "brief.json")
    brief = load_json(brief_path)
    raw_ws = args.workspace_dir or (brief.get("product_b_project") or {}).get("path") or os.getcwd()
    effective_ws = _nearest_existing_dir(raw_ws)
    res = check_session_capabilities(
        brief,
        workspace_dir=effective_ws,
        skip_live_doctor=args.skip_live_doctor,
    )
    brief["capabilities"] = res
    brief["updated_at"] = utc_now_iso()
    save_json(brief_path, brief)
    print(json.dumps(res, indent=2))
    return 0 if res["ready"] else 12


def cmd_show(args: argparse.Namespace) -> int:
    brief_path = args.brief or os.path.join(args.session_dir, "brief.json")
    print(json.dumps(load_json(brief_path), indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage internal session brief.json, locked source snapshots, versioned guidelines, and capability gates."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create or update <session_dir>/brief.json.")
    p_init.add_argument("--session-dir", default=".")
    p_init.add_argument("--brief", default=None)
    p_init.add_argument("--source-kind", choices=list(VALID_SOURCE_KINDS), default=None)
    p_init.add_argument("--source-platform", default=None, help="Runtime platform of a non-HTML source prototype/app (e.g. 'macOS AppKit', 'iOS Simulator').")
    p_init.add_argument("--source-label", default=None)
    p_init.add_argument("--source-path", default=None)
    p_init.add_argument("--self-reference", action="store_true")
    p_init.add_argument("--scenarios-path", default=None)
    p_init.add_argument("--instruction", action="append", default=[], help="Verbatim user instruction quote (repeatable, chronological).")
    p_init.add_argument("--instruction-file", action="append", default=[], help="UTF-8 file containing a verbatim user instruction quote (repeatable).")
    p_init.add_argument("--target-platform", default=None)
    p_init.add_argument("--target-version", default=None)
    p_init.add_argument("--ui-technology", default=None)
    p_init.add_argument("--target-label", default=None)
    p_init.add_argument("--project-path", default=None)
    p_init.add_argument("--created-from-scratch", action="store_true")
    p_init.add_argument("--scenario-launch-template", default=None)
    p_init.add_argument("--named-references-json", default=None)
    p_init.add_argument("--previous-session-dir", default=None)
    p_init.set_defaults(func=cmd_init)

    p_lock = sub.add_parser("lock-source", help="Copy and lock source artifact into <session_dir>/product-a/snapshot.")
    p_lock.add_argument("--session-dir", required=True)
    p_lock.add_argument("--source-path", default=None)
    p_lock.add_argument("--kind", choices=list(VALID_SOURCE_KINDS), default=None)
    p_lock.add_argument("--label", default="")
    p_lock.add_argument("--self-reference", action="store_true")
    p_lock.add_argument("--git-commit", default=None)
    p_lock.add_argument("--force", action="store_true", help="Allow replacing an existing divergent locked snapshot.")
    p_lock.add_argument("--update-brief", action="store_true")
    p_lock.set_defaults(func=cmd_lock_source)

    p_guide = sub.add_parser("save-guideline", help="Save retrieved vendor design guideline page with metadata and hash.")
    p_guide.add_argument("--guidelines-root", default=".auto-refine/guidelines")
    p_guide.add_argument("--session-dir", default=None)
    p_guide.add_argument("--platform", required=True)
    p_guide.add_argument("--version", default="current")
    p_guide.add_argument("--ui-technology", default="")
    p_guide.add_argument("--title", required=True)
    p_guide.add_argument("--url", required=True)
    p_guide.add_argument("--slug", default="")
    p_guide.add_argument("--content", default=None)
    p_guide.add_argument("--content-file", default=None)
    p_guide.set_defaults(func=cmd_save_guideline)

    p_cap = sub.add_parser("check-capabilities", help="Fail-closed driver and recorder check for source and target.")
    p_cap.add_argument("--session-dir", default=".")
    p_cap.add_argument("--brief", default=None)
    p_cap.add_argument("--workspace-dir", default=None)
    p_cap.add_argument("--skip-live-doctor", action="store_true", help="Preliminary check of tool presence and platform family only.")
    p_cap.set_defaults(func=cmd_check_capabilities)

    p_show = sub.add_parser("show", help="Print brief.json.")
    p_show.add_argument("--session-dir", default=".")
    p_show.add_argument("--brief", default=None)
    p_show.set_defaults(func=cmd_show)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
