"""Capture, probe compilation, doctor diagnostics, FIFO queueing, and frame-slicing package (Layer 2)."""

from __future__ import annotations

from _autorefine.capture.archive import archive_and_prune
from _autorefine.capture.frame_table import read_decoded_frame_table
from _autorefine.capture.integrity import check_input_events, check_stale_frame
from _autorefine.capture.ios_doctor import run_ios_doctor
from _autorefine.capture.ios_probe_build import build_ios_probe
from _autorefine.capture.ios_recorder import record_ios_case
from _autorefine.capture.macos_cluster import audit_cluster_sync, format_cluster_sync_table, rank_cluster_images
from _autorefine.capture.macos_doctor import run_doctor as run_macos_doctor
from _autorefine.capture.macos_probe_build import build_macos_probe, build_macos_recorder_app
from _autorefine.capture.macos_recorder import record_macos_case
from _autorefine.capture.queue_runner import ensure_queued
from _autorefine.capture.queue_store import host_machine_id
from _autorefine.capture.run_layout import init_session_and_run, load_project_config_defaults
from _autorefine.capture.single_app_scheduler import rebase_audit_plan
from _autorefine.capture.single_app_slicer import prepare_audit_jobs
from _autorefine.capture.staging import pack_workspace, unpack_workspace
from _autorefine.capture.timeline_analysis import analyze_timeline, extract_and_analyze_video

__all__ = [
    "analyze_timeline",
    "archive_and_prune",
    "audit_cluster_sync",
    "build_ios_probe",
    "build_macos_probe",
    "build_macos_recorder_app",
    "check_input_events",
    "check_stale_frame",
    "ensure_queued",
    "extract_and_analyze_video",
    "format_cluster_sync_table",
    "host_machine_id",
    "init_session_and_run",
    "load_project_config_defaults",
    "pack_workspace",
    "prepare_audit_jobs",
    "rank_cluster_images",
    "read_decoded_frame_table",
    "rebase_audit_plan",
    "record_ios_case",
    "record_macos_case",
    "run_ios_doctor",
    "run_macos_doctor",
    "unpack_workspace",
]
