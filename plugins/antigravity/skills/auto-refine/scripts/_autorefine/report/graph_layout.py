"""Sugiyama 4-stage layered directed graph layout for Visual Exploration Maps."""

from __future__ import annotations

from typing import Any


def tarjan_sccs(nodes: list[str], adj: dict[str, list[str]]) -> list[list[str]]:
    """Compute strongly connected components deterministically in Tarjan order."""
    node_set = set(nodes)
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index_counter
        indices[v] = index_counter
        lowlink[v] = index_counter
        index_counter += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in node_set:
                continue
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for sid in nodes:
        if sid not in indices:
            strongconnect(sid)
    return sccs


def compute_layered_graph_layout(
    screens: list[dict[str, Any]],
    paths: list[dict[str, Any]],
    root_screen: str | None = None,
) -> dict[str, Any]:
    """Compute a 4-stage Sugiyama layered directed graph layout anchored at `root_screen`."""
    node_w, node_h = 196, 58
    col_gap, row_gap = 84, 26
    col_step, row_step = node_w + col_gap, node_h + row_gap
    pad_x, pad_y = 48, 48

    screen_meta: dict[str, dict[str, Any]] = {}
    appearance_order: list[str] = []

    def ensure_screen(sid: str, title: str | None = None) -> None:
        if not sid:
            return
        if sid not in screen_meta:
            screen_meta[sid] = {"screen_id": sid, "title": title or sid}
            appearance_order.append(sid)
        elif title and screen_meta[sid].get("title") == sid:
            screen_meta[sid]["title"] = title

    for s in screens:
        sid = str(s.get("screen_id") or "")
        if sid:
            ensure_screen(sid, str(s.get("title") or sid))

    defect_counts: dict[str, int] = {}
    topo_map: dict[tuple[str, str], dict[str, Any]] = {}
    topo_order: list[tuple[str, str]] = []
    self_loop_map: dict[str, dict[str, Any]] = {}
    direct_entry_paths_by_entry: dict[str, list[str]] = {}
    direct_entry_order: list[str] = []

    for p in paths:
        pid = str(p.get("path_id") or "")
        entry = str(p.get("entry_screen") or "")
        focus = str(p.get("focus_screen") or "")
        if entry:
            ensure_screen(entry)
        if p.get("direct_entry") and entry:
            if entry not in direct_entry_paths_by_entry:
                direct_entry_paths_by_entry[entry] = []
                direct_entry_order.append(entry)
            if pid and pid not in direct_entry_paths_by_entry[entry]:
                direct_entry_paths_by_entry[entry].append(pid)

        for st in p.get("steps") or []:
            u = str(st.get("from_screen") or "")
            v = str(st.get("to_screen") or "")
            act = str(st.get("action") or st.get("accessibility_target") or "navigate")
            if u:
                ensure_screen(u)
            if v:
                ensure_screen(v)
            if u and v:
                if u == v:
                    if u not in self_loop_map:
                        self_loop_map[u] = {"from": u, "to": u, "path_ids": [], "actions": []}
                    if pid and pid not in self_loop_map[u]["path_ids"]:
                        self_loop_map[u]["path_ids"].append(pid)
                    if act and act not in self_loop_map[u]["actions"]:
                        self_loop_map[u]["actions"].append(act)
                else:
                    pair = (u, v)
                    if pair not in topo_map:
                        topo_map[pair] = {"from": u, "to": v, "edge_kind": "transition", "path_ids": [], "actions": []}
                        topo_order.append(pair)
                    if pid and pid not in topo_map[pair]["path_ids"]:
                        topo_map[pair]["path_ids"].append(pid)
                    if act and act not in topo_map[pair]["actions"]:
                        topo_map[pair]["actions"].append(act)

        for d in p.get("defects") or []:
            sc = str(d.get("scene_screen") or "").strip()
            target_sc = sc if sc in screen_meta else (focus if focus in screen_meta else entry)
            if target_sc in screen_meta:
                defect_counts[target_sc] = defect_counts.get(target_sc, 0) + 1

    if not appearance_order:
        return {"nodes": [], "edges": [], "width": 560, "height": 240}

    resolved_root = str(root_screen or "").strip()
    if resolved_root and resolved_root in screen_meta:
        effective_root = resolved_root
    elif paths and str(paths[0].get("entry_screen") or "") in screen_meta:
        effective_root = str(paths[0]["entry_screen"])
    else:
        effective_root = appearance_order[0]

    solid_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    for u, v in topo_order:
        solid_adj[u].append(v)

    solid_reachable: set[str] = {effective_root}
    rq: list[str] = [effective_root]
    while rq:
        cur = rq.pop(0)
        for nxt in solid_adj[cur]:
            if nxt not in solid_reachable:
                solid_reachable.add(nxt)
                rq.append(nxt)

    non_solid = [sid for sid in appearance_order if sid not in solid_reachable]
    direct_order: list[tuple[str, str]] = []
    if non_solid:
        sccs = tarjan_sccs(non_solid, solid_adj)
        comp_of = {sid: cid for cid, comp in enumerate(sccs) for sid in comp}
        comp_indeg = {cid: 0 for cid in range(len(sccs))}
        non_solid_set = set(non_solid)
        for u, v in topo_order:
            if u in non_solid_set and v in non_solid_set and comp_of[u] != comp_of[v]:
                comp_indeg[comp_of[v]] += 1

        app_rank_map = {sid: idx for idx, sid in enumerate(appearance_order)}
        direct_rank_map = {sid: idx for idx, sid in enumerate(direct_entry_order)}
        for cid, comp in enumerate(sccs):
            if comp_indeg[cid] != 0:
                continue
            direct_candidates = [sid for sid in comp if sid in direct_entry_paths_by_entry]
            target_sid = (
                min(direct_candidates, key=lambda s: direct_rank_map[s])
                if direct_candidates
                else min(comp, key=lambda s: app_rank_map[s])
            )
            pair = (effective_root, target_sid)
            if pair not in topo_map:
                topo_map[pair] = {
                    "from": effective_root,
                    "to": target_sid,
                    "edge_kind": "direct_entry",
                    "path_ids": list(direct_entry_paths_by_entry.get(target_sid) or []),
                    "actions": ["Direct entry (skipped launch flow)"],
                }
                direct_order.append(pair)

    all_edge_pairs = topo_order + direct_order
    raw_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    raw_indeg: dict[str, int] = {sid: 0 for sid in appearance_order}
    for u, v in all_edge_pairs:
        raw_adj[u].append(v)
        raw_indeg[v] += 1

    dfs_seeds: list[str] = [effective_root]
    for sid in appearance_order:
        if raw_indeg[sid] == 0 and sid not in dfs_seeds:
            dfs_seeds.append(sid)
    for p in paths:
        e = str(p.get("entry_screen") or "")
        if e and e in screen_meta and e not in dfs_seeds:
            dfs_seeds.append(e)
    for sid in appearance_order:
        if sid not in dfs_seeds:
            dfs_seeds.append(sid)

    color: dict[str, int] = {sid: 0 for sid in appearance_order}
    reversed_pairs: set[tuple[str, str]] = set()

    def dfs(u: str) -> None:
        color[u] = 1
        for v in raw_adj[u]:
            if color[v] == 1:
                reversed_pairs.add((u, v))
            elif color[v] == 0:
                dfs(v)
        color[u] = 2

    for seed in dfs_seeds:
        if color[seed] == 0:
            dfs(seed)

    dag_edges: list[tuple[str, str, tuple[str, str], bool]] = []
    dag_succs: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    dag_preds: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    for pair in all_edge_pairs:
        u, v = pair
        is_rev = pair in reversed_pairs
        du, dv = (v, u) if is_rev else (u, v)
        if du == dv:
            continue
        dag_edges.append((du, dv, pair, is_rev))
        if dv not in dag_succs[du]:
            dag_succs[du].append(dv)
            dag_preds[dv].append(du)

    indeg = {sid: len(dag_preds[sid]) for sid in appearance_order}
    topo_seq: list[str] = []
    zero_q = [sid for sid in dfs_seeds if indeg[sid] == 0]
    while zero_q:
        u = zero_q.pop(0)
        topo_seq.append(u)
        for v in dag_succs[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                zero_q.append(v)

    layer_of = {sid: 0 for sid in appearance_order}
    for u in topo_seq:
        for v in dag_succs[u]:
            if layer_of[v] < layer_of[u] + 1:
                layer_of[v] = layer_of[u] + 1

    for u in reversed(topo_seq):
        if u != effective_root and not dag_preds[u] and dag_succs[u]:
            target_l = min(layer_of[c] for c in dag_succs[u]) - 1
            if target_l > layer_of[u]:
                layer_of[u] = target_l

    min_layer = min(layer_of.values())
    if min_layer != 0:
        for sid in layer_of:
            layer_of[sid] -= min_layer
    max_layer = max(layer_of.values())

    app_rank = {sid: idx for idx, sid in enumerate(appearance_order)}
    layer_items: dict[int, list[str]] = {l: [] for l in range(max_layer + 1)}
    for sid in sorted(appearance_order, key=lambda s: app_rank[s]):
        layer_items[layer_of[sid]].append(sid)

    is_virtual: set[str] = set()
    edge_chains: list[dict[str, Any]] = []
    seg_next: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    seg_prev: dict[str, list[str]] = {sid: [] for sid in appearance_order}

    for e_idx, (du, dv, orig_pair, is_rev) in enumerate(dag_edges):
        lu, lv = layer_of[du], layer_of[dv]
        if lv <= lu:
            raise AssertionError(f"DAG edge {du} -> {dv} violated topological layer order ({lu} -> {lv})")
        chain: list[str] = [du]
        for l in range(lu + 1, lv):
            vid = f"__v_{e_idx}_{l}"
            is_virtual.add(vid)
            layer_of[vid] = l
            layer_items[l].append(vid)
            seg_next[vid], seg_prev[vid] = [], []
            chain.append(vid)
        chain.append(dv)
        for a, b in zip(chain, chain[1:]):
            seg_next[a].append(b)
            seg_prev[b].append(a)
        edge_chains.append({"orig": orig_pair, "reversed": is_rev, "chain": chain})

    for _ in range(6):
        for l in range(1, max_layer + 1):
            prev_pos = {nid: idx for idx, nid in enumerate(layer_items[l - 1])}
            cur_pos = {nid: idx for idx, nid in enumerate(layer_items[l])}
            layer_items[l].sort(
                key=lambda nid: (
                    (sum(preds) / len(preds))
                    if (preds := [prev_pos[p] for p in seg_prev.get(nid, []) if p in prev_pos])
                    else float(cur_pos[nid]),
                    1 if nid in is_virtual else 0,
                    cur_pos[nid],
                )
            )
        for l in range(max_layer - 1, -1, -1):
            next_pos = {nid: idx for idx, nid in enumerate(layer_items[l + 1])}
            cur_pos = {nid: idx for idx, nid in enumerate(layer_items[l])}
            layer_items[l].sort(
                key=lambda nid: (
                    (sum(succs) / len(succs))
                    if (succs := [next_pos[s] for s in seg_next.get(nid, []) if s in next_pos])
                    else float(cur_pos[nid]),
                    1 if nid in is_virtual else 0,
                    cur_pos[nid],
                )
            )

    max_slots = max(len(items) for items in layer_items.values())
    canvas_w = max(560, (max_layer + 1) * node_w + max(0, max_layer) * col_gap + 2 * pad_x)
    canvas_h = max(240, max_slots * row_step - row_gap + 2 * pad_y)

    coords: dict[str, tuple[float, float]] = {}
    for l in range(max_layer + 1):
        items = layer_items[l]
        total_h = len(items) * row_step - (row_gap if items else 0)
        start_y = max(float(pad_y), (canvas_h - total_h) / 2.0)
        x = float(pad_x + l * col_step)
        for idx, nid in enumerate(items):
            coords[nid] = (x, start_y + idx * row_step)

    for l in range(1, max_layer + 1):
        items = layer_items[l]
        if not items:
            continue
        x = coords[items[0]][0]
        desired = [
            coords[preds[0]][1]
            if len(preds := seg_prev.get(nid, [])) == 1 and len(seg_next.get(preds[0], [])) == 1
            else coords[nid][1]
            for nid in items
        ]
        for i in range(1, len(desired)):
            if desired[i] < desired[i - 1] + row_step:
                desired[i] = desired[i - 1] + row_step
        max_allowed = canvas_h - pad_y - node_h
        if desired[-1] > max_allowed:
            shift = desired[-1] - max_allowed
            desired = [y - shift for y in desired]
            for i in range(len(desired) - 2, -1, -1):
                if desired[i] > desired[i + 1] - row_step:
                    desired[i] = desired[i + 1] - row_step
        for idx, nid in enumerate(items):
            y_val = max(float(pad_y), desired[idx])
            if idx > 0 and y_val < coords[items[idx - 1]][1] + row_step:
                y_val = coords[items[idx - 1]][1] + row_step
            coords[nid] = (x, y_val)

    max_y_bottom = max(coords[nid][1] + node_h for nid in coords) + pad_y
    if max_y_bottom > canvas_h:
        canvas_h = int(round(max_y_bottom))

    def _ranked_path_ids_for_screen(sid: str) -> list[str]:
        candidates: list[tuple[tuple[int, int, int, int, int], str]] = []
        for p_idx, p in enumerate(paths):
            pid = str(p.get("path_id") or "")
            if not pid:
                continue
            p_entry, p_focus = str(p.get("entry_screen") or ""), str(p.get("focus_screen") or "")
            p_steps = list(p.get("steps") or [])
            touches_step = any(
                str(st.get("from_screen") or "") == sid or str(st.get("to_screen") or "") == sid for st in p_steps
            )
            defect_on_sid = any(
                (str(d.get("scene_screen") or "").strip() or (p_focus if p_focus else p_entry)) == sid
                for d in (p.get("defects") or [])
            )
            if not (p_entry == sid or p_focus == sid or touches_step or defect_on_sid):
                continue
            last_to = str(p_steps[-1].get("to_screen") or "") if p_steps else ""
            candidates.append(
                (
                    (
                        0 if defect_on_sid else 1,
                        0 if p_focus == sid else 1,
                        0 if last_to == sid else 1,
                        0 if p_entry == sid else 1,
                        p_idx,
                    ),
                    pid,
                )
            )
        candidates.sort(key=lambda item: item[0])
        return [pid for _, pid in candidates]

    nodes_out: list[dict[str, Any]] = []
    for l in range(max_layer + 1):
        for nid in layer_items[l]:
            if nid not in is_virtual:
                x, y = coords[nid]
                nodes_out.append(
                    {
                        "screen_id": nid,
                        "title": str(screen_meta[nid].get("title") or nid),
                        "layer": l,
                        "x": round(x, 1),
                        "y": round(y, 1),
                        "w": node_w,
                        "h": node_h,
                        "is_root": nid == effective_root,
                        "defect_count": defect_counts.get(nid, 0),
                        "path_ids": _ranked_path_ids_for_screen(nid),
                    }
                )

    edges_out: list[dict[str, Any]] = []
    for item in edge_chains:
        orig_u, orig_v = item["orig"]
        info = topo_map[(orig_u, orig_v)]
        is_rev = bool(item["reversed"])
        chain = list(reversed(item["chain"])) if is_rev else item["chain"]
        if is_rev:
            ux, uy = coords[orig_u]
            vx, vy = coords[orig_v]
            y_arch = max(18.0, min(uy, vy) - 34.0)
            pts = [
                [round(ux + node_w * 0.5, 1), round(uy, 1)],
                [round(ux + node_w * 0.5, 1), round(y_arch, 1)],
                [round(vx + node_w * 0.5, 1), round(y_arch, 1)],
                [round(vx + node_w * 0.5, 1), round(vy, 1)],
            ]
        else:
            pts = [
                [
                    round(coords[nid][0] + (node_w if idx == 0 else (0 if idx == len(chain) - 1 else node_w * 0.5)), 1),
                    round(coords[nid][1] + node_h * 0.5, 1),
                ]
                for idx, nid in enumerate(chain)
            ]
        edges_out.append(
            {
                "from": orig_u,
                "to": orig_v,
                "edge_kind": str(info.get("edge_kind") or "transition"),
                "path_ids": list(info["path_ids"]),
                "action": info["actions"][0] if info["actions"] else "navigate",
                "reversed": is_rev,
                "points": pts,
            }
        )

    for u in appearance_order:
        if u in self_loop_map:
            loop = self_loop_map[u]
            ux, uy = coords[u]
            edges_out.append(
                {
                    "from": u,
                    "to": u,
                    "edge_kind": "self_loop",
                    "path_ids": list(loop["path_ids"]),
                    "action": loop["actions"][0] if loop["actions"] else "inspect",
                    "reversed": True,
                    "points": [
                        [round(ux + node_w * 0.72, 1), round(uy, 1)],
                        [round(ux + node_w * 0.85, 1), round(max(12.0, uy - 26.0), 1)],
                        [round(ux + node_w * 0.28, 1), round(max(12.0, uy - 26.0), 1)],
                        [round(ux + node_w * 0.28, 1), round(uy, 1)],
                    ],
                }
            )

    return {"nodes": nodes_out, "edges": edges_out, "width": int(round(canvas_w)), "height": int(round(canvas_h))}
