"""Capture, probe compilation, doctor diagnostics, FIFO queueing, and frame-slicing package (Layer 2)."""

from __future__ import annotations

from _autorefine.capture.slicer import read_decoded_frame_table
from _autorefine.capture.integrity import RunManifestStore, check_input_events, check_stale_frame
from _autorefine.capture.probe import run_ios_doctor
from _autorefine.capture.probe import build_ios_probe
from _autorefine.capture.probe import record_ios_case
from _autorefine.capture.probe import run_doctor as run_macos_doctor
from _autorefine.capture.probe import build_macos_probe, build_macos_recorder_app
from _autorefine.capture.probe import record_macos_case
from _autorefine.capture.work_queue import ensure_queued
from _autorefine.capture.work_queue import host_machine_id
from _autorefine.capture.probe import init_session_and_run, load_project_config_defaults
from _autorefine.capture.slicer import rebase_audit_plan
from _autorefine.capture.slicer import prepare_audit_jobs
from _autorefine.capture.staging import pack_workspace, unpack_workspace

__all__ = [
    "RunManifestStore",
    "build_ios_probe",
    "build_macos_probe",
    "build_macos_recorder_app",
    "check_input_events",
    "check_stale_frame",
    "ensure_queued",
    "host_machine_id",
    "init_session_and_run",
    "load_project_config_defaults",
    "pack_workspace",
    "prepare_audit_jobs",
    "read_decoded_frame_table",
    "rebase_audit_plan",
    "record_ios_case",
    "record_macos_case",
    "run_ios_doctor",
    "run_macos_doctor",
    "unpack_workspace",
]
