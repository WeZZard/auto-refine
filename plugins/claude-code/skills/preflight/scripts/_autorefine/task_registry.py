"""Journey assignments and build history inside the exploration map's atomic transaction."""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections import deque
from typing import Any

from _autorefine.primitives import sha256_text, utc_now_iso, validate_slug


COUNTERS = ("implementation_iterations", "evaluation_iterations", "verified_iterations")


def counts(journey: dict[str, Any]) -> dict[str, int]:
    return {field: journey.get(field, 0) for field in COUNTERS}


def _digest(value: Any) -> str:
    return sha256_text(json.dumps(value, sort_keys=True, separators=(",", ":")))


class JourneyHistory:
    """Index one snapshot. Only source requirements affect the validity of a submission."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.journeys = {j["id"]: j for j in data.get("journeys", [])}
        self.edges = {e["id"]: e for e in data["edges"]}
        self.nodes = {n["id"]: n for n in data["nodes"]}
        self.builds = data.get("builds", [])
        self.latest = self.builds[-1] if self.builds else None
        self.previous = {j["id"]: j for j in (self.latest or {}).get("journeys", [])}
        self._requirements: dict[str, str] = {}
        self._signatures: dict[str, str] = {}
        self._arrival: dict[str, str] | None = None

    def approach(self, jid: str) -> list[str]:
        """Deterministic setup from virtual Entry. History-dependent inputs belong in the journey."""
        start = self.edges[self.journeys[jid]["edge_ids"][0]]["from"]
        if self._arrival is None:
            self._arrival = {}
            outgoing: dict[str, list[dict[str, Any]]] = {}
            for edge in self.edges.values():
                outgoing.setdefault(edge["from"], []).append(edge)
            queue = deque(["entry"])
            while queue:
                for edge in outgoing.get(queue.popleft(), []):
                    if edge["to"] not in self._arrival:
                        self._arrival[edge["to"]] = edge["id"]
                        queue.append(edge["to"])
        prefix = []
        while start != "entry":
            if start not in self._arrival:
                raise ValueError(f"Cannot restore '{jid}' from Entry.")
            eid = self._arrival[start]
            prefix.append(eid)
            start = self.edges[eid]["from"]
        return prefix[::-1]

    def signature(self, jid: str) -> str:
        """A change to one path invalidates only work relying on its inputs."""
        if jid in self._signatures:
            return self._signatures[jid]
        steps = []
        prefix = self.approach(jid)
        for eid in [*prefix, *self.journeys[jid]["edge_ids"]]:
            if eid not in self._requirements:
                edge = self.edges[eid]
                context = [{k: self.nodes[n].get(k) for k in ("screen", "environment", "dataset_id")}
                           for n in (edge["from"], edge["to"])]
                action = {k: edge.get(k) for k in ("id", "from", "to", "kind", "action", "surface", "delta", "dataset_id", "source_capture")}
                review = {k: edge.get("review", {}).get(k) for k in ("goal", "given", "when", "expectation")}
                behaviors = [
                    {k: b.get(k) for k in ("behavior_id", "given", "when", "then_source", "source_evidence")}
                    for b in edge.get("behaviors", [])
                ]
                self._requirements[eid] = _digest([context, action, review, behaviors])
            steps.append(self._requirements[eid])
        self._signatures[jid] = _digest([len(prefix), steps])
        return self._signatures[jid]

    def ready(self, jid: str) -> bool:
        result = self.journeys[jid].get("ready")
        return bool(result and result["signature"] == self.signature(jid))

    def current(self, jid: str) -> bool:
        return jid in self.previous and self.previous[jid]["signature"] == self.signature(jid)

    def needs_work(self, jid: str) -> bool:
        if self.ready(jid):
            return False
        if not self.current(jid):
            return True
        # A repair carries the other implementation decisions, never their test results.
        return self.latest["status"] == "passed" or self.latest["outcomes"].get(jid) == "failed"

    def attach_build(self, build_id: str) -> dict[str, Any]:
        """Bind a runnable build to what was actually integrated. No advance plan."""
        build_id = validate_slug(build_id, "build ID")
        if self.latest and self.latest["id"] == build_id:
            if (self.data.get("task_registry") or
                    any(self.ready(j) or not self.current(j) for j in self.journeys)):
                raise ValueError("Use a fresh build ID for new implementation decisions.")
            return self.latest
        if any(b["id"] == build_id for b in self.builds):
            raise ValueError(f"Build ID '{build_id}' has already been used.")
        if self.data.get("task_registry"):
            raise ValueError("Finish or release active tasks before integration.")
        if not self.journeys:
            raise ValueError("Discover journeys before integration.")
        missing = [jid for jid in self.journeys if self.needs_work(jid)]
        if missing:
            raise ValueError(f"Missing implementation decisions for {len(missing)} journeys, starting with {missing[0]}.")
        if not any(self.ready(jid) for jid in self.journeys):
            raise ValueError("No new implementation decisions to integrate.")
        prior = self.latest
        retry = prior and prior["status"] != "passed"
        now = utc_now_iso()
        paths = []
        for jid, j in self.journeys.items():
            result = j.pop("ready", None)
            paths.append({
                "id": jid, "title": j["title"], "edge_ids": j["edge_ids"][:],
                "steps": [{
                    "edge_id": eid, "step_index": i, "action": self.edges[eid].get("action") or self.edges[eid]["review"]["when"],
                    "from_screen": self.nodes[self.edges[eid]["from"]].get("screen", "entry"),
                    "to_screen": self.nodes[self.edges[eid]["to"]]["screen"],
                    "expected_outcome": self.edges[eid]["review"]["expectation"],
                } for i, eid in enumerate(j["edge_ids"], 1)],
                **counts(j),
                "signature": self.signature(jid), "claim_id": result["claim_id"] if result else self.previous[jid]["claim_id"],
            })
        if retry:
            prior["status"] = "superseded"
        if prior:
            # Keep the decision, evidence refs and attempts. Mutable working copies are no longer needed.
            for case in prior["cases"].values():
                case.pop("edge", None)
        build = {
            "id": build_id, "attached_at": now, "status": "verifying",
            "round_id": prior["round_id"] if retry else f"r{1 + sum(b['status'] == 'passed' for b in self.builds)}",
            "journeys": paths, "cases": {}, "outcomes": {},
        }
        self.data.pop("implementation_pending", None)
        self.data.setdefault("builds", []).append(build)
        return build

    def case(self, scope: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        """Identify each occurrence, even on shared prefixes and cycles."""
        jid, step = scope["journey_id"], scope["step"]
        if not self.latest or self.latest["id"] != scope["build_id"]:
            raise ValueError("The audit must target the current integrated build.")
        if jid not in self.journeys or not self.current(jid):
            raise ValueError("This journey is absent from the build or its requirements changed.")
        ids = self.previous[jid]["edge_ids"]
        if type(step) is not int or not 1 <= step <= len(ids):
            raise ValueError(f"Step must be between 1 and {len(ids)} for journey '{jid}'.")
        return self.latest, f"{jid}:{step}", ids[step - 1]

    def credit_once(self, jid: str) -> None:
        build = self.latest
        if jid in build["outcomes"]:
            return
        statuses = [build["cases"].get(f"{jid}:{i}", {}).get("status")
                    for i in range(1, len(self.previous[jid]["edge_ids"]) + 1)]
        if not all(status in ("passed", "failed") for status in statuses):
            return
        outcome = "failed" if "failed" in statuses else "passed"
        build["outcomes"][jid] = outcome
        j = self.journeys[jid]
        j["evaluation_iterations"] += 1
        j["verified_iterations"] += int(outcome == "passed")
        self.previous[jid].update(counts(j))
        j["last_outcome"] = {"build_id": build["id"], "status": outcome}
        if outcome == "failed":
            build["status"] = "failed"


class TaskRegistry:
    """Live ownership only. The map lock covers claims, durable receipts and counters together."""

    def __init__(self, data: dict[str, Any], *, defects: list[dict[str, Any]] | None = None) -> None:
        self.history = JourneyHistory(data)
        self.defects_by_edge: dict[str, set[str]] = {}
        for defect in defects or []:
            if defect.get("status", "open") != "open":
                continue
            related = set(defect.get("edge_ids") or [])
            nodes, behaviors = set(defect.get("node_ids") or []), set(defect.get("behavior_ids") or [])
            if nodes or behaviors:
                related.update(eid for eid, edge in self.history.edges.items()
                               if edge["from"] in nodes or edge["to"] in nodes
                               or any(b["behavior_id"] in behaviors for b in edge.get("behaviors", [])))
            for eid in related:
                self.defects_by_edge.setdefault(eid, set()).add(defect["defect_id"])
        self.tasks = data.setdefault("task_registry", {})
        self.receipts = data.setdefault("submissions", {})
        self.owners = {j["journey_id"]: task["task_id"] for task in self.tasks.values() for j in task["journeys"]}

    def active(self) -> list[dict[str, Any]]:
        return list(self.tasks.values())

    def defects(self, jid: str) -> list[str]:
        return sorted({did for eid in self.history.journeys[jid]["edge_ids"]
                       for did in self.defects_by_edge.get(eid, ())})

    def available(self, jid: str) -> bool:
        if jid in self.owners or self.history.ready(jid):
            return False
        # A shared defect can warrant rework on an otherwise passing journey.
        if self.history.needs_work(jid):
            return True
        return bool(self.history.latest and jid in self.history.latest["outcomes"] and self.defects(jid))

    def owner(self, task_id: str, claim_id: str, agent_id: str) -> dict[str, Any]:
        task = self.tasks.get(task_id)
        if not task or task["claim_id"] != claim_id or task["agent_id"] != agent_id:
            raise ValueError("Stale claim or wrong task owner.")
        return task

    def claim(self, task_id: str, agent_name: str, agent_id: str, journey_ids: list[str],
              *, worktree_path: str, replace_claim: str | None = None) -> dict[str, Any]:
        task_id = validate_slug(task_id, "task ID")
        if not agent_name.strip() or not agent_id.strip():
            raise ValueError("An agent name and ID are required.")
        if not journey_ids or len(set(journey_ids)) != len(journey_ids):
            raise ValueError("Specify a nonempty list of distinct journey IDs.")
        if replace_claim is not None:
            old = self.tasks.get(task_id)
            if not old or old["claim_id"] != replace_claim or journey_ids != [j["journey_id"] for j in old["journeys"]]:
                raise ValueError("Reassignment requires the current claim and its exact journeys.")
        elif task_id in self.tasks:
            raise ValueError(f"Task '{task_id}' already has an active owner.")
        included = []
        for jid in journey_ids:
            if jid not in self.history.journeys:
                raise ValueError(f"Unknown journey '{jid}'.")
            if not replace_claim and not self.available(jid):
                raise ValueError(f"Journey '{jid}' is already claimed or awaiting integration or evaluation.")
            included.append({"journey_id": jid, **counts(self.history.journeys[jid]),
                             "signature": self.history.signature(jid)})
        for active in self.tasks.values():
            if active["claim_id"] == replace_claim:
                continue
            if not active.get("worktree_path"):
                raise ValueError("An older assignment has no worktree. Stop and release or replace it first.")
            if active["worktree_path"] == worktree_path:
                raise ValueError(f"Worktree {worktree_path} is in use by task {active['task_id']} "
                                 f"({active['agent_name']}). Use another --worktree or wait for handoff.")
        task = {
            "task_id": task_id, "claim_id": uuid.uuid4().hex, "agent_name": agent_name.strip(),
            "agent_id": agent_id, "last_activity": utc_now_iso(), "journeys": included,
            "worktree_path": worktree_path,
        }
        # A released claim still means an iteration began, even when no result has arrived yet.
        if not self.history.latest or self.history.latest["status"] == "passed":
            self.history.data["implementation_pending"] = True
        self.tasks[task_id] = task
        self.owners.update(dict.fromkeys(journey_ids, task_id))
        return task

    def touch(self, task_id: str, claim_id: str, agent_id: str) -> dict[str, Any]:
        task = self.owner(task_id, claim_id, agent_id)
        task["last_activity"] = utc_now_iso()
        return task

    def release(self, task_id: str, claim_id: str, agent_id: str) -> dict[str, Any]:
        task = self.owner(task_id, claim_id, agent_id)
        for j in task["journeys"]:
            self.owners.pop(j["journey_id"])
        return self.tasks.pop(task_id)

    def recover(self, now: dt.datetime, stale_after: int) -> list[str]:
        if stale_after <= 0:
            raise ValueError("The inactivity threshold must be positive.")
        released = []
        for task in self.active():
            if (now - dt.datetime.fromisoformat(task["last_activity"])).total_seconds() >= stale_after:
                released.append(task["task_id"])
                self.release(task["task_id"], task["claim_id"], task["agent_id"])
        return released

    def accept_result(self, task_id: str, claim_id: str, agent_id: str, results: dict[str, Any],
                      *, result_oid: str | None = None) -> dict[str, Any]:
        """An exact retry of a delivery is harmless. An omitted journey returns to the queue."""
        existing = self.receipts.get(claim_id)
        if existing:
            if (existing["task_id"], existing["agent_id"], existing["results"]) != (task_id, agent_id, results):
                raise ValueError("Conflicting delivery for an accepted claim.")
            return existing
        task = self.owner(task_id, claim_id, agent_id)
        expected = {j["journey_id"]: j["signature"] for j in task["journeys"]}
        if not results or results.keys() - expected.keys():
            raise ValueError("Supply one or more results for assigned journeys only.")
        for jid, result in results.items():
            if not isinstance(result, dict) or result.get("outcome") not in ("changed", "unchanged"):
                raise ValueError("Each outcome must be changed or unchanged.")
            if result_oid and result_oid == task.get("base_oid") and result["outcome"] == "changed":
                raise ValueError("A changed result needs a worker commit after the assigned base.")
            if not isinstance(result.get("summary"), str) or not result["summary"].strip():
                raise ValueError("Describe the change or justify leaving the journey unchanged.")
            if expected[jid] != self.history.signature(jid):
                raise ValueError(f"Requirements changed for '{jid}'. Release and reassign the task.")
        for jid in results:
            journey = self.history.journeys[jid]
            journey["implementation_iterations"] += 1
            journey["ready"] = {"claim_id": claim_id, "signature": expected[jid]}
        receipt = {**task, "results": results, "accepted_at": utc_now_iso()}
        if result_oid:
            receipt["result_oid"] = result_oid
        self.receipts[claim_id] = receipt
        self.release(task_id, claim_id, agent_id)
        return receipt
