"""Characterize screen and transition ordering in the offline report."""

from __future__ import annotations

import unittest

from _autorefine.report import GraphTopologyBuilder


class TopologyTests(unittest.TestCase):
    def test_path_ranking_preserves_first_actions_and_lists_loops_in_screen_order(self) -> None:
        screens = [{"screen_id": sid} for sid in ("start", "a", "b")]
        paths = [
            {"path_id": "inspect_b", "entry_screen": "b", "focus_screen": "b", "title": "Inspect B"},
            {"path_id": "launch", "entry_screen": "start", "focus_screen": "a", "title": "Launch"},
            {"path_id": "inspect_a", "entry_screen": "a", "focus_screen": "a", "title": "Inspect A"},
            {
                "path_id": "via_a", "entry_screen": "start", "focus_screen": "b",
                "steps": [
                    {"from_screen": "start", "to_screen": "a", "action": "Other launch"},
                    {"from_screen": "a", "to_screen": "b", "action": "Open B"},
                    {"from_screen": "b", "to_screen": "a", "action": "Back"},
                    {"from_screen": "a", "to_screen": "b", "action": "Reopen B"},
                ],
                "defects": [{"scene_screen": "a"}],
            },
        ]
        graph = GraphTopologyBuilder.build_topology(screens, paths, root_screen="start")
        self.assertEqual([node["screen_id"] for node in graph["nodes"]], ["start", "a", "b"])
        self.assertEqual(graph["nodes"][1]["path_ids"], ["via_a", "inspect_a", "launch"])
        self.assertEqual(graph["nodes"][1]["defect_count"], 1)
        self.assertEqual(
            [(e["from"], e["to"], e["action"], e["path_ids"]) for e in graph["edges"]],
            [
                ("start", "a", "Launch", ["launch", "via_a"]),
                ("a", "b", "Open B", ["via_a"]),
                ("b", "a", "Back", ["via_a"]),
                ("a", "a", "Inspect A", ["inspect_a"]),
                ("b", "b", "Inspect B", ["inspect_b"]),
            ],
        )
