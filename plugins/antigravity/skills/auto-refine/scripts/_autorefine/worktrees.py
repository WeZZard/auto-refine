"""Resolve writer checkouts and serialize claims across independent session maps."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from _autorefine.primitives import load_json, locked_file, save_json


def _git(path: str, *args: str, optional: bool = False) -> str:
    # The caller may be running in a different checkout, including from a Git hook.
    env = {k: v for k, v in os.environ.items() if k not in {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    }}
    proc = subprocess.run(["git", "--no-optional-locks", "-C", path, *args], env=env,
                          capture_output=True, text=True, errors="surrogateescape")
    if proc.returncode and not optional:
        raise ValueError(f"Cannot verify worktree {path}: {proc.stderr.strip() or 'Git check failed.'}")
    return proc.stdout.removesuffix("\n") if not proc.returncode else ""


@dataclass(frozen=True)
class Worktree:
    root: str
    git_dir: str = ""
    common_dir: str = ""

    @classmethod
    def resolve(cls, path: str) -> Worktree:
        if not path or not os.path.isdir(path):
            raise ValueError(f"Worktree directory does not exist: {path!r}.")
        path = os.path.realpath(path)
        # Projects without Git can use the destination itself, one writer at a time.
        parent = path
        while not os.path.lexists(os.path.join(parent, ".git")):
            if os.path.dirname(parent) == parent:
                return cls(path)
            parent = os.path.dirname(parent)
        root, private, common = _git(
            path, "rev-parse", "--show-toplevel", "--absolute-git-dir", "--path-format=absolute", "--git-common-dir"
        ).splitlines()
        return cls(os.path.realpath(root), os.path.realpath(private), os.path.realpath(common))

    @classmethod
    def destination(cls, session_dir: str) -> Worktree:
        brief_path = os.path.join(session_dir, "brief.json")
        brief = load_json(brief_path) if os.path.isfile(brief_path) else {}
        project = (brief.get("destination") or {}).get("project_path")
        return cls.resolve(project or session_dir)

    def worker(self, path: str | None) -> Worktree:
        if path is None:
            return self
        worker = Worktree.resolve(path)
        if os.path.samefile(self.root, worker.root):
            return self
        if not self.git_dir or not worker.git_dir or not os.path.samefile(self.common_dir, worker.common_dir):
            raise ValueError("Use a linked Git worktree of the destination or take turns in the destination.")
        entries = _git(self.root, "worktree", "list", "--porcelain", "-z").split("\0")
        if f"worktree {worker.root}" not in entries or os.path.samefile(self.git_dir, worker.git_dir):
            raise ValueError("Choose a separate, registered Git worktree of the destination.")
        return worker

    def head(self) -> str | None:
        if not self.git_dir:
            return None
        return _git(self.root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", optional=True) or None

    def dirty(self) -> bool:
        return bool(_git(self.root, "status", "--porcelain", "--untracked-files=normal"))

    def check_base(self, destination: Worktree) -> str | None:
        base = self.head()
        if self != destination:
            if not base or base != destination.head():
                raise ValueError("Start the worker worktree at the current destination commit.")
            if self.dirty():
                raise ValueError("Worker worktree has local changes. Preserve them and use a clean worktree.")
        return base

    def check_owner(self, map_path: str, task: dict[str, Any], *, submitting: bool = False) -> str | None:
        """A moved directory, unrelated HEAD or dirty worker is not a completed handoff."""
        worker = self.worker(task["worktree_path"])
        if (worker.root != task["worktree_path"] or not os.path.isfile(worker._index)
                or load_json(worker._index) != worker._pointer(map_path)):
            raise ValueError("The claimed worktree moved or changed owners. Stop the writer and reassign the task.")
        base = task.get("base_oid")
        if base:
            if not worker.git_dir:
                raise ValueError("The claimed Git worktree is no longer available.")
            _git(worker.root, "merge-base", "--is-ancestor", base, "HEAD")
        if submitting and worker != self:
            if worker.dirty():
                raise ValueError("Commit the completed worker changes before handing off the worktree.")
            return _git(worker.root, "rev-parse", "--verify", "HEAD^{commit}")
        return None

    @property
    def _index(self) -> str:
        # Linked worktrees have separate Git directories even though they share refs.
        return os.path.join(self.git_dir or os.path.join(self.root, ".auto-refine"), "auto-refine-writer.json")

    def _pointer(self, map_path: str) -> dict[str, str]:
        return {"map_path": os.path.realpath(map_path), "worktree_path": self.root}

    @classmethod
    @contextmanager
    def project_edit(cls, path: str) -> Iterator[None]:
        """Serialize the coordinator's config and baseline writes with worker handoffs."""
        target = os.path.abspath(path)
        project = target.rpartition(f"{os.sep}.auto-refine{os.sep}")[0]
        parent = project or os.path.dirname(target)
        if not os.path.isdir(parent):
            yield
            return
        checkout = cls.resolve(parent)
        if not project and not checkout.git_dir and not os.path.exists(checkout._index):
            # A custom config outside a project should not create a new project directory.
            yield
            return
        with locked_file(checkout._index):
            checkout.check_available()
            yield

    def check_available(self, map_path: str | None = None) -> None:
        """The pointer is only an index. The atomic map is the authority, including after recovery."""
        if not os.path.isfile(self._index):
            return
        pointer = load_json(self._index)
        other = pointer["map_path"]
        if map_path and pointer == self._pointer(map_path):
            return  # The caller checks its own registry under the map lock.
        if not os.path.isfile(other):
            raise ValueError(f"Cannot verify the previous writer for {self.root}. Check {self._index} before reuse.")
        # Read the other map by atomic snapshot. Never take two session locks in reverse order.
        for task in load_json(other).get("task_registry", {}).values():
            if task.get("worktree_path") == pointer["worktree_path"]:
                raise ValueError(f"Worktree {self.root} is in use by task {task['task_id']} in {other}. "
                                 "Use another worktree or wait for handoff.")

    @contextmanager
    def reserve(self, map_path: str, destination: Worktree) -> Iterator[str | None]:
        """Hold the short checkout lock through map publication. A claim outlives the CLI process."""
        with locked_file(self._index):
            self.check_available(map_path)
            base = self.check_base(destination)
            # Publish the pointer first. If the map write fails, no authoritative task
            # exists for this checkout and the next claim can replace the pointer.
            save_json(self._index, self._pointer(map_path))
            try:
                yield base
            except Exception:
                # A failed replacement can leave the old claim in force. Keep its pointer.
                tasks = load_json(map_path).get("task_registry", {}).values()
                if not any(t.get("worktree_path") == self.root for t in tasks):
                    os.unlink(self._index)
                raise

    @classmethod
    def forget(cls, map_path: str, task: dict[str, Any]) -> None:
        """After the map commit, drop only our own pointer while still holding the map lock."""
        if not task.get("worktree_path"):
            return
        try:
            worker = cls.resolve(task["worktree_path"])
            if worker.root != task["worktree_path"] or not os.path.isfile(worker._index):
                return
            with locked_file(worker._index):
                if load_json(worker._index) == worker._pointer(map_path):
                    os.unlink(worker._index)
        except (OSError, ValueError):
            # A removed worktree cannot prevent release. A leftover index is checked against
            # the actual registry on the next claim.
            return
