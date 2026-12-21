"""Singleton per-project background report server lifecycle (`serve`, `ensure`, `status`, `stop`)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request

from _autorefine.report.hub_discovery import (
    DEFAULT_HOST,
    atomic_write_json,
    build_urls,
    default_log_path,
    default_port_for,
    default_state_path,
    discover_runs,
    is_pid_alive,
    is_port_bindable,
    pick_free_ephemeral_port,
    read_json_safe,
)
from _autorefine.report.hub_handler import ReportHubHandler, ReusableThreadingHTTPServer


def _resolve_serve_cli() -> str:
    cli = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "serve_reports.py"))
    return cli if os.path.isfile(cli) else os.path.abspath(__file__)


def probe_health(host: str, port: int, runs_root: str, timeout: float = 0.6) -> dict[str, Any] | None:
    req = urllib.request.Request(f"http://{host}:{port}/__health", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            payload = json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    if os.path.realpath(str(payload.get("runs_root", ""))) != os.path.realpath(runs_root):
        return None
    return payload


def run_server(
    runs_root: str,
    *,
    host: str = DEFAULT_HOST,
    port: int | None = None,
    state_file: str | None = None,
) -> int:
    """Run the foreground HTTP server until SIGINT/SIGTERM."""
    abs_runs = os.path.realpath(runs_root)
    os.makedirs(abs_runs, exist_ok=True)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))
    chosen_port = port if port is not None else default_port_for(abs_runs)

    httpd = ReusableThreadingHTTPServer(
        (host, chosen_port),
        ReportHubHandler,
        runs_root=abs_runs,
        state_file=abs_state,
    )
    bound_port = int(httpd.server_port)

    atomic_write_json(
        abs_state,
        {
            "pid": os.getpid(),
            "host": host,
            "port": bound_port,
            "runs_root": abs_runs,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )

    def _on_signal(_signum: int, _frame: Any) -> None:
        httpd._BaseServer__shutdown_request = True  # type: ignore[attr-defined]

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        httpd.serve_forever(poll_interval=0.25)
    finally:
        httpd.server_close()
        existing = read_json_safe(abs_state)
        if existing and existing.get("pid") == os.getpid():
            try:
                os.unlink(abs_state)
            except OSError:
                pass
    return 0


def ensure_server(
    runs_root: str,
    *,
    host: str = DEFAULT_HOST,
    port: int | None = None,
    state_file: str | None = None,
    session_id: str | None = None,
    wait_timeout: float = 5.0,
) -> dict[str, Any]:
    """Ensure a single background streaming server is running for `runs_root`."""
    abs_runs = os.path.realpath(runs_root)
    os.makedirs(abs_runs, exist_ok=True)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))

    existing = read_json_safe(abs_state)
    if existing:
        old_pid = existing.get("pid")
        old_port = existing.get("port")
        old_root = existing.get("runs_root")
        if (
            isinstance(old_pid, int)
            and isinstance(old_port, int)
            and is_pid_alive(old_pid)
            and os.path.realpath(str(old_root or "")) == abs_runs
            and (port is None or port == old_port)
        ):
            health = probe_health("127.0.0.1", old_port, abs_runs)
            if health is not None:
                return {
                    "running": True,
                    "reused": True,
                    "pid": old_pid,
                    "port": old_port,
                    "runs_root": abs_runs,
                    "state_file": abs_state,
                    "run_count": health.get("run_count", 0),
                    **build_urls(old_port, session_id=session_id),
                }

    probe_port = port if port is not None else default_port_for(abs_runs)
    health = probe_health("127.0.0.1", probe_port, abs_runs)
    if health is not None and isinstance(health.get("pid"), int):
        atomic_write_json(
            abs_state,
            {
                "pid": int(health["pid"]),
                "host": host,
                "port": probe_port,
                "runs_root": abs_runs,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        return {
            "running": True,
            "reused": True,
            "pid": int(health["pid"]),
            "port": probe_port,
            "runs_root": abs_runs,
            "state_file": abs_state,
            "run_count": health.get("run_count", 0),
            **build_urls(probe_port, session_id=session_id),
        }

    chosen_port = probe_port
    if port is None and not is_port_bindable(host, chosen_port):
        chosen_port = pick_free_ephemeral_port(host)

    if existing:
        try:
            os.unlink(abs_state)
        except OSError:
            pass

    log_path = default_log_path(abs_state)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                _resolve_serve_cli(),
                "serve",
                "--runs-root",
                abs_runs,
                "--host",
                host,
                "--port",
                str(chosen_port),
                "--state-file",
                abs_state,
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            close_fds=True,
        )

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        cur_state = read_json_safe(abs_state)
        live_port = int(cur_state["port"]) if cur_state and isinstance(cur_state.get("port"), int) else chosen_port
        if live_port > 0:
            health = probe_health("127.0.0.1", live_port, abs_runs, timeout=0.35)
            if health is not None:
                return {
                    "running": True,
                    "reused": False,
                    "pid": int(health.get("pid") or proc.pid),
                    "port": live_port,
                    "runs_root": abs_runs,
                    "state_file": abs_state,
                    "log_file": log_path,
                    "run_count": health.get("run_count", 0),
                    **build_urls(live_port, session_id=session_id),
                }
        time.sleep(0.05)

    raise RuntimeError(
        f"Failed to start serve_reports.py on {host}:{chosen_port} within {wait_timeout}s; check {log_path}"
    )


def server_status(
    runs_root: str,
    *,
    state_file: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Return status metadata for the per-project server."""
    abs_runs = os.path.realpath(runs_root)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))
    state = read_json_safe(abs_state)
    if state and isinstance(state.get("pid"), int) and isinstance(state.get("port"), int):
        pid, port = int(state["pid"]), int(state["port"])
        if is_pid_alive(pid):
            health = probe_health("127.0.0.1", port, abs_runs)
            if health is not None:
                return {
                    "running": True,
                    "pid": pid,
                    "port": port,
                    "runs_root": abs_runs,
                    "state_file": abs_state,
                    "run_count": health.get("run_count", 0),
                    **build_urls(port, session_id=session_id),
                }

    return {
        "running": False,
        "pid": None,
        "port": None,
        "runs_root": abs_runs,
        "state_file": abs_state,
        "run_count": len(discover_runs(abs_runs)),
    }


def stop_server(
    runs_root: str,
    *,
    state_file: str | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Stop the per-project server recorded in `state_file`."""
    abs_runs = os.path.realpath(runs_root)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))
    state = read_json_safe(abs_state)
    if not state or not isinstance(state.get("pid"), int):
        return {"stopped": False, "reason": "not_running", "state_file": abs_state}

    pid = int(state["pid"])
    if not is_pid_alive(pid):
        try:
            os.unlink(abs_state)
        except OSError:
            pass
        return {"stopped": False, "reason": "stale_state_removed", "pid": pid, "state_file": abs_state}

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and is_pid_alive(pid):
        time.sleep(0.05)

    if is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    try:
        os.unlink(abs_state)
    except OSError:
        pass
    return {"stopped": True, "pid": pid, "state_file": abs_state}
