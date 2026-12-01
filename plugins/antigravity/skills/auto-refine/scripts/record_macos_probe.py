#!/usr/bin/env python3
"""
Synchronized macOS screen capture, AppKit probe injection, and run layout helper.

Writes the standard `auto-refine` capture structure under `.auto-refine/runs/`:
  <task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>/run-<N>/cases/<case_id>/

Primary recording backend is `cua-driver` ScreenCaptureKit (`SCRecordingOutput`
via `cua-driver mcp` `start_recording` / `stop_recording`), with optional local
`/usr/sbin/screencapture -v` fallback, anchored to `CLOCK_UPTIME_RAW` to align
with `AutoRefineMacContinuityProbe.m` (`CACurrentMediaTime()`).
"""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import record_ios_probe  # noqa: E402


DEFAULT_CUA_CLOCK_OFFSET_SEC = 0.0
NATIVE_RECORDER_BACKEND = "native-sck"


class CuaDriverMcpClient:
    """Minimal synchronous stdio JSON-RPC client for `cua-driver mcp`."""

    def __init__(self, executable: str = "cua-driver") -> None:
        self.executable = executable
        self.proc = subprocess.Popen(
            [executable, "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._next_id = 1
        self._initialize()

    def _next_req_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None
        assert self.proc.stdout is not None
        rid = self._next_req_id()
        payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

        while True:
            line = self.proc.stdout.readline()
            if not line:
                stderr_out = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(
                    f"cua-driver mcp closed stdout unexpectedly (rc={self.proc.poll()}, stderr={stderr_out!r})"
                )
            s = line.strip()
            if not s:
                continue
            msg = json.loads(s)
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"cua-driver mcp error on {method}: {msg['error']}")
                return msg

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self.proc.stdin is not None
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def _initialize(self) -> None:
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "auto-refine-macos-recorder", "version": "1.0"},
            },
        )
        self._notify("notifications/initialized")

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        resp = self._rpc("tools/call", {"name": name, "arguments": arguments})
        result = resp.get("result", {})
        if result.get("isError"):
            raise RuntimeError(f"cua-driver tool {name} returned error: {result}")
        return result

    def close(self) -> None:
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except OSError:
            pass
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)


def has_screen_capture_permission() -> bool:
    """Return True when the current process holds macOS Screen Recording permission."""
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        preflight = cg.CGPreflightScreenCaptureAccess
        preflight.restype = ctypes.c_bool
        return bool(preflight())
    except (OSError, AttributeError):
        return False


def ensure_native_recorder_binary() -> str:
    """Compile (if stale) and return the cached `AutoRefineMacRecorder` binary path."""
    import build_macos_probe  # local module in core/scripts

    info = build_macos_probe.build_macos_recorder()
    return str(info["binary_path"])


