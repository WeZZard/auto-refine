"""Offline comparison report builder, source-alignment renderer, and streaming report hub (Layer 3)."""

from __future__ import annotations

from _autorefine.report.builder import (
    build_report,
    render_offline_html,
    render_summary_markdown,
    write_latest_pointer,
)
from _autorefine.report.graph_layout import compute_layered_graph_layout
from _autorefine.report.hub_daemon import ensure_server, run_server, server_status, stop_server
from _autorefine.report.hub_discovery import (
    DEFAULT_HOST,
    default_log_path,
    default_port_for,
    default_state_path,
    detect_lan_urls,
    discover_runs,
)
from _autorefine.report.hub_handler import ReportHubHandler, ReusableThreadingHTTPServer, render_hub_html
from _autorefine.report.source_alignment import (
    escape_markdown_cell,
    inject_source_html,
    package_source_context,
    render_defect_three_way_table,
    render_markdown_sections,
    sanitize_display_label,
)

__all__ = [
    "DEFAULT_HOST",
    "ReportHubHandler",
    "ReusableThreadingHTTPServer",
    "build_report",
    "compute_layered_graph_layout",
    "default_log_path",
    "default_port_for",
    "default_state_path",
    "detect_lan_urls",
    "discover_runs",
    "ensure_server",
    "escape_markdown_cell",
    "inject_source_html",
    "package_source_context",
    "render_defect_three_way_table",
    "render_hub_html",
    "render_markdown_sections",
    "render_offline_html",
    "render_summary_markdown",
    "run_server",
    "sanitize_display_label",
    "server_status",
    "stop_server",
    "write_latest_pointer",
]
