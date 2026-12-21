"""Synchronized macOS ScreenCaptureKit recording over `AF_UNIX` control socket with Frame-0 handshake."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import signal
import socket
import subprocess
import time
from typing import Any
import uuid

from _autorefine.capture.macos_doctor import has_screen_capture_permission
from _autorefine.capture.macos_probe_build import build_macos_probe
from _autorefine.capture.macos_signature import NATIVE_RECORDER_BACKEND, resolve_recorder_app_path
from _autorefine.capture.run_layout import has_valid_probe_init, load_or_init_manifest
from _autorefine.common.slugs import slugify


def _create_control_socket() -> tuple[socket.socket, str]:
    sock_path = f"/tmp/ar-rec-{os.getpid()}-{uuid.uuid4().hex[:8]}.sock"
    if len(sock_path.encode("utf-8")) >= 104:
        raise RuntimeError(f"Control socket path exceeds macOS sun_path limit: {sock_path!r}")
    if os.path.lexists(sock_path):
        os.unlink(sock_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(sock_path)
        srv.listen(1)
    except Exception:
        srv.close()
        if os.path.lexists(sock_path):
            os.unlink(sock_path)
        raise
    return srv, sock_path


def _recv_json_line(conn: socket.socket, buf: bytearray, deadline: float, label: str) -> dict[str, Any]:
    while b"\n" not in buf:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise TimeoutError(f"Timed out waiting for {label}")
        conn.settimeout(remaining)
        chunk = conn.recv(4096)
        if not chunk:
            raise EOFError(f"Recorder closed control socket unexpectedly while waiting for {label}")
        buf.extend(chunk)
    nl_idx = buf.index(b"\n")
    raw_line = bytes(buf[:nl_idx]).decode("utf-8", errors="replace").strip()
    del buf[: nl_idx + 1]
    if not raw_line:
        raise ValueError(f"Empty JSON control line received for {label}")
    return json.loads(raw_line)


def _terminate_recorder_pid(pid: int | None) -> None:
    if isinstance(pid, int) and pid > 0:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def record_macos_case(
    run_dir: str,
    case_id: str,
    command: list[str],
    probe_dylib: str | None = None,
    auto_build_probe: bool = False,
    probe_mode: str = "direct",
    settle_after_sec: float = 0.25,
    lead_in_sec: float = 0.20,
    startup_timeout_sec: float = 15.0,
    extra_env: dict[str, str] | None = None,
    recorder_app: str | None = None,
) -> dict[str, Any]:
    """Record one macOS UI test case into `<run_dir>/cases/<case_id>/` using `AutoRefineMacRecorder.app`."""
    if not command:
        raise ValueError("A target command is required after `--`.")

    resolved_app = resolve_recorder_app_path(recorder_app)
    if not has_screen_capture_permission(resolved_app):
        raise RuntimeError(
            f"macOS Screen Recording permission is required for '{resolved_app}' "
            "(AutoRefineMacRecorder). Grant Screen Recording permission to AutoRefineMacRecorder "
            "in System Settings > Privacy & Security > Screen & System Audio Recording, "
            "or pre-bake it into the macOS VM image."
        )

    if probe_mode not in ("direct", "harness", "off"):
        raise ValueError(f"Unsupported probe mode: {probe_mode}")

    run_abs = os.path.abspath(run_dir)
    case_slug = slugify(case_id, "case")
    case_dir = os.path.join(run_abs, "cases", case_slug)
    os.makedirs(case_dir, exist_ok=True)

    video_path = os.path.join(case_dir, "video.mp4")
    meta_path = os.path.join(case_dir, "recording_meta.json")
    probe_log_path = os.path.join(case_dir, "probe.jsonl")
    test_log_path = os.path.join(case_dir, "test.log")

    resolved_dylib: str | None = os.path.abspath(probe_dylib) if probe_dylib else None
    if auto_build_probe and not resolved_dylib:
        info = build_macos_probe()
        resolved_dylib = str(info["dylib_path"])

    for stale in (probe_log_path, video_path, meta_path):
        if os.path.exists(stale) or os.path.islink(stale):
            os.remove(stale)

    probe_active = bool(resolved_dylib and probe_mode != "off")
    cmd_env = os.environ.copy()
    if extra_env:
        cmd_env.update(extra_env)
    cmd_env["AUTO_REFINE_CASE_ID"] = case_slug
    cmd_env["AUTO_REFINE_CASE_DIR"] = case_dir
    if probe_active:
        assert resolved_dylib is not None
        cmd_env["AUTO_REFINE_PROBE_DYLIB"] = resolved_dylib
        cmd_env["AUTO_REFINE_PROBE_LOG"] = probe_log_path
        if probe_mode == "direct":
            existing_dyld = cmd_env.get("DYLD_INSERT_LIBRARIES", "").strip()
            cmd_env["DYLD_INSERT_LIBRARIES"] = (
                f"{resolved_dylib}:{existing_dyld}" if existing_dyld else resolved_dylib
            )

    recorder_notes: dict[str, Any] = {}
    server_sock, sock_path = _create_control_socket()
    conn: socket.socket | None = None
    rx_buf = bytearray()
    recorder_pid: int | None = None
    stop_completed = False

    try:
        deadline = time.monotonic() + max(0.01, float(startup_timeout_sec))
        server_sock.settimeout(max(0.01, deadline - time.monotonic()))
        t_before_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        launch_res = subprocess.run(
            ["open", "-n", "-g", resolved_app, "--args", "--output", video_path, "--control-socket", sock_path],
            capture_output=True,
            text=True,
            check=False,
        )
        if launch_res.returncode != 0:
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} LaunchServices open failed "
                f"(rc={launch_res.returncode}, stderr={launch_res.stderr.strip()!r})"
            )

        try:
            conn, _ = server_sock.accept()
            ack_payload = _recv_json_line(conn, rx_buf, deadline, "Frame-0 startup handshake")
        except (TimeoutError, socket.timeout, EOFError, ValueError, OSError) as exc:
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} failed Frame-0 startup handshake ({type(exc).__name__}: {exc})"
            ) from exc

        t_after_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        if isinstance(ack_payload.get("pid"), int):
            recorder_pid = int(ack_payload["pid"])
        if ack_payload.get("event") == "error":
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} failed to start capture: {ack_payload.get('message', 'unknown error')}"
            )
        if ack_payload.get("event") != "recording_started" or "frame0_media_time" not in ack_payload:
            raise RuntimeError(f"Unexpected {NATIVE_RECORDER_BACKEND} handshake payload: {ack_payload!r}")

        frame0_media = float(ack_payload["frame0_media_time"])
        if not (t_before_start - 0.1 <= frame0_media <= t_after_start + 0.1):
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} Frame-0 timestamp {frame0_media} outside handshake bracket "
                f"[{t_before_start}, {t_after_start}]"
            )
        record_start_media_time = frame0_media
        recorder_notes["handshake"] = ack_payload

        if lead_in_sec > 0.0:
            time.sleep(lead_in_sec)

        cmd_proc = subprocess.run(
            command, env=cmd_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False
        )
        with open(test_log_path, "w", encoding="utf-8") as fh:
            fh.write(cmd_proc.stdout or "")

        if settle_after_sec > 0.0:
            time.sleep(settle_after_sec)

        t_before_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        try:
            assert conn is not None
            conn.sendall(b"stop\n")
            stop_payload = _recv_json_line(conn, rx_buf, time.monotonic() + 15.0, "recording_stopped confirmation")
        except (TimeoutError, socket.timeout, EOFError, ValueError, OSError) as exc:
            raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} failed on stop ({type(exc).__name__}: {exc})") from exc
        t_after_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        stop_completed = True
        recorder_notes["stop"] = stop_payload

        if stop_payload.get("event") != "recording_stopped" or stop_payload.get("ok") is not True:
            raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} failed finalizing {video_path}: {stop_payload!r}")
    finally:
        if not stop_completed and recorder_pid is not None:
            _terminate_recorder_pid(recorder_pid)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        try:
            server_sock.close()
        except OSError:
            pass
        if os.path.lexists(sock_path):
            try:
                os.unlink(sock_path)
            except OSError:
                pass

    if not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
        raise RuntimeError(f"Recorded video is missing or empty ({video_path}); details={recorder_notes}")

    if probe_active and not has_valid_probe_init(probe_log_path):
        raise RuntimeError(
            f"Probe was enabled (mode={probe_mode}) for case '{case_slug}', "
            f"but '{probe_log_path}' (AUTO_REFINE_PROBE_LOG) is missing a valid probe_init event. "
            f"Verify DYLD_INSERT_LIBRARIES and AUTO_REFINE_PROBE_LOG forwarding, and inspect '{test_log_path}'."
        )

    rec_meta = {
        "case_id": case_slug,
        "platform": "macos",
        "recorder": NATIVE_RECORDER_BACKEND,
        "recorder_app": resolved_app,
        "target_fps": 60,
        "clock_domain": "CLOCK_UPTIME_RAW",
        "t_request_media_time": t_before_start,
        "record_start_media_time": record_start_media_time,
        "t_ack_media_time": t_after_start,
        "t_before_start": t_before_start,
        "t_after_start": t_after_start,
        "t_before_stop": t_before_stop,
        "t_after_stop": t_after_stop,
        "video_file": "video.mp4",
        "probe_enabled": probe_active,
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

    manifest = load_or_init_manifest(run_abs, platform="macos", udid=NATIVE_RECORDER_BACKEND)
    cases = [c for c in manifest.get("cases", []) if c.get("case_id") != case_slug]
    cases.append(case_entry)
    manifest["cases"] = cases
    with open(os.path.join(run_abs, "run_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    return {
        "run_dir": run_abs,
        "case": case_entry,
        "recorder": NATIVE_RECORDER_BACKEND,
        "recorder_app": resolved_app,
        "record_start_media_time": record_start_media_time,
    }
