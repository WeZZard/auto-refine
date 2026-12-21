"""In-process builders for sessions, behaviors, maps, and paired audits.

Builders call the real `_autorefine` APIs. They replace the bootstrap code that was
copied into almost every test, so each test only states what is special about it.
"""

from __future__ import annotations

import argparse
import os
from typing import Any

from _autorefine.audit import prepare_pair_jobs, reconcile_two_judges
from _autorefine.cli.refine_controller import build_parser as build_controller_parser
from _autorefine.common import save_json
from _autorefine.ledger import init_behaviors_file, record_app_observation, upsert_behavior
from _autorefine.map import init_exploration_map, upsert_path
from _autorefine.session import bootstrap_session_state, init_config_payload, init_or_update_brief

from tests.support.files import read_json, write_text
from tests.support.media import make_png

HOME_STEP = {
    "from_screen": "home",
    "to_screen": "home",
    "action": "Open",
    "accessibility_target": "window",
    "expected_outcome": "Home is shown",
}


def controller_args(*argv: str) -> argparse.Namespace:
    """Parse `refine_controller.py` arguments with the real parser, for session APIs that take a Namespace."""
    return build_controller_parser().parse_args(list(argv))


class SessionBuilder:
    """Creates session fixtures under one temporary root directory."""

    def __init__(self, root: str) -> None:
        self.root = root

    def path(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)

    # -- media -----------------------------------------------------------------

    def png(self, *parts: str, color: str = "green", size: str = "160x120") -> str:
        return make_png(self.path(*parts), color=color, size=size)

    def capture_dirs(self, scenario_id: str = "sc1") -> tuple[str, str]:
        """Create flat source and app capture folders with one frame each for `scenario_id`."""
        src = self.path("src")
        app = self.path("app")
        make_png(os.path.join(src, f"{scenario_id}.png"), color="green")
        make_png(os.path.join(app, f"{scenario_id}.png"), color="blue")
        return src, app

    # -- brief and behaviors ---------------------------------------------------

    def paired_session(
        self,
        name: str = "session",
        *,
        instructions: list[str] | None = None,
        source_kind: str = "html_wireframe",
        source_path: str | None = None,
        target_platform: str = "macOS",
        target_version: str = "27",
        ui_technology: str | None = None,
    ) -> str:
        """Create a session folder with `brief.json` and an empty `behaviors.json`; return its path."""
        session_dir = self.path(name)
        os.makedirs(session_dir, exist_ok=True)
        if source_path is None:
            source_path = write_text(self.path(f"{name}-wireframe.html"), "<h1>Wireframe</h1>\n")
        init_or_update_brief(
            os.path.join(session_dir, "brief.json"),
            source_kind=source_kind,
            source_path=source_path,
            self_reference=False,
            instructions=["Build a macOS app."] if instructions is None else instructions,
            target_platform=target_platform,
            target_version=target_version,
            ui_technology=ui_technology,
        )
        init_behaviors_file(os.path.join(session_dir, "behaviors.json"))
        return session_dir

    @staticmethod
    def behaviors_path(session_dir: str) -> str:
        return os.path.join(session_dir, "behaviors.json")

    def behavior(
        self,
        session_dir: str,
        behavior_id: str,
        *,
        frames: list[str],
        scenario_id: str = "sc1",
        pair_id: str | None = None,
        aspect: str = "composite",
        title: str = "Panel opens",
        given: str = "The home screen is visible.",
        when: str = "You click the device.",
        then_source: str = "The panel opens.",
    ) -> dict[str, Any]:
        if not os.path.isfile(self.behaviors_path(session_dir)):
            init_behaviors_file(self.behaviors_path(session_dir))
        return upsert_behavior(
            self.behaviors_path(session_dir),
            behavior_id=behavior_id,
            scenario_id=scenario_id,
            pair_id=pair_id,
            aspect=aspect,
            title=title,
            given=given,
            when=when,
            then_source=then_source,
            source_frames=frames,
        )

    def observation(self, session_dir: str, behavior_id: str, *, frames: list[str], then_app: str = "The panel opens.") -> None:
        record_app_observation(self.behaviors_path(session_dir), behavior_id=behavior_id, then_app=then_app, app_frames=frames)

    # -- paired audit ----------------------------------------------------------

    @staticmethod
    def prepare(session_dir: str, source_captures: str, app_captures: str) -> dict[str, Any]:
        return prepare_pair_jobs(session_dir=session_dir, source_captures_dir=source_captures, app_captures_dir=app_captures)

    def judged_ready(self, session_dir: str, behavior_id: str, source_captures: str, app_captures: str) -> dict[str, Any]:
        """Run blind observation and prepare judge prompts, so `behavior_id` can be reconciled."""
        self.prepare(session_dir, source_captures, app_captures)
        app_frame = os.path.join(app_captures, f"{self._scenario_of(session_dir, behavior_id)}.png")
        self.observation(session_dir, behavior_id, frames=[app_frame])
        return self.prepare(session_dir, source_captures, app_captures)

    def reconcile(self, session_dir: str, behavior_id: str, **verdicts: Any) -> dict[str, Any]:
        return reconcile_two_judges(behaviors_path=self.behaviors_path(session_dir), behavior_id=behavior_id, **verdicts)

    def _scenario_of(self, session_dir: str, behavior_id: str) -> str:
        for beh in read_json(self.behaviors_path(session_dir))["behaviors"]:
            if beh["behavior_id"] == behavior_id:
                return str(beh["scenario_id"])
        raise KeyError(behavior_id)

    # -- exploration map -------------------------------------------------------

    def exploration_map(self, map_path: str, *, with_home_path: bool = True) -> str:
        init_exploration_map(map_path, session_id="s", app_name="TestApp", platform="macOS", root_screen="home")
        if with_home_path:
            upsert_path(map_path, path_id="p1", title="Home", steps=[dict(HOME_STEP)])
        return map_path

    # -- project config and session lifecycle ----------------------------------

    def project(self, name: str = "repo") -> str:
        """Create a repository folder with a valid `.auto-refine/config.json`; return the config path."""
        config_path = self.path(name, ".auto-refine", "config.json")
        payload = init_config_payload(
            app_name="TestApp",
            platform="macOS 27 (AppKit)",
            target_devices="",
            hig_standard="",
            principles=["Follow macOS 27 HIG."],
            auditor_model="",
            auditor_reasoning_effort="",
            record_command=None,
            ui_test_command="true",
            full_test_command="true",
            static_check_command=None,
            deploy_command=None,
            ledger_path=None,
            ledger_target=None,
        )
        save_json(config_path, payload)
        return config_path

    def bootstrap(self, config_path: str, *extra: str, task: str = "task") -> dict[str, Any]:
        """Bootstrap a session in the repository that owns `config_path` and return the bootstrap payload."""
        repo = os.path.dirname(os.path.dirname(config_path))
        args = controller_args(
            "bootstrap-session",
            "--config", config_path,
            "--runs-root", os.path.join(repo, ".auto-refine", "runs"),
            "--task", task,
            *extra,
        )
        return bootstrap_session_state(args)
