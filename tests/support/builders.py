"""In-process builders for sessions, embedded edge behaviors, defects, v3 maps, and paired audits.

Builders call the real `_autorefine` APIs so each test only states what is special about it.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from _autorefine.audit import prepare_pair_jobs, reconcile_two_judges
from _autorefine.exploration_map import (
    ExplorationMap,
    init_exploration_map,
    load_map,
    record_app_observation,
    upsert_behavior,
    upsert_edge,
    upsert_node,
)
from _autorefine.ledgers import init_defects_file, record_defect
from _autorefine.primitives import save_json
from _autorefine.session import bootstrap_session_state, build_controller_parser, init_config_payload, init_or_update_brief

from tests.support.files import read_json, write_text
from tests.support.media import make_png


def controller_args(*argv: str) -> argparse.Namespace:
    """Parse `refine_controller.py` arguments with the real parser, for session APIs that take a Namespace."""
    return build_controller_parser().parse_args(list(argv))


def quality_vote(check: dict[str, Any], verdict: str = "PASS") -> dict[str, Any]:
    """Build a complete vote for one prepared check, including the staged frame names."""
    frames = check["frames"]
    return {
        "item_id": check["item_id"], "check_type": check["check_type"],
        "evidence_revision": check["evidence_revision"], "verdict": verdict,
        "note": f"Inspected the inspector in {frames[-1]}.",
        "findings": [
            {"frame": name, "verdict": "PASS" if verdict == "inconclusive" else verdict, "note": "Panel visible."}
            for name in frames
        ],
        "annotations": [{"x": .4, "y": .3, "w": .2, "h": .1, "label": "Clipped title"}] if verdict == "FAIL" else [],
    }


class SessionBuilder:
    """Creates session fixtures under one temporary root directory."""

    def __init__(self, root: str) -> None:
        self.root = root

    def path(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)

    # -- media -----------------------------------------------------------------

    def png(self, *parts: str, color: str = "green", size: str = "160x120") -> str:
        return make_png(self.path(*parts), color=color, size=size)

    def capture_dirs(self, edge_id: str = "e1") -> tuple[str, str]:
        """Create flat source and app capture folders with one frame each for `edge_id`."""
        src = self.path("src")
        app = self.path("app")
        make_png(os.path.join(src, f"{edge_id}.png"), color="green")
        make_png(os.path.join(app, f"{edge_id}.png"), color="blue")
        return src, app

    # -- brief, exploration map, and embedded behaviors ------------------------

    def paired_session(
        self,
        name: str = "session",
        *,
        instructions: list[str] | None = None,
        source_kind: str = "prototype",
        source_paths: list[str] | None = None,
        destination_name: str = "TestApp",
        destination_target: str = "TestAppMac",
        destination_platform: str = "macOS",
        destination_version: str = "27",
    ) -> str:
        """Create a session folder with `brief.json`, `exploration_map.json`, and `defects.json`; return its path."""
        session_dir = self.path(name)
        os.makedirs(session_dir, exist_ok=True)
        if source_paths is None:
            source_paths = [write_text(self.path(f"{name}-prototype.html"), "<h1>Prototype</h1>\n")]
        init_or_update_brief(
            os.path.join(session_dir, "brief.json"),
            source_kind=source_kind,
            source_paths=source_paths,
            self_reference=False,
            instructions=["Build a macOS app."] if instructions is None else instructions,
            destination_name=destination_name,
            project_path=self.root,
            destination_target=destination_target,
            destination_platform=destination_platform,
            destination_version=destination_version,
        )
        init_exploration_map(self.map_path(session_dir))
        init_defects_file(self.defects_path(session_dir))
        return session_dir

    @staticmethod
    def map_path(session_dir: str) -> str:
        return os.path.join(session_dir, "exploration_map.json")

    @staticmethod
    def defects_path(session_dir: str) -> str:
        return os.path.join(session_dir, "defects.json")

    def ensure_edge(
        self,
        session_dir: str,
        edge_id: str = "e1",
        *,
        environment: dict[str, Any] | None = None,
        dataset_id: str | None = "standard",
    ) -> str:
        """Ensure `exploration_map.json` exists and contains a valid reachable edge `edge_id`."""
        mpath = self.map_path(session_dir)
        env = environment or {"appearance": "light", "window_size": "1280x800"}
        if not os.path.isfile(mpath):
            init_exploration_map(mpath)
        data = load_map(mpath)
        node_ids = {str(n.get("id")) for n in (data.get("nodes") or []) if isinstance(n, dict)}
        edge_ids = {str(e.get("id")) for e in (data.get("edges") or []) if isinstance(e, dict)}
        if edge_id in edge_ids:
            return mpath
        if "s0" not in node_ids:
            upsert_node(
                mpath,
                node_id="s0",
                screen="home",
                title="Home",
                environment=env,
                dataset_id=dataset_id,
            )
            node_ids.add("s0")
        if edge_id == "e0":
            upsert_edge(mpath, edge_id="e0", kind="launch", from_node="entry", to_node="s0", status="pending")
            return mpath
        if not any(
            isinstance(e, dict) and e.get("kind") == "launch" and e.get("to") == "s0"
            for e in (data.get("edges") or [])
        ):
            launch_id = "e0" if "e0" not in edge_ids else f"launch_{edge_id}"
            upsert_edge(mpath, edge_id=launch_id, kind="launch", from_node="entry", to_node="s0", status="passed")
        target_node = "s1" if edge_id == "e1" else f"s_{edge_id}"
        if target_node not in node_ids:
            upsert_node(
                mpath,
                node_id=target_node,
                screen="detail",
                title=f"Detail ({edge_id})",
                environment=env,
                dataset_id=dataset_id,
            )
        upsert_edge(
            mpath,
            edge_id=edge_id,
            kind="ui_action",
            from_node="s0",
            to_node=target_node,
            action=f"Trigger {edge_id}",
            status="pending",
        )
        return mpath

    def behavior(
        self,
        session_dir: str,
        behavior_id: str,
        *,
        frames: list[str],
        edge_id: str = "e1",
        environment: dict[str, Any] | None = None,
        dataset_id: str | None = "standard",
        title: str = "Panel opens",
        given: str = "The home screen is visible.",
        when: str = "You click the device.",
        then_source: str = "The panel opens.",
    ) -> dict[str, Any]:
        mpath = self.ensure_edge(session_dir, edge_id, environment=environment, dataset_id=dataset_id)
        return upsert_behavior(
            mpath,
            behavior_id=behavior_id,
            edge_id=edge_id,
            title=title,
            given=given,
            when=when,
            then_source=then_source,
            source_frames=frames,
        )

    def defect(self, session_dir: str, defect_id: str, **kwargs: Any) -> dict[str, Any]:
        return record_defect(self.defects_path(session_dir), defect_id=defect_id, **kwargs)

    def observation(
        self,
        session_dir: str,
        behavior_id: str,
        *,
        frames: list[str],
        then_app: str = "The panel opens.",
    ) -> None:
        record_app_observation(
            self.map_path(session_dir),
            behavior_id=behavior_id,
            then_app=then_app,
            app_frames=frames,
        )

    # -- paired audit ----------------------------------------------------------

    @staticmethod
    def prepare(session_dir: str, source_captures: str, app_captures: str) -> dict[str, Any]:
        return prepare_pair_jobs(
            session_dir=session_dir,
            source_captures_dir=source_captures,
            app_captures_dir=app_captures,
        )

    def judged_ready(self, session_dir: str, behavior_id: str, source_captures: str, app_captures: str) -> dict[str, Any]:
        """Run blind observation and prepare judge prompts, so `behavior_id` can be reconciled."""
        self.prepare(session_dir, source_captures, app_captures)
        app_frame = os.path.join(app_captures, f"{self._edge_of(session_dir, behavior_id)}.png")
        self.observation(session_dir, behavior_id, frames=[app_frame])
        return self.prepare(session_dir, source_captures, app_captures)

    def pass_quality(self, session_dir: str, edge_id: str = "e1") -> None:
        """Submit two passing votes for each destination check on the selected edge."""
        plan = read_json(self.path(session_dir, "pair_jobs", "pair_audit_plan.json"))
        job = next(j for j in plan["jobs"] if j["edge_id"] == edge_id)
        for check in job["checks"]:
            payload = json.dumps({"checks": [quality_vote(check)]})
            reconcile_two_judges(
                map_path=self.map_path(session_dir), item_id=check["item_id"], judge1_json=payload, judge2_json=payload,
            )

    def evidence_revision(self, session_dir: str, behavior_id: str) -> str | None:
        plan_path = os.path.join(session_dir, "pair_jobs", "pair_audit_plan.json")
        if not os.path.isfile(plan_path):
            return None
        plan = read_json(plan_path)
        for job in plan.get("jobs") or []:
            revs = job.get("evidence_revisions") or {}
            if behavior_id in revs:
                return str(revs[behavior_id])
        return None

    def reconcile(self, session_dir: str, behavior_id: str, **verdicts: Any) -> dict[str, Any]:
        uses_json = any(verdicts.get(k) is not None for k in ("judge1_json", "judge2_json", "tiebreaker_json"))
        if "evidence_revision" not in verdicts and not uses_json:
            rev = self.evidence_revision(session_dir, behavior_id)
            if rev:
                verdicts["evidence_revision"] = rev
        map_path = verdicts.pop("map_path", None) or self.map_path(session_dir)
        return reconcile_two_judges(map_path=map_path, session_dir=session_dir, behavior_id=behavior_id, **verdicts)

    def _edge_of(self, session_dir: str, behavior_id: str) -> str:
        for beh in ExplorationMap.iter_behaviors(load_map(self.map_path(session_dir))):
            if beh["behavior_id"] == behavior_id:
                return str(beh["edge_id"])
        raise KeyError(behavior_id)

    # -- exploration map (v3) --------------------------------------------------

    def exploration_map(self, map_path: str, *, with_launch: bool = True) -> str:
        init_exploration_map(map_path)
        if with_launch:
            upsert_node(
                map_path,
                node_id="s0",
                screen="home",
                title="Home",
                environment={"appearance": "light", "window_size": "1280x800"},
                dataset_id="standard",
            )
            upsert_edge(
                map_path,
                edge_id="e0",
                kind="launch",
                from_node="entry",
                to_node="s0",
                status="passed",
            )
        return map_path

    # -- project config and session lifecycle ----------------------------------

    def project(self, name: str = "repo") -> str:
        """Create a repository folder with a valid `.auto-refine/config.json`; return the config path."""
        config_path = self.path(name, ".auto-refine", "config.json")
        payload = init_config_payload(
            app_name="TestApp",
            platform="macOS 27",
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
            "bootstrap",
            "--config", config_path,
            "--runs-root", os.path.join(repo, ".auto-refine", "runs"),
            "--project-path", repo,
            "--task", task,
            *extra,
        )
        return bootstrap_session_state(args)