def is_cua_driver_available(executable: str = "cua-driver") -> bool:
    """Return True when `cua-driver` is on PATH and reports a running daemon."""
    if shutil.which(executable) is None:
        return False
    proc = subprocess.run(
        [executable, "status"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def select_recorder(requested: str = "auto", cua_executable: str = "cua-driver") -> str:
    """Resolve `auto` to `native-sck` when permitted, else `cua-driver`, else `screencapture`."""
    req = requested.strip().lower()
    if req in (NATIVE_RECORDER_BACKEND, "cua-driver", "screencapture"):
        return req
    if req != "auto":
        raise ValueError(f"Unsupported recorder backend: {requested}")
    if has_screen_capture_permission():
        return NATIVE_RECORDER_BACKEND
    return "cua-driver" if is_cua_driver_available(cua_executable) else "screencapture"


def compute_cua_record_start_media_time(
    t_before_start: float,
    t_after_start: float,
    clock_offset_sec: float = DEFAULT_CUA_CLOCK_OFFSET_SEC,
) -> float:
    """
    Estimate `CLOCK_UPTIME_RAW` of frame 0 from `start_recording` brackets
    plus empirically calibrated ScreenCaptureKit startup offset.
    """
    _ = t_before_start
    return float(t_after_start) + float(clock_offset_sec)


def record_macos_case(
    run_dir: str,
    case_id: str,
    command: list[str],
    recorder: str = "auto",
    cua_executable: str = "cua-driver",
    probe_dylib: str | None = None,
    auto_build_probe: bool = False,
    probe_mode: str = "direct",
    settle_after_sec: float = 0.25,
    lead_in_sec: float = 0.20,
    clock_offset_sec: float = DEFAULT_CUA_CLOCK_OFFSET_SEC,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Record one macOS UI test case into `<run_dir>/cases/<case_id>/` using either
    `cua-driver` (ScreenCaptureKit) or local `screencapture -v`, injecting the
    `AutoRefineMacContinuityProbe` dylib and registering `run_manifest.json`.
    """
    if not command:
        raise ValueError("A target command is required after `--`.")

    run_abs = os.path.abspath(run_dir)
    case_slug = record_ios_probe.slugify(case_id, "case")
    case_dir = os.path.join(run_abs, "cases", case_slug)
    os.makedirs(case_dir, exist_ok=True)

    video_path = os.path.join(case_dir, "video.mp4")
    meta_path = os.path.join(case_dir, "recording_meta.json")
    probe_log_path = os.path.join(case_dir, "probe.jsonl")
    test_log_path = os.path.join(case_dir, "test.log")
    cua_rec_dir = os.path.join(case_dir, "cua_recording")

    resolved_dylib: str | None = os.path.abspath(probe_dylib) if probe_dylib else None
    if auto_build_probe and not resolved_dylib:
        import build_macos_probe  # local module in core/scripts

        info = build_macos_probe.build_macos_probe()
        resolved_dylib = str(info["dylib_path"])

    for stale in (probe_log_path, video_path, meta_path):
        if os.path.exists(stale) or os.path.islink(stale):
            os.remove(stale)
    if os.path.isdir(cua_rec_dir):
        shutil.rmtree(cua_rec_dir, ignore_errors=True)

    backend = select_recorder(recorder, cua_executable=cua_executable)

    cmd_env = os.environ.copy()
    if extra_env:
        cmd_env.update(extra_env)
    cmd_env["AUTO_REFINE_CASE_ID"] = case_slug
    cmd_env["AUTO_REFINE_CASE_DIR"] = case_dir
    if resolved_dylib and probe_mode != "off":
        cmd_env["AUTO_REFINE_PROBE_DYLIB"] = resolved_dylib
        cmd_env["AUTO_REFINE_PROBE_LOG"] = probe_log_path
        if probe_mode == "direct":
            existing_dyld = cmd_env.get("DYLD_INSERT_LIBRARIES", "").strip()
            cmd_env["DYLD_INSERT_LIBRARIES"] = (
                f"{resolved_dylib}:{existing_dyld}" if existing_dyld else resolved_dylib
            )

    t_before_start = 0.0
    t_after_start = 0.0
    t_before_stop = 0.0
    t_after_stop = 0.0
    record_start_media_time = 0.0
    cmd_proc: subprocess.CompletedProcess[str]
    recorder_notes: dict[str, Any] = {}

    if backend == NATIVE_RECORDER_BACKEND:
        native_bin = ensure_native_recorder_binary()
        t_before_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        rec_proc = subprocess.Popen(
            [native_bin, video_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        assert rec_proc.stdout is not None
        handshake_line = rec_proc.stdout.readline().strip()
        t_after_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)

        early_rc = rec_proc.poll()
        if not handshake_line or early_rc is not None:
            if rec_proc.poll() is None:
                rec_proc.terminate()
                try:
                    rec_proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    rec_proc.kill()
                    rec_proc.wait(timeout=2.0)
            err_tail = rec_proc.stderr.read().strip() if rec_proc.stderr else ""
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} failed Frame-0 startup handshake "
                f"(rc={rec_proc.poll()}, line={handshake_line!r}, stderr={err_tail!r})"
            )

        try:
            ack_payload = json.loads(handshake_line)
        except ValueError as exc:
            rec_proc.terminate()
            rec_proc.wait(timeout=5.0)
            raise RuntimeError(f"Invalid {NATIVE_RECORDER_BACKEND} handshake JSON: {handshake_line!r}") from exc

        if ack_payload.get("event") != "recording_started" or "frame0_media_time" not in ack_payload:
            rec_proc.terminate()
            rec_proc.wait(timeout=5.0)
            raise RuntimeError(f"Unexpected {NATIVE_RECORDER_BACKEND} handshake payload: {ack_payload!r}")

        frame0_media = float(ack_payload["frame0_media_time"])
        if not (t_before_start - 0.1 <= frame0_media <= t_after_start + 0.1):
            rec_proc.terminate()
            rec_proc.wait(timeout=5.0)
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} Frame-0 timestamp {frame0_media} outside handshake bracket "
                f"[{t_before_start}, {t_after_start}]"
            )
        record_start_media_time = frame0_media
        recorder_notes["handshake"] = ack_payload

        if lead_in_sec > 0.0:
            time.sleep(lead_in_sec)

        cmd_proc = subprocess.run(
            command,
            env=cmd_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )

        if settle_after_sec > 0.0:
            time.sleep(settle_after_sec)

        early_stop_rc = rec_proc.poll()
        if early_stop_rc is not None:
            err_tail = rec_proc.stderr.read().strip() if rec_proc.stderr else ""
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} exited unexpectedly before SIGINT (rc={early_stop_rc}, stderr={err_tail!r})"
            )

        t_before_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        rec_proc.send_signal(signal.SIGINT)
        try:
            stop_rc = rec_proc.wait(timeout=15.0)
        except subprocess.TimeoutExpired as exc:
            rec_proc.terminate()
            rec_proc.wait(timeout=5.0)
            raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} timed out finalizing {video_path}") from exc
        t_after_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        err_tail = rec_proc.stderr.read().strip() if rec_proc.stderr else ""
        recorder_notes["native_stderr"] = err_tail
        if stop_rc != 0:
            raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} failed on stop (rc={stop_rc}, stderr={err_tail!r})")
    elif backend == "cua-driver":
        os.makedirs(cua_rec_dir, exist_ok=True)
        client = CuaDriverMcpClient(executable=cua_executable)
        try:
            t_before_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
            start_res = client.call_tool(
                "start_recording",
                {"output_dir": cua_rec_dir, "record_video": True},
            )
            t_after_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
            sc = start_res.get("structuredContent") or {}
            if not sc.get("video_active"):
                raise RuntimeError(f"cua-driver start_recording did not activate video: {start_res}")
            recorder_notes["start_structured"] = sc

            record_start_media_time = compute_cua_record_start_media_time(
                t_before_start=t_before_start,
                t_after_start=t_after_start,
                clock_offset_sec=clock_offset_sec,
            )

            if lead_in_sec > 0.0:
                time.sleep(lead_in_sec)

            cmd_proc = subprocess.run(
                command,
                env=cmd_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )

            if settle_after_sec > 0.0:
                time.sleep(settle_after_sec)

            t_before_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
            stop_res = client.call_tool("stop_recording", {})
            t_after_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
            stop_sc = stop_res.get("structuredContent") or {}
            recorder_notes["stop_structured"] = stop_sc
        finally:
            client.close()

        raw_video = os.path.join(cua_rec_dir, "recording.mp4")
        if not os.path.isfile(raw_video) or os.path.getsize(raw_video) == 0:
            raise RuntimeError(f"cua-driver recording.mp4 missing or empty in {cua_rec_dir}: {recorder_notes}")
        shutil.copy2(raw_video, video_path)
    else:
        # Fallback: local `/usr/sbin/screencapture -v` recording.
        rec_cmd = ["/usr/sbin/screencapture", "-v", "-x", video_path]
        t_before_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        rec_proc = subprocess.Popen(
            rec_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.35)
        t_after_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        record_start_media_time = t_after_start + float(clock_offset_sec)

        if lead_in_sec > 0.0:
            time.sleep(lead_in_sec)

        cmd_proc = subprocess.run(
            command,
            env=cmd_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )

        if settle_after_sec > 0.0:
            time.sleep(settle_after_sec)

        t_before_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        if rec_proc.poll() is None:
            rec_proc.send_signal(signal.SIGINT)
            try:
                _, stderr_data = rec_proc.communicate(timeout=15.0)
            except subprocess.TimeoutExpired:
                rec_proc.terminate()
                _, stderr_data = rec_proc.communicate(timeout=5.0)
        else:
            _, stderr_data = rec_proc.communicate(timeout=2.0)
        t_after_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        recorder_notes["screencapture_stderr"] = stderr_data

    with open(test_log_path, "w", encoding="utf-8") as fh:
        fh.write(cmd_proc.stdout or "")

    if not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
        raise RuntimeError(f"Recorded video is missing or empty ({video_path}); details={recorder_notes}")

    rec_meta = {
        "case_id": case_slug,
        "platform": "macos",
        "recorder": backend,
        "clock_domain": "CLOCK_UPTIME_RAW",
        "t_request_media_time": t_before_start,
        "record_start_media_time": record_start_media_time,
        "t_ack_media_time": t_after_start,
        "clock_offset_sec": clock_offset_sec,
        "t_before_start": t_before_start,
        "t_after_start": t_after_start,
        "t_before_stop": t_before_stop,
        "t_after_stop": t_after_stop,
        "video_file": "video.mp4",
        "probe_enabled": bool(resolved_dylib and probe_mode != "off"),
        "probe_mode": probe_mode,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(rec_meta, fh, indent=2)
        fh.write("\n")

    rel_case = os.path.join("cases", case_slug)
    case_entry: dict[str, Any] = {
        "case_id": case_slug,
        "exit_code": cmd_proc.returncode,
        "video": os.path.join(rel_case, "video.mp4"),
        "recording_meta": os.path.join(rel_case, "recording_meta.json"),
        "test_log": os.path.join(rel_case, "test.log"),
        "probe_log": os.path.join(rel_case, "probe.jsonl") if os.path.isfile(probe_log_path) else None,
    }

    manifest = record_ios_probe._load_or_init_manifest(run_abs, platform="macos", udid=backend)
    cases = [c for c in manifest.get("cases", []) if c.get("case_id") != case_slug]
    cases.append(case_entry)
    manifest["cases"] = cases
    with open(os.path.join(run_abs, "run_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    return {
        "run_dir": run_abs,
        "case": case_entry,
        "recorder": backend,
        "record_start_media_time": record_start_media_time,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Manage isolated auto-refine session directories and synchronized macOS capture."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-session", help="Initialize or advance a session directory to run-N.")
    p_init.add_argument("--runs-root", default=os.path.join(".auto-refine", "runs"))
    p_init.add_argument("--session-dir", default=None, help="Existing session dir to allocate next run-N in.")
    p_init.add_argument("--task", required=True, help="Task name slug source.")
    p_init.add_argument("--product", required=True, help="Product or target name.")
    p_init.add_argument("--platform", default="macos", help="Target platform (default: macos).")
    p_init.add_argument("--tz", default="UTC", help="Timezone for session ID timestamp (default: UTC).")
    p_init.add_argument("--device", default="pilot-macos27", help="Optional host/VM device label.")

    p_rec = sub.add_parser("record-case", help="Record one macOS UI case into run-N/cases/<case_id>/.")
    p_rec.add_argument("--run-dir", required=True, help="Target run-N directory path.")
    p_rec.add_argument("--case-id", required=True, help="Test case identifier.")
    p_rec.add_argument(
        "--recorder",
        default="auto",
        choices=["auto", NATIVE_RECORDER_BACKEND, "cua-driver", "screencapture"],
    )
    p_rec.add_argument("--cua-executable", default="cua-driver", help="Path/name of cua-driver executable.")
    p_rec.add_argument("--probe-dylib", default=None, help="Optional path to AutoRefineMacContinuityProbe.dylib.")
    p_rec.add_argument("--auto-build-probe", action="store_true", help="Compile/cache the macOS probe dylib.")
    p_rec.add_argument(
        "--probe-mode",
        default="direct",
        choices=["direct", "harness", "off"],
        help="direct exports DYLD_INSERT_LIBRARIES to command; harness sets AUTO_REFINE_PROBE_DYLIB/LOG only.",
    )
    p_rec.add_argument("--settle-after", type=float, default=0.25, help="Seconds to wait after exit before stop.")
    p_rec.add_argument("--lead-in", type=float, default=0.20, help="Seconds to wait after recording start.")
    p_rec.add_argument(
        "--clock-offset-sec",
        type=float,
        default=DEFAULT_CUA_CLOCK_OFFSET_SEC,
        help="Calibrated offset added to t_after_start for CLOCK_UPTIME_RAW alignment.",
    )
    p_rec.add_argument("command", nargs=argparse.REMAINDER, help="Target command prefixed with `--`.")

    args = parser.parse_args()
    if args.cmd == "init-session":
        manifest = record_ios_probe.init_session_and_run(
            runs_root=args.runs_root,
            task=args.task,
            product=args.product,
            platform=args.platform,
            tz_name=args.tz,
            session_dir=args.session_dir,
            device=args.device,
        )
        print(json.dumps(manifest, indent=2))
        return 0

    if args.cmd == "record-case":
        cmd = list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("record-case requires a target command after `--`.")
        res = record_macos_case(
            run_dir=args.run_dir,
            case_id=args.case_id,
            command=cmd,
            recorder=args.recorder,
            cua_executable=args.cua_executable,
            probe_dylib=args.probe_dylib,
            auto_build_probe=args.auto_build_probe,
            probe_mode=args.probe_mode,
            settle_after_sec=args.settle_after,
            lead_in_sec=args.lead_in,
            clock_offset_sec=args.clock_offset_sec,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["case"]["exit_code"] == 0 else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
