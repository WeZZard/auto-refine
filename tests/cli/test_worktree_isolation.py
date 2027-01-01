"""Exercise actual Git checkouts and independent CLI processes against the task registry."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from _autorefine.exploration_map import ExplorationMap
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir
from tests.support.paths import PLUGINS_DIR
from tests.support.processes import run_python


CLI = os.path.join(PLUGINS_DIR, "codex", "skills", "auto-refine", "scripts", "autorefine.py")


class WorktreeIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(make_temp_dir(self)).resolve()
        self.project = self.tmp / "shared project"
        self.project.mkdir()
        self.git(self.project, "init", "-q")
        (self.project / "src").mkdir()
        (self.project / "src" / "app").write_text("base\n")
        self.git(self.project, "add", "src")
        self.git(self.project, "commit", "-qm", "Baseline")
        self.base = self.git(self.project, "rev-parse", "HEAD")
        self.session = self.make_session("first")

    @staticmethod
    def git(root: Path, *args: str) -> str:
        cmd = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
               "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null", *args]
        return subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True).stdout.strip()

    def make_session(self, name: str) -> str:
        sb = SessionBuilder(str(self.project))
        session = sb.paired_session(name)
        for eid in ("search", "panel"):
            graph = ExplorationMap(sb.ensure_edge(session, eid))
            graph.set_review(edge_id=eid, goal="refine", given="The window is open.",
                             when="Click the control.", expectation="The view opens.")
            graph.upsert_journey(eid, eid.title(), [eid])
        return session

    def worktree(self, name: str) -> Path:
        root = self.tmp / name
        self.git(self.project, "worktree", "add", "-q", "--detach", str(root), self.base)
        return root

    def graph(self, op: str, *args: str, session: str | None = None, error: str = "") -> dict:
        r = run_python(CLI, "exploration-map", op, "--session-dir", session or self.session, *args)
        if error:
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(error, r.stderr)
            return {}
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def claim(self, name: str, root: Path | None = None, *, error: str = "", replace: str = "") -> dict:
        options = ["--worktree", str(root)] if root else []
        if replace:
            options.extend(["--replace-claim", replace])
        return self.graph("claim-task", "--task-id", name, "--agent-name", name.title(), "--agent-id", name,
                          "--journey-ids", name, *options, error=error)

    @staticmethod
    def owner(task: dict) -> list[str]:
        return ["--task-id", task["task_id"], "--claim-id", task["claim_id"], "--agent-id", task["agent_id"]]

    def submit(self, task: dict, *, changed: bool = False, error: str = "") -> dict:
        result = {task["task_id"]: {"outcome": "changed" if changed else "unchanged", "summary": "Checked the UI."}}
        return self.graph("submit-task", *self.owner(task), "--results-json", json.dumps(result), error=error)

    def test_same_worktree_aliases_collide_then_handoff_without_losing_local_changes(self) -> None:
        alias = self.tmp / "alias"
        alias.symlink_to(self.project / "src")
        local = self.project / "notes"
        local.write_text("keep me")
        claim = self.claim("search", alias)
        self.assertEqual(claim["worktree_path"], str(self.project))
        self.assertEqual(claim["base_oid"], self.base)
        self.claim("panel", error="in use")
        self.claim("panel", self.project / "src", error="in use")
        self.graph("init", "--force", error="release active writers")
        self.assertEqual(self.graph("list-tasks")["tasks"], [claim])
        self.graph("release-task", *self.owner(claim))
        second = self.claim("panel")
        self.submit(claim, error="Stale claim")
        self.submit(second)
        self.assertEqual(local.read_text(), "keep me")
        self.assertFalse(self.graph("list-tasks")["tasks"])

    def test_different_writers_can_work_in_parallel_and_hand_off_committed_changes(self) -> None:
        search, panel = self.worktree("search"), self.worktree("panel")
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda p: self.claim(p.name, p), [search, panel])
        self.assertEqual(len(self.graph("list-tasks")["tasks"]), 2)
        self.graph("attach-build", "--build-id", "b1", error="active tasks")
        self.claim("search", panel, replace=first["claim_id"], error="in use")
        self.submit(first, changed=True, error="worker commit")
        file = search / "src" / "app"
        file.write_text("search\n")
        self.assertEqual((panel / "src" / "app").read_text(), "base\n")
        self.submit(first, changed=True, error="Commit")
        self.git(search, "commit", "-qam", "Search")
        revision = self.git(search, "rev-parse", "HEAD")
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(self.submit, first, changed=True)
            b = pool.submit(self.submit, second)
            receipt = a.result()
            b.result()
        self.assertEqual(receipt["result_oid"], revision)
        self.assertEqual(self.graph("inspect-journey", "--journey-id", "search")["result_oid"], revision)
        self.git(self.project, "merge", "--ff-only", revision)
        self.git(self.project, "worktree", "remove", str(search))
        self.assertEqual(self.submit(first, changed=True), receipt)
        self.assertEqual(self.graph("attach-build", "--build-id", "b1")["journey_count"], 2)

    def test_two_sessions_racing_for_one_checkout_have_one_winner(self) -> None:
        other = self.make_session("second")
        worker = self.worktree("worker")

        def race(session: str):
            return run_python(CLI, "exploration-map", "claim-task", "--session-dir", session, "--task-id", "t",
                              "--agent-name", "Search", "--agent-id", session, "--journey-ids", "search",
                              "--worktree", str(worker))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(race, [self.session, other]))
        self.assertCountEqual([r.returncode for r in results], [0, 2], results)
        winner = json.loads(next(r.stdout for r in results if r.returncode == 0))
        self.assertIn("in use", next(r.stderr for r in results if r.returncode))
        self.graph("release-task", *self.owner(winner), session=winner["agent_id"])
        retry = race(other if winner["agent_id"] == self.session else self.session)
        self.assertEqual(retry.returncode, 0, retry.stderr)

    def test_late_retry_does_not_release_the_next_writer_and_finished_sessions_can_be_archived(self) -> None:
        worker = self.worktree("reuse")
        claim = self.claim("search", worker)
        receipt = self.submit(claim)
        next_claim = self.claim("panel", worker)
        self.assertEqual(self.submit(claim), receipt)
        other = self.make_session("next")
        args = ("--task-id", "new", "--agent-name", "New", "--agent-id", "new", "--journey-ids", "panel",
                "--worktree", str(worker))
        self.graph("claim-task", *args, session=other, error="in use")
        self.submit(next_claim)
        shutil.move(self.session, self.tmp / "archived")
        self.graph("claim-task", *args, session=other)

    def test_busy_destination_blocks_a_second_session_until_the_writer_hands_back_the_checkout(self) -> None:
        claim = self.claim("panel")
        config = run_python(CLI, "session", "init-config", "--config", ".auto-refine/config.json",
                            "--app-name", "Test", "--platform", "web",
                            "--principle", "Preserve focus.", "--ui-test-command", "test-ui",
                            "--full-test-command", "test-all", cwd=str(self.project))
        self.assertEqual(config.returncode, 2, config.stderr)
        self.assertIn("in use", config.stderr)
        self.assertFalse((self.project / ".auto-refine" / "config.json").exists())
        args = ("session", "bootstrap", "--task", "other", "--allow-pending-config", "--product", "Test",
                "--platform", "web", "--mode", "rounds", "--rounds", "2")
        blocked = run_python(CLI, *args, cwd=str(self.project))
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        self.assertIn("in use", blocked.stderr)
        self.graph("release-task", *self.owner(claim))
        ok = run_python(CLI, *args, cwd=str(self.project))
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_explicit_recovery_releases_the_checkout_and_fences_the_old_claim(self) -> None:
        init = run_python(CLI, "session", "init-state", "--session-dir", self.session,
                          "--mode", "rounds", "--rounds", "1")
        self.assertEqual(init.returncode, 0, init.stderr)
        worker = self.worktree("interrupted")
        claim = self.claim("panel", worker)
        check = run_python(CLI, "session", "check", "--session-dir", self.session,
                           "--now", "2099-01-01T00:00:00+00:00", "--stale-after", "60")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertFalse(self.graph("list-tasks")["tasks"])
        self.claim("search", worker)
        self.submit(claim, error="Stale claim")
        self.claim("panel", worker, error="in use")

    def test_recreated_directory_cannot_impersonate_a_live_task(self) -> None:
        worker = self.worktree("original")
        task = self.claim("search", worker)
        self.git(self.project, "worktree", "remove", str(worker))
        self.worktree("original")
        self.graph("touch-task", *self.owner(task), error="changed owners")
        self.submit(task, error="changed owners")
        self.graph("release-task", *self.owner(task))
        self.claim("panel", worker)

    def test_invalid_foreign_dirty_and_outdated_worktrees_never_acquire_a_claim(self) -> None:
        self.claim("search", self.tmp / "missing", error="does not exist")
        other = self.tmp / "unrelated"
        other.mkdir()
        self.claim("search", other, error="linked Git worktree")
        self.git(other, "init", "-q")
        self.claim("search", other, error="linked Git worktree")
        worker = self.worktree("dirty")
        copy = self.tmp / "copied metadata"
        shutil.copytree(worker, copy)
        self.claim("search", copy, error="registered Git worktree")
        self.git(worker, "config", "status.showUntrackedFiles", "no")
        (worker / "unrelated").write_text("user change")
        self.claim("search", worker, error="local changes")
        self.assertEqual((worker / "unrelated").read_text(), "user change")
        self.git(self.project, "commit", "-qm", "New base", "--allow-empty")
        self.claim("search", worker, error="destination commit")
        self.assertFalse(self.graph("list-tasks")["tasks"])

    def test_reassignment_invalidates_stale_owners_and_frees_the_old_checkout(self) -> None:
        worker = self.worktree("first worker")
        old = self.claim("search", worker)
        new = self.claim("search", self.worktree("replacement"), replace=old["claim_id"])
        self.graph("touch-task", *self.owner(old), error="Stale claim")
        self.submit(old, error="Stale claim")
        self.graph("release-task", *self.owner(old), error="Stale claim")
        self.claim("panel", worker)
        self.assertEqual(len(self.graph("list-tasks")["tasks"]), 2)
        self.assertEqual(self.graph("touch-task", *self.owner(new))["claim_id"], new["claim_id"])
