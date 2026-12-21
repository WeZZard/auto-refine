"""Fail-closed platform runtime classification and capture capability verification."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Any

from _autorefine.common import nearest_existing_dir, slugify, utc_now_iso

SCRIPTS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

WEB_UI_TECHNOLOGIES = {"react", "vue", "svelte", "angular", "solid", "nextjs", "next.js", "vite", "dom", "html", "css"}
UNSUPPORTED_OS_TOKENS = ("android", "windows", "win32", "winui", "linux", "gtk", "flutter", "electron")


def classify_runtime_family(platform: str, ui_technology: str = "", kind: str = "") -> str:
    """
    Classify `(platform, ui_technology, kind)` into a capture capability family,
    evaluating `platform` before `ui_technology` so combinations like `Web` + `React`
    resolve cleanly to `web_html`.
    """
    k = (kind or "").strip().lower()
    if k in ("html_prototype", "html_wireframe"):
        return "web_html"

    p = (platform or "").strip().lower()
    tech = (ui_technology or "").strip().lower()
    combined = f"{p} {tech}".strip()

    if any(tok in combined for tok in UNSUPPORTED_OS_TOKENS):
        return "unsupported"

    if (
        p in ("web", "webapp", "web app")
        or any(tok in p for tok in ("web", "html", "playwright", "browser"))
        or (not p and tech in WEB_UI_TECHNOLOGIES)
    ):
        return "web_html"

    if "macos" in combined or "appkit" in combined or "catalyst" in combined or "mac os" in combined:
        return "macos"
    if "ipados" in combined or "ipad" in combined:
        return "ipados"
    if "ios" in combined or "iphone" in combined or "uikit" in combined:
        return "ios"
    if any(tok in tech for tok in ("playwright", "browser")) or tech in WEB_UI_TECHNOLOGIES:
        return "web_html"
    return "unsupported"


def canonical_platform_token(raw_platform: str, ui_technology: str = "") -> str:
    """Return canonical platform family token for target matching."""
    fam = classify_runtime_family(raw_platform, ui_technology=ui_technology)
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
            "family": "web_html",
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
                    "driver": "xcuitest",
                    "recorder": "record_ios_probe.py",
                    "doctor_exit_code": proc.returncode,
                    "reason": f"iOS/iPadOS capture preflight exited {proc.returncode}.",
                }
        return {"ready": True, "verified": not skip_live_doctor, "family": family, "driver": "xcuitest", "recorder": "record_ios_probe.py"}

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
            f"No hardware-input driver and synchronized screen recorder are available for target platform "
            f"'{platform_label}'. Tell the user and stop the process."
        ),
    }


def check_session_capabilities(
    brief: dict[str, Any],
    workspace_dir: str | None = None,
    skip_live_doctor: bool = False,
) -> dict[str, Any]:
    """Fail-closed capability check for both source artifact and target application."""
    prod_a = brief.get("product_a") or {}
    target_b = brief.get("product_b_target") or {}
    b_platform = str(target_b.get("platform") or "").strip()
    b_tech = str(target_b.get("ui_technology") or "").strip()
    b_label = f"{b_platform} {b_tech}".strip() or "unspecified"
    b_family = classify_runtime_family(b_platform, ui_technology=b_tech)
    b_res = _probe_platform_capability(b_family, b_label, workspace_dir=workspace_dir, skip_live_doctor=skip_live_doctor)

    if bool(prod_a.get("self_reference", True)):
        a_res = dict(b_res)
    else:
        a_kind = str(prod_a.get("kind") or "html_wireframe")
        a_plat = str(prod_a.get("platform") or a_kind)
        a_family = classify_runtime_family(a_plat, kind=a_kind)
        a_res = _probe_platform_capability(a_family, a_plat, workspace_dir=workspace_dir, skip_live_doctor=skip_live_doctor)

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
