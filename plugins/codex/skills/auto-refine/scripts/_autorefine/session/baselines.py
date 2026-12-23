"""Per-target committed baselines (`<product_root>/.auto-refine/baselines/<target>-<platform>.json`) and VCS-first incremental diff."""

from __future__ import annotations

import os
import subprocess
from typing import Any

from _autorefine.common import ensure_auto_refine_gitignore, load_json, save_json, sha256_file, slugify, utc_now_iso
from _autorefine.ledger import summarize_behaviors, summarize_defects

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
