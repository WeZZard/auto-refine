"""Fail-closed driver classification and capture capability verification (Web, macOS, iOS/iPadOS)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Any

from _autorefine.common import nearest_existing_dir, slugify, utc_now_iso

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
