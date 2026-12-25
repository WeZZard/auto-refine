
  function computeDagreLayout(topology) {
    const empty = { nodes: [], edges: [], width: 560, height: 240 };
    if (!topology || !Array.isArray(topology.nodes) || topology.nodes.length === 0) {
      return empty;
    }
    const defaultW = Number(topology.node_w) || 196;
    const defaultH = Number(topology.node_h) || 58;
    const pad = 48;

    if (typeof dagre === 'undefined' || !dagre || !dagre.graphlib || typeof dagre.layout !== 'function') {
      const nodesFallback = topology.nodes.map((n, idx) => ({
        ...n,
        w: Number(n.w) || defaultW,
        h: Number(n.h) || defaultH,
        x: pad + idx * ((Number(n.w) || defaultW) + 84),
        y: pad,
      }));
      return {
        nodes: nodesFallback,
        edges: [],
        width: Math.max(560, pad * 2 + nodesFallback.length * (defaultW + 84)),
        height: 240,
      };
    }

    const g = new dagre.graphlib.Graph({ multigraph: false, compound: false });
    g.setGraph({ rankdir: 'LR', nodesep: 26, ranksep: 84, marginx: pad, marginy: pad });
    g.setDefaultEdgeLabel(() => ({}));

    const nodeMeta = new Map();
    topology.nodes.forEach(n => {
      const sid = String(n.screen_id || '');
      if (!sid) return;
      const w = Number(n.w) || defaultW;
      const h = Number(n.h) || defaultH;
      nodeMeta.set(sid, { ...n, screen_id: sid, w, h });
      g.setNode(sid, { width: w, height: h });
    });

    const rawEdges = Array.isArray(topology.edges) ? topology.edges : [];
    const regularEdges = [];
    const selfLoopEdges = [];
    rawEdges.forEach(e => {
      const u = String(e.from || '');
      const v = String(e.to || '');
      if (!u || !v || !nodeMeta.has(u) || !nodeMeta.has(v)) return;
      if (u === v || e.edge_kind === 'self_loop') {
        selfLoopEdges.push(e);
      } else {
        regularEdges.push(e);
        g.setEdge(u, v, {});
      }
    });

    dagre.layout(g);

    const positioned = new Map();
    let maxRight = 0;
    let maxBottom = 0;
    const nodesOut = [];
    topology.nodes.forEach(n => {
      const sid = String(n.screen_id || '');
      const meta = nodeMeta.get(sid);
      const pos = g.node(sid);
      if (!meta || !pos) return;
      const x = Math.round((pos.x - meta.w / 2) * 10) / 10;
      const y = Math.round((pos.y - meta.h / 2) * 10) / 10;
      const placed = { ...meta, x, y };
      positioned.set(sid, placed);
      nodesOut.push(placed);
      maxRight = Math.max(maxRight, x + meta.w);
      maxBottom = Math.max(maxBottom, y + meta.h);
    });

    function segIntersectsBox(p1, p2, box, padPx) {
      const x1 = p1[0], y1 = p1[1], x2 = p2[0], y2 = p2[1];
      const rx1 = box.x - padPx, ry1 = box.y - padPx;
      const rx2 = box.x + box.w + padPx, ry2 = box.y + box.h + padPx;
      let t0 = 0, t1 = 1;
      const dx = x2 - x1, dy = y2 - y1;
      const checks = [[-dx, x1 - rx1], [dx, rx2 - x1], [-dy, y1 - ry1], [dy, ry2 - y1]];
      for (let c = 0; c < checks.length; c++) {
        const p = checks[c][0], q = checks[c][1];
        if (Math.abs(p) < 1e-9) {
          if (q < 0) return false;
        } else {
          const r = q / p;
          if (p < 0) {
            if (r > t1) return false;
            if (r > t0) t0 = r;
          } else {
            if (r < t0) return false;
            if (r < t1) t1 = r;
          }
        }
      }
      return t0 <= t1;
    }

    function countRouteHits(pts, fromId, toId, padPx) {
      let hits = 0;
      for (let i = 0; i < pts.length - 1; i++) {
        for (let j = 0; j < nodesOut.length; j++) {
          const nd = nodesOut[j];
          if (nd.screen_id === fromId || nd.screen_id === toId) continue;
          if (segIntersectsBox(pts[i], pts[i + 1], nd, padPx)) hits++;
        }
      }
      return hits;
    }

    function routeLength(pts) {
      let total = 0;
      for (let i = 0; i < pts.length - 1; i++) {
        total += Math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]);
      }
      return total;
    }

    function dedupPoints(pts) {
      const out = [];
      for (let i = 0; i < pts.length; i++) {
        const pt = [Math.round(pts[i][0] * 10) / 10, Math.round(pts[i][1] * 10) / 10];
        if (out.length === 0 || Math.abs(out[out.length - 1][0] - pt[0]) > 0.2 || Math.abs(out[out.length - 1][1] - pt[1]) > 0.2) {
          out.push(pt);
        }
      }
      return out;
    }

    const edgePairSet = new Set(regularEdges.map(e => `${String(e.from || '')}->${String(e.to || '')}`));
    const assignedRoutes = [];

    function pointsMatchOrReverse(ptsA, ptsB) {
      if (!Array.isArray(ptsA) || !Array.isArray(ptsB) || ptsA.length !== ptsB.length) return false;
      let same = true, rev = true;
      for (let i = 0; i < ptsA.length; i++) {
        if (Math.hypot(ptsA[i][0] - ptsB[i][0], ptsA[i][1] - ptsB[i][1]) > 2.0) same = false;
        const j = ptsB.length - 1 - i;
        if (Math.hypot(ptsA[i][0] - ptsB[j][0], ptsA[i][1] - ptsB[j][1]) > 2.0) rev = false;
      }
      return same || rev;
    }

    function segOverlapPenalty(pts, existingRoutes, fromId, toId) {
      let penalty = 0;
      for (let r = 0; r < existingRoutes.length; r++) {
        const other = existingRoutes[r];
        if (pointsMatchOrReverse(pts, other.points)) {
          penalty += 1000;
          continue;
        }
        const isRecip = (other.from === toId && other.to === fromId);
        for (let i = 0; i < pts.length - 1; i++) {
          const a1 = pts[i], a2 = pts[i + 1];
          for (let j = 0; j < other.points.length - 1; j++) {
            const b1 = other.points[j], b2 = other.points[j + 1];
            // Penalize collinear overlapping horizontal or vertical segments.
            if (Math.abs(a1[1] - a2[1]) < 1.5 && Math.abs(b1[1] - b2[1]) < 1.5 && Math.abs(a1[1] - b1[1]) < 4.0) {
              const lo = Math.max(Math.min(a1[0], a2[0]), Math.min(b1[0], b2[0]));
              const hi = Math.min(Math.max(a1[0], a2[0]), Math.max(b1[0], b2[0]));
              if (hi - lo > 6.0) penalty += isRecip ? 200 : 25;
            }
            if (Math.abs(a1[0] - a2[0]) < 1.5 && Math.abs(b1[0] - b2[0]) < 1.5 && Math.abs(a1[0] - b1[0]) < 4.0) {
              const lo = Math.max(Math.min(a1[1], a2[1]), Math.min(b1[1], b2[1]));
              const hi = Math.min(Math.max(a1[1], a2[1]), Math.max(b1[1], b2[1]));
              if (hi - lo > 6.0) penalty += isRecip ? 200 : 25;
            }
          }
        }
      }
      return penalty;
    }

    function routeClearOfNodes(rawPts, uNode, vNode) {
      const uId = uNode.screen_id, vId = vNode.screen_id;
      const isReciprocal = edgePairSet.has(`${vId}->${uId}`);
      const rawHits = countRouteHits(rawPts, uId, vId, 3);
      const rawOverlap = segOverlapPenalty(rawPts, assignedRoutes, uId, vId);
      if (rawHits === 0 && rawOverlap < 200) return rawPts;

      const forward = (vNode.x + vNode.w / 2) >= (uNode.x + uNode.w / 2);
      const laneOffset = isReciprocal ? (forward ? -8 : 8) : 0;
      const startPt = forward
        ? [Math.round((uNode.x + uNode.w) * 10) / 10, Math.round((uNode.y + uNode.h / 2 + laneOffset) * 10) / 10]
        : [Math.round(uNode.x * 10) / 10, Math.round((uNode.y + uNode.h / 2 + laneOffset) * 10) / 10];
      const endPt = forward
        ? [Math.round(vNode.x * 10) / 10, Math.round((vNode.y + vNode.h / 2 + laneOffset) * 10) / 10]
        : [Math.round((vNode.x + vNode.w) * 10) / 10, Math.round((vNode.y + vNode.h / 2 + laneOffset) * 10) / 10];

      const xShift = isReciprocal ? (forward ? -6 : 6) : 0;
      const xStartCandidates = forward
        ? [uNode.x + uNode.w + 22 + xShift, uNode.x + uNode.w + 36 + xShift, uNode.x + uNode.w + 14]
        : [uNode.x - 22 + xShift, uNode.x - 36 + xShift, uNode.x - 14];
      const xEndCandidates = forward
        ? [vNode.x - 22 + xShift, vNode.x - 36 + xShift, vNode.x - 14]
        : [vNode.x + vNode.w + 22 + xShift, vNode.x + vNode.w + 36 + xShift, vNode.x + vNode.w + 14];

      const isXClear = (xVal) => {
        for (let j = 0; j < nodesOut.length; j++) {
          const nd = nodesOut[j];
          if (nd.screen_id === uId || nd.screen_id === vId) continue;
          if (xVal >= nd.x - 6 && xVal <= nd.x + nd.w + 6) return false;
        }
        return true;
      };
      const gx1 = xStartCandidates.find(isXClear) ?? xStartCandidates[0];
      const gx2 = xEndCandidates.find(isXClear) ?? xEndCandidates[0];

      const minSpanX = Math.min(gx1, gx2) - 6;
      const maxSpanX = Math.max(gx1, gx2) + 6;
      const spanNodes = nodesOut
        .filter(nd => nd.screen_id !== uId && nd.screen_id !== vId && (nd.x + nd.w) >= minSpanX && nd.x <= maxSpanX)
        .sort((a, b) => a.y - b.y);

      const candidateYs = [];
      let globalMinY = Infinity;
      let globalMaxY = -Infinity;
      nodesOut.forEach(nd => {
        globalMinY = Math.min(globalMinY, nd.y);
        globalMaxY = Math.max(globalMaxY, nd.y + nd.h);
      });
      if (spanNodes.length > 0) {
        candidateYs.push(spanNodes[0].y - 18, spanNodes[0].y - 30);
        candidateYs.push(spanNodes[spanNodes.length - 1].y + spanNodes[spanNodes.length - 1].h + 18);
        candidateYs.push(spanNodes[spanNodes.length - 1].y + spanNodes[spanNodes.length - 1].h + 30);
        for (let i = 0; i < spanNodes.length - 1; i++) {
          const topBottom = spanNodes[i].y + spanNodes[i].h;
          const nextTop = spanNodes[i + 1].y;
          if (nextTop - topBottom >= 14) {
            const mid = (topBottom + nextTop) / 2;
            candidateYs.push(mid);
            if (nextTop - topBottom >= 24) {
              candidateYs.push(mid - 6, mid + 6);
            }
          }
        }
      }
      candidateYs.push(globalMinY - 24, globalMinY - 38, globalMaxY + 24, globalMaxY + 38);

      let bestPts = rawPts;
      let bestCost = rawHits * 100000 + rawOverlap * 500 + routeLength(rawPts);
      for (let k = 0; k < candidateYs.length; k++) {
        const yLane = candidateYs[k];
        const cand = dedupPoints([startPt, [gx1, startPt[1]], [gx1, yLane], [gx2, yLane], [gx2, endPt[1]], endPt]);
        const hits = countRouteHits(cand, uId, vId, 3);
        const overlap = segOverlapPenalty(cand, assignedRoutes, uId, vId);
        const cost = hits * 100000 + overlap * 500 + routeLength(cand);
        if (cost < bestCost) {
          bestPts = cand;
          bestCost = cost;
        }
      }
      return bestPts;
    }

    const edgesOut = [];
    regularEdges.forEach(e => {
      const u = String(e.from || '');
      const v = String(e.to || '');
      const uNode = positioned.get(u);
      const vNode = positioned.get(v);
      const edgeLayout = g.edge(u, v);
      if (!uNode || !vNode || !edgeLayout || !Array.isArray(edgeLayout.points)) return;
      const rawPoints = edgeLayout.points.map(pt => [
        Math.round(pt.x * 10) / 10,
        Math.round(pt.y * 10) / 10,
      ]);
      const points = routeClearOfNodes(rawPoints, uNode, vNode);
      assignedRoutes.push({ from: u, to: v, points });
      const reversed = (vNode.x + vNode.w / 2) <= (uNode.x + uNode.w / 2);
      edgesOut.push({
        from: u,
        to: v,
        edge_kind: String(e.edge_kind || 'transition'),
        path_ids: Array.isArray(e.path_ids) ? e.path_ids : [],
        action: String(e.action || 'navigate'),
        reversed,
        points,
      });
    });

    selfLoopEdges.forEach(e => {
      const u = String(e.from || '');
      const uNode = positioned.get(u);
      if (!uNode) return;
      const yTop = Math.round(Math.max(12, uNode.y - 26) * 10) / 10;
      edgesOut.push({
        from: u,
        to: u,
        edge_kind: 'self_loop',
        path_ids: Array.isArray(e.path_ids) ? e.path_ids : [],
        action: String(e.action || 'inspect'),
        reversed: true,
        points: [
          [Math.round((uNode.x + uNode.w * 0.72) * 10) / 10, Math.round(uNode.y * 10) / 10],
          [Math.round((uNode.x + uNode.w * 0.85) * 10) / 10, yTop],
          [Math.round((uNode.x + uNode.w * 0.28) * 10) / 10, yTop],
          [Math.round((uNode.x + uNode.w * 0.28) * 10) / 10, Math.round(uNode.y * 10) / 10],
        ],
      });
    });

    // Shift layout if any rerouted edge extended above or left of canvas padding.
    let minEdgeX = pad, minEdgeY = pad;
    edgesOut.forEach(e => {
      (e.points || []).forEach(pt => {
        minEdgeX = Math.min(minEdgeX, pt[0]);
        minEdgeY = Math.min(minEdgeY, pt[1]);
        maxRight = Math.max(maxRight, pt[0]);
        maxBottom = Math.max(maxBottom, pt[1]);
      });
    });
    const shiftX = minEdgeX < 20 ? Math.ceil(20 - minEdgeX) : 0;
    const shiftY = minEdgeY < 20 ? Math.ceil(20 - minEdgeY) : 0;
    if (shiftX > 0 || shiftY > 0) {
      nodesOut.forEach(nd => {
        nd.x = Math.round((nd.x + shiftX) * 10) / 10;
        nd.y = Math.round((nd.y + shiftY) * 10) / 10;
      });
      edgesOut.forEach(e => {
        e.points = (e.points || []).map(pt => [
          Math.round((pt[0] + shiftX) * 10) / 10,
          Math.round((pt[1] + shiftY) * 10) / 10,
        ]);
      });
      maxRight += shiftX;
      maxBottom += shiftY;
    }

    const graphMeta = g.graph() || {};
    const width = Math.max(560, Math.ceil(Math.max((Number(graphMeta.width) || 0) + shiftX, maxRight + pad)));
    const height = Math.max(240, Math.ceil(Math.max((Number(graphMeta.height) || 0) + shiftY, maxBottom + pad)));
    return { nodes: nodesOut, edges: edgesOut, width, height };
  }

  if (typeof MODEL !== 'undefined' && MODEL && !MODEL.graph_layout && MODEL.graph_topology) {
    MODEL.graph_layout = computeDagreLayout(MODEL.graph_topology);
  }

  function esc(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function isMobileLayout() {
    if (window.innerWidth <= 700) return true;
    if (window.innerHeight <= 500 && window.matchMedia && window.matchMedia('(pointer: coarse)').matches) return true;
    return false;
  }

  function isDesktop() {
    return !isMobileLayout();
  }

  const _allRoundsInit = Array.isArray(MODEL.rounds) ? MODEL.rounds : [];
  const _defaultRoundFilter = (MODEL.stats && Number(MODEL.stats.rounds_refined || 0) > 0) ? 'refined' : 'all';
  const _initVisibleRounds = _allRoundsInit.filter(r => _defaultRoundFilter === 'all' || r.refined);
  let _initMode = _allRoundsInit.length > 0 ? 'round' : 'exploration_path';
  let _initRoundId = _initVisibleRounds.length > 0
    ? _initVisibleRounds[0].round_id
    : (_allRoundsInit.length > 0 ? _allRoundsInit[0].round_id : null);
  try {
    const _params = new URLSearchParams(window.location.search || '');
    const _qMode = (_params.get('mode') || '').trim().toLowerCase();
    if (_qMode === 'path' || _qMode === 'exploration_path') _initMode = 'exploration_path';
    else if (_qMode === 'issues' || _qMode === 'all_issues') _initMode = 'all_issues';
    else if (_qMode === 'round' && _allRoundsInit.length > 0) _initMode = 'round';
    const _qRound = (_params.get('round') || '').trim();
    if (_qRound && _allRoundsInit.some(r => r.round_id === _qRound)) {
      _initRoundId = _qRound;
      _initMode = 'round';
    }
  } catch (_e) {}
  const _initRoundObj = _allRoundsInit.find(r => r.round_id === _initRoundId) || null;
  const _effectiveRoundFilter = (_initRoundObj && !_initRoundObj.refined) ? 'all' : _defaultRoundFilter;

  const state = {
    mode: _initMode,
    roundFilter: _effectiveRoundFilter,
    selectedRoundId: _initRoundId,
    mapMode: isDesktop() ? 'pip' : 'hidden',
    selectedPathId: (_initRoundObj && _initRoundObj.primary_path_id)
      ? _initRoundObj.primary_path_id
      : ((MODEL.paths && MODEL.paths.length > 0) ? MODEL.paths[0].path_id : null),
    selectedIssueKey: null,
    compareModes: {},
    annStates: {},
    pipSize: { width: null, height: null },
    theme: null,
    drawerOpen: false,
    stepsDrawerOpen: false,
    stepsOverlay: false,
    stepsDockPref: 'auto',
    displayCal: null,
    mapSelectedScreenId: null,
    mapFocusedScreenId: null,
    mapFitScale: 1,
    mapTransform: { scale: 1, tx: 24, ty: 24 }
  };
  let mapAnimRaf = 0;
  let mapInertiaRaf = 0;
  let clearPendingMapTap = () => {};
  let lightboxAnnScope = null;
  window.__annRegistry = {};

  const DEFAULT_DESKTOP_PX_PER_IN = 110.0;
  function calStorageKey() {
    const sw = (typeof screen !== 'undefined' && screen.width) ? screen.width : 1440;
    const sh = (typeof screen !== 'undefined' && screen.height) ? screen.height : 900;
    const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) ? window.devicePixelRatio : 1;
    return `autorefine.displayCalibration.v1::${sw}x${sh}@${dpr}`;
  }
  function loadDisplayCalibration() {
    const fallback = { mode: 'physical', pxPerIn: DEFAULT_DESKTOP_PX_PER_IN, calibrated: false };
    try {
      const raw = localStorage.getItem(calStorageKey());
      if (!raw) return fallback;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object') return fallback;
      const px = Number(parsed.pxPerIn);
      return {
        mode: parsed.mode === 'fit' ? 'fit' : 'physical',
        pxPerIn: (px >= 50 && px <= 220) ? px : DEFAULT_DESKTOP_PX_PER_IN,
        calibrated: Boolean(parsed.calibrated),
      };
    } catch (_err) {
      return fallback;
    }
  }
  function saveDisplayCalibration(nextCal) {
    state.displayCal = nextCal;
    try {
      localStorage.setItem(calStorageKey(), JSON.stringify(nextCal));
    } catch (_err) {}
  }
  state.displayCal = loadDisplayCalibration();

  function stepsIconSvg() {
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="4" cy="6" r="1" fill="currentColor"/><circle cx="4" cy="12" r="1" fill="currentColor"/><circle cx="4" cy="18" r="1" fill="currentColor"/></svg>';
  }
  function rulerIconSvg() {
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="7" width="18" height="10" rx="2"/><line x1="7" y1="7" x2="7" y2="11"/><line x1="11" y1="7" x2="11" y2="10"/><line x1="15" y1="7" x2="15" y2="11"/><line x1="19" y1="7" x2="19" y2="10"/></svg>';
  }

  function issueKeyOf(d) {
    return `${d.path_id}::${d.defect_id}`;
  }

  function allDefectsFlat() {
    const out = [];
    (MODEL.paths || []).forEach(p => {
      (p.defects || []).forEach(d => out.push({ ...d, path_title: p.title }));
    });
    return out;
  }

  function filteredDefects() {
    const catFilter = document.getElementById('filter-category').value;
    const stFilter = document.getElementById('filter-status').value;
    const roundSelectEl = document.getElementById('filter-round');
    const roundFilterVal = roundSelectEl ? roundSelectEl.value : 'all';
    const pathFilter = document.getElementById('filter-path').value;
    const query = document.getElementById('filter-search').value.trim().toLowerCase();
    return allDefectsFlat().filter(d => {
      if (catFilter !== 'all' && d.category !== catFilter) return false;
      if (stFilter !== 'all' && d.status !== stFilter) return false;
      if (roundFilterVal !== 'all' && String(d.round_id || '') !== roundFilterVal) return false;
      if (pathFilter !== 'all' && d.path_id !== pathFilter) return false;
      if (query) {
        const hay = `${d.title} ${d.scene_screen} ${d.fix_summary} ${d.path_title} ${d.round_label || ''}`.toLowerCase();
        if (!hay.includes(query)) return false;
      }
      return true;
    });
  }

  function visibleRounds() {
    const all = Array.isArray(MODEL.rounds) ? MODEL.rounds : [];
    if (state.roundFilter === 'refined') {
      return all.filter(r => Boolean(r.refined));
    }
    return all;
  }

  function formatDurationSec(sec) {
    const n = Number(sec);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n < 60) return `${Math.round(n)}s`;
    const mins = Math.floor(n / 60);
    const rem = Math.round(n % 60);
    return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
  }

  function effectiveTheme() {
    const explicit = document.documentElement.getAttribute('data-theme');
    if (explicit === 'dark' || explicit === 'light') return explicit;
    return (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
  }

  function themeIconSvg(theme) {
    if (theme === 'dark') {
      return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
    }
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
  }

  function infoIconSvg() {
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><line x1="12" y1="16" x2="12" y2="12"/><circle cx="12" cy="8" r="0.6" fill="currentColor"/></svg>';
  }

  function getAnnState(scopeKey, hasAudit, hasDiff) {
    const key = String(scopeKey || '__default__');
    if (!state.annStates[key]) {
      state.annStates[key] = { audit: true, diff: !hasAudit };
    }
    return state.annStates[key];
  }

  function annScopeClassNames(scopeKey, hasAudit, hasDiff) {
    const st = getAnnState(scopeKey, hasAudit, hasDiff);
    const cls = [];
    if (!st.audit) cls.push('ann-audit-off');
    if (!st.diff) cls.push('ann-diff-off');
    return cls.join(' ');
  }

  function renderAnnToggleControlsHtml(scopeKey, hasAudit, hasDiff) {
    if (!hasAudit && !hasDiff) return '';
    const st = getAnnState(scopeKey, hasAudit, hasDiff);
    const scopeAttr = esc(scopeKey || '__default__');
    let btns = '';
    if (hasAudit) {
      const act = st.audit ? 'active' : '';
      const prs = st.audit ? 'true' : 'false';
      btns += `<button class="btn ann-toggle-btn ${act}" type="button" data-ann-scope="${scopeAttr}" data-toggle-ann="audit" aria-pressed="${prs}" title="Toggle AI Audit annotations"><span class="ann-toggle-dot" aria-hidden="true"></span><span>Audit</span></button>`;
    }
    if (hasDiff) {
      const act = st.diff ? 'active' : '';
      const prs = st.diff ? 'true' : 'false';
      btns += `<button class="btn ann-toggle-btn ${act}" type="button" data-ann-scope="${scopeAttr}" data-toggle-ann="diff" aria-pressed="${prs}" title="Toggle Pixel Diff regions"><span class="ann-toggle-dot-diff" aria-hidden="true"></span><span>Pixel Diff</span></button>`;
    }
    return `<span class="ann-toggle-group">${btns}</span>`;
  }

  function syncAnnotationScope(scopeKey) {
    const key = String(scopeKey || '__default__');
    const st = getAnnState(key, true, true);
    document.querySelectorAll('.compare-section[data-ann-scope]').forEach(sec => {
      if (sec.getAttribute('data-ann-scope') !== key) return;
      sec.classList.toggle('ann-audit-off', !st.audit);
      sec.classList.toggle('ann-diff-off', !st.diff);
      sec.querySelectorAll('[data-toggle-ann="audit"]').forEach(btn => {
        btn.classList.toggle('active', st.audit);
        btn.setAttribute('aria-pressed', st.audit ? 'true' : 'false');
      });
      sec.querySelectorAll('[data-toggle-ann="diff"]').forEach(btn => {
        btn.classList.toggle('active', st.diff);
        btn.setAttribute('aria-pressed', st.diff ? 'true' : 'false');
      });
    });
    if (lightboxAnnScope === key && lightbox) {
      lightbox.classList.toggle('ann-audit-off', !st.audit);
      lightbox.classList.toggle('ann-diff-off', !st.diff);
      if (lightboxAnnAuditBtn) {
        lightboxAnnAuditBtn.classList.toggle('active', st.audit);
        lightboxAnnAuditBtn.setAttribute('aria-pressed', st.audit ? 'true' : 'false');
      }
      if (lightboxAnnDiffBtn) {
        lightboxAnnDiffBtn.classList.toggle('active', st.diff);
        lightboxAnnDiffBtn.setAttribute('aria-pressed', st.diff ? 'true' : 'false');
      }
    }
  }

  function toggleAnnotationSource(scopeKey, source) {
    const key = String(scopeKey || '__default__');
    const st = getAnnState(key, true, true);
    if (source === 'diff') st.diff = !st.diff;
    else st.audit = !st.audit;
    syncAnnotationScope(key);
  }

  function clampPipSize(width, height) {
    const minW = 280;
    const minH = 180;
    const maxW = Math.max(minW, Math.floor(window.innerWidth * 0.5));
    const maxH = Math.max(minH, Math.min(Math.floor(window.innerHeight * 0.78), window.innerHeight - 48));
    return {
      width: Math.max(minW, Math.min(maxW, Math.round(width))),
      height: Math.max(minH, Math.min(maxH, Math.round(height)))
    };
  }

  function applyPipSize() {
    const mapView = document.getElementById('map-view');
    const appShell = document.querySelector('.app-shell');
    if (!mapView || !appShell) return;
    if (state.mapMode !== 'pip' || !isDesktop()) {
      mapView.style.width = '';
      mapView.style.height = '';
      mapView.classList.remove('pip-wide');
      appShell.style.removeProperty('--pip-clearance');
      return;
    }
    if (state.pipSize.width && state.pipSize.height) {
      const clamped = clampPipSize(state.pipSize.width, state.pipSize.height);
      state.pipSize = clamped;
      mapView.style.width = clamped.width + 'px';
      mapView.style.height = clamped.height + 'px';
      mapView.classList.toggle('pip-wide', clamped.width >= 460);
      appShell.style.setProperty('--pip-clearance', (clamped.height + 48) + 'px');
    } else {
      mapView.style.width = '';
      mapView.style.height = '';
      mapView.classList.remove('pip-wide');
      appShell.style.removeProperty('--pip-clearance');
    }
  }

  function syncThemeIcons() {
    const icon = themeIconSvg(effectiveTheme());
    ['theme-toggle', 'mobile-theme-toggle'].forEach(id => {
      const el = document.getElementById(id);
      if (el) el.innerHTML = icon;
    });
  }

  function toggleTheme() {
    const next = effectiveTheme() === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    state.theme = next;
    try { localStorage.setItem('auto-refine-theme', next); } catch (_e) {}
    syncThemeIcons();
  }

  function pushOverlayHistory() {
    if (typeof history !== 'undefined' && history.pushState) {
      const cur = history.state;
      if (!cur || !cur.autoRefineOverlay) {
        try { history.pushState({ autoRefineOverlay: true }, ''); } catch (_err) {}
      }
    }
  }
  function popOverlayHistoryIfNeeded() {
    if (typeof history !== 'undefined' && history.replaceState) {
      const cur = history.state;
      if (cur && cur.autoRefineOverlay) {
        try { history.replaceState(null, ''); } catch (_err) {}
      }
    }
  }

  const infoModal = document.getElementById('info-modal');
  function openInfoModal(opts = {}) {
    const s = MODEL.stats;
    const pct = s.paths_total > 0 ? Math.round((s.paths_passed / s.paths_total) * 100) : 0;
    const sources = (MODEL.discovery_sources || []).join(', ');
    document.getElementById('info-modal-body').innerHTML = `
      <div>
        <div class="micro-label">${esc(MODEL.platform || 'Multi-Platform')}</div>
        <div style="font-size:17px; font-weight:650; margin-top:2px;">${esc(MODEL.app_name || 'Auto Refine')}</div>
      </div>
      <div class="info-grid">
        <div>
          <div class="micro-label">Path Coverage</div>
          <div class="info-val">${s.paths_passed} / ${s.paths_total} (${pct}%)</div>
        </div>
        <div>
          <div class="micro-label">Mapped Screens</div>
          <div class="info-val">${s.screens_total}</div>
        </div>
        <div>
          <div class="micro-label">Fixed Issues</div>
          <div class="info-val">${s.defects_fixed} / ${s.defects_total}</div>
          <div class="muted">${s.defects_static} static &middot; ${s.defects_motion} motion</div>
        </div>
        <div>
          <div class="micro-label">Refinement Rounds</div>
          <div class="info-val">${s.rounds_total || 0}</div>
          <div class="muted">${s.rounds_refined || 0} refined</div>
        </div>
        <div>
          <div class="micro-label">Offline Media</div>
          <div class="info-val">${s.packaged_media_files} files</div>
        </div>
      </div>
      <div class="info-meta">
        <div><strong>Session:</strong> <span class="mono">${esc(MODEL.session_id)}</span></div>
        <div><strong>Discovered from:</strong> <span class="mono">${esc(sources || 'accessibility_tree')}</span></div>
        <div><strong>Generated:</strong> <span class="mono">${esc(MODEL.generated_at)}</span></div>
      </div>
    `;
    if (infoModal.classList.contains('hidden')) {
      infoModal.classList.remove('hidden');
      syncOverlayScrollLock();
      if (!opts.fromPopstate && !isDesktop()) pushOverlayHistory();
    }
  }
  function closeInfoModal(opts = {}) {
    if (!infoModal.classList.contains('hidden')) {
      infoModal.classList.add('hidden');
      syncOverlayScrollLock();
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }
  }
  document.getElementById('info-close-btn').addEventListener('click', () => closeInfoModal());
  infoModal.addEventListener('click', (e) => { if (e.target === infoModal) closeInfoModal(); });

  const lightbox = document.getElementById('lightbox');
  const lightboxCaption = document.getElementById('lightbox-caption');
  const lightboxSideSwitch = document.getElementById('lightbox-side-switch');
  const lightboxSideBeforeBtn = document.getElementById('lightbox-side-before');
  const lightboxSideAfterBtn = document.getElementById('lightbox-side-after');
  const lightboxViewport = document.getElementById('lightbox-viewport');
  const lightboxTransform = document.getElementById('lightbox-transform');
  const lightboxStage = document.getElementById('lightbox-stage');
  const lightboxImg = document.getElementById('lightbox-img');
  const lightboxAnnLayer = document.getElementById('lightbox-ann-layer');
  const lightboxClose = document.getElementById('lightbox-close');
  const lightboxFooterClose = document.getElementById('lightbox-footer-close');
  const lightboxAnnAuditBtn = document.getElementById('lightbox-ann-audit-btn');
  const lightboxAnnDiffBtn = document.getElementById('lightbox-ann-diff-btn');
  const lightboxZoomIn = document.getElementById('lightbox-zoom-in');
  const lightboxZoomOut = document.getElementById('lightbox-zoom-out');
  const lightboxZoomReset = document.getElementById('lightbox-zoom-reset');

  const lightboxState = { scale: 1, tx: 0, ty: 0, baseW: 0, baseH: 0 };
  const lightboxContext = { sourceEl: null, pair: null, annotations: [], side: 'both', scopeKey: null, hintW: 0, hintH: 0, animTimer: null };
  const prefersReducedMotion = () => Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  function clearLightboxAnimTransition() {
    if (lightboxContext.animTimer) {
      clearTimeout(lightboxContext.animTimer);
      lightboxContext.animTimer = null;
    }
    if (lightboxTransform) lightboxTransform.style.transition = '';
  }

  function clampLightboxTransform() {
    if (!lightboxViewport) return;
    const vw = lightboxViewport.clientWidth || window.innerWidth;
    const vh = lightboxViewport.clientHeight || window.innerHeight;
    const s = Math.max(1.0, Math.min(6.0, lightboxState.scale));
    lightboxState.scale = s;
    const scaledW = lightboxState.baseW * s;
    const scaledH = lightboxState.baseH * s;
    if (scaledW <= vw) {
      lightboxState.tx = (vw - scaledW) / 2;
    } else {
      const minX = vw - scaledW - 24;
      const maxX = 24;
      lightboxState.tx = Math.max(minX, Math.min(maxX, lightboxState.tx));
    }
    if (scaledH <= vh) {
      lightboxState.ty = (vh - scaledH) / 2;
    } else {
      const minY = vh - scaledH - 24;
      const maxY = 24;
      lightboxState.ty = Math.max(minY, Math.min(maxY, lightboxState.ty));
    }
  }

  function applyLightboxTransform() {
    clampLightboxTransform();
    if (lightboxTransform) {
      lightboxTransform.style.transform = `translate(${lightboxState.tx}px, ${lightboxState.ty}px) scale(${lightboxState.scale})`;
    }
    if (lightboxZoomReset) {
      lightboxZoomReset.textContent = Math.round(lightboxState.scale * 100) + '%';
    }
  }

  function fitLightboxImage(hintW = 0, hintH = 0) {
    if (!lightboxViewport || !lightboxStage || !lightboxImg) return;
    const vw = lightboxViewport.clientWidth || window.innerWidth;
    const vh = lightboxViewport.clientHeight || window.innerHeight;
    const pad = isDesktop() ? 32 : 16;
    const natW = lightboxImg.naturalWidth || hintW || lightboxContext.hintW || 800;
    const natH = lightboxImg.naturalHeight || hintH || lightboxContext.hintH || 600;
    const availW = Math.max(120, vw - pad * 2);
    const availH = Math.max(120, vh - pad * 2);
    const fitRatio = Math.min(availW / natW, availH / natH);
    const baseW = Math.max(60, Math.round(natW * fitRatio));
    const baseH = Math.max(60, Math.round(natH * fitRatio));
    lightboxStage.style.width = baseW + 'px';
    lightboxStage.style.height = baseH + 'px';
    lightboxState.baseW = baseW;
    lightboxState.baseH = baseH;
    lightboxState.scale = 1;
    lightboxState.tx = (vw - baseW) / 2;
    lightboxState.ty = (vh - baseH) / 2;
    applyLightboxTransform();
  }

  function zoomLightboxBy(factor, anchorX, anchorY) {
    if (!lightboxViewport) return;
    clearLightboxAnimTransition();
    const vw = lightboxViewport.clientWidth || window.innerWidth;
    const vh = lightboxViewport.clientHeight || window.innerHeight;
    const cx = typeof anchorX === 'number' ? anchorX : vw / 2;
    const cy = typeof anchorY === 'number' ? anchorY : vh / 2;
    const oldScale = lightboxState.scale;
    const nextScale = Math.max(1.0, Math.min(6.0, oldScale * factor));
    const ratio = nextScale / oldScale;
    lightboxState.scale = nextScale;
    lightboxState.tx = cx - (cx - lightboxState.tx) * ratio;
    lightboxState.ty = cy - (cy - lightboxState.ty) * ratio;
    applyLightboxTransform();
  }

  function wireLightboxViewport() {
    if (!lightbox || !lightboxViewport) return;
    const lbPointers = new Map();
    const g = { mode: 'none', startX: 0, startY: 0, origTx: 0, origTy: 0, startDist: 1, startScale: 1, startMidX: 0, startMidY: 0, movedDist: 0 };
    let lastTapTime = 0;
    let lastTapX = 0;
    let lastTapY = 0;

    const getTwo = () => Array.from(lbPointers.values()).slice(0, 2);
    const beginPinch = () => {
      const [p1, p2] = getTwo();
      const rect = lightboxViewport.getBoundingClientRect();
      g.mode = 'pinch';
      g.startDist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
      g.startScale = lightboxState.scale;
      g.origTx = lightboxState.tx;
      g.origTy = lightboxState.ty;
      g.startMidX = (p1.x + p2.x) / 2 - rect.left;
      g.startMidY = (p1.y + p2.y) / 2 - rect.top;
      g.movedDist = 12;
    };
    const beginPan = (pt) => {
      g.mode = 'pan';
      g.startX = pt.x;
      g.startY = pt.y;
      g.origTx = lightboxState.tx;
      g.origTy = lightboxState.ty;
    };

    lightboxViewport.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      clearLightboxAnimTransition();
      lbPointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      try { lightboxViewport.setPointerCapture(e.pointerId); } catch (_err) {}
      lightboxViewport.classList.add('dragging');
      if (lbPointers.size === 1) {
        g.movedDist = 0;
        beginPan({ x: e.clientX, y: e.clientY });
      } else if (lbPointers.size >= 2) {
        beginPinch();
      }
    });

    lightboxViewport.addEventListener('pointermove', (e) => {
      if (!lbPointers.has(e.pointerId)) return;
      lbPointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (lbPointers.size >= 2) {
        if (g.mode !== 'pinch') beginPinch();
        const [p1, p2] = getTwo();
        const rect = lightboxViewport.getBoundingClientRect();
        const curDist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
        const curMidX = (p1.x + p2.x) / 2 - rect.left;
        const curMidY = (p1.y + p2.y) / 2 - rect.top;
        const nextScale = Math.max(1.0, Math.min(6.0, g.startScale * (curDist / g.startDist)));
        const ratio = nextScale / g.startScale;
        lightboxState.scale = nextScale;
        lightboxState.tx = curMidX - (g.startMidX - g.origTx) * ratio;
        lightboxState.ty = curMidY - (g.startMidY - g.origTy) * ratio;
        g.movedDist = Math.max(g.movedDist, 12);
        applyLightboxTransform();
      } else if (lbPointers.size === 1 && g.mode === 'pan') {
        const dx = e.clientX - g.startX;
        const dy = e.clientY - g.startY;
        g.movedDist = Math.max(g.movedDist, Math.hypot(dx, dy));
        if (lightboxState.scale > 1.01) {
          lightboxState.tx = g.origTx + dx;
          lightboxState.ty = g.origTy + dy;
          applyLightboxTransform();
        }
      }
    });

    const endLbPtr = (e) => {
      if (!lbPointers.has(e.pointerId)) return;
      lbPointers.delete(e.pointerId);
      try { lightboxViewport.releasePointerCapture(e.pointerId); } catch (_err) {}
      if (lbPointers.size >= 2) {
        beginPinch();
      } else if (lbPointers.size === 1) {
        beginPan(Array.from(lbPointers.values())[0]);
      } else {
        const wasTap = g.mode === 'pan' && g.movedDist < 8;
        g.mode = 'none';
        lightboxViewport.classList.remove('dragging');
        if (wasTap) {
          const now = Date.now();
          const rect = lightboxViewport.getBoundingClientRect();
          const tapX = e.clientX - rect.left;
          const tapY = e.clientY - rect.top;
          if (now - lastTapTime < 300 && Math.hypot(tapX - lastTapX, tapY - lastTapY) < 32) {
            lastTapTime = 0;
            if (lightboxState.scale > 1.05) fitLightboxImage();
            else zoomLightboxBy(2.5, tapX, tapY);
          } else {
            lastTapTime = now;
            lastTapX = tapX;
            lastTapY = tapY;
            if (e.target === lightboxViewport && lightboxState.scale <= 1.02) {
              closeZoom();
            }
          }
        }
      }
    };
    lightboxViewport.addEventListener('pointerup', endLbPtr);
    lightboxViewport.addEventListener('pointercancel', endLbPtr);
    lightboxViewport.addEventListener('touchmove', (e) => {
      if (!lightbox.classList.contains('hidden')) e.preventDefault();
    }, { passive: false });
    ['gesturestart', 'gesturechange', 'gestureend'].forEach(evtName => {
      lightbox.addEventListener(evtName, (e) => e.preventDefault(), { passive: false });
    });
    lightboxViewport.addEventListener('wheel', (e) => {
      e.preventDefault();
      const rect = lightboxViewport.getBoundingClientRect();
      const factor = e.deltaY < 0 ? 1.15 : 0.87;
      zoomLightboxBy(factor, e.clientX - rect.left, e.clientY - rect.top);
    }, { passive: false });
  }

  function closeZoom(opts = {}) {
    if (!lightbox.classList.contains('hidden')) {
      clearLightboxAnimTransition();
      const srcEl = lightboxContext.sourceEl;
      if (srcEl && srcEl.isConnected && lightboxTransform && lightboxViewport && lightboxState.baseW > 0 && !prefersReducedMotion()) {
        const srcRect = srcEl.getBoundingClientRect();
        const vpRect = lightboxViewport.getBoundingClientRect();
        if (srcRect.width >= 16 && srcRect.height >= 16 && srcRect.bottom > 0 && srcRect.top < window.innerHeight) {
          const endScale = Math.max(0.08, Math.min(srcRect.width / lightboxState.baseW, srcRect.height / lightboxState.baseH));
          const endTx = (srcRect.left - vpRect.left) + (srcRect.width - lightboxState.baseW * endScale) / 2;
          const endTy = (srcRect.top - vpRect.top) + (srcRect.height - lightboxState.baseH * endScale) / 2;
          lightboxTransform.style.transition = 'transform 200ms cubic-bezier(0.32, 0, 0.67, 0)';
          lightboxTransform.style.transform = `translate(${endTx}px, ${endTy}px) scale(${endScale})`;
        }
      }
      lightbox.classList.add('hidden');
      document.body.classList.remove('lightbox-open');
      lightboxContext.animTimer = setTimeout(() => {
        clearLightboxAnimTransition();
        if (lightbox.classList.contains('hidden') && lightboxAnnLayer) {
          lightboxAnnLayer.innerHTML = '';
        }
      }, 220);
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }
  }
  function syncLightboxSideSwitch() {
    const hasPair = Boolean(lightboxContext.pair && lightboxContext.pair.beforeSrc && lightboxContext.pair.afterSrc);
    if (lightboxSideSwitch) lightboxSideSwitch.classList.toggle('hidden', !hasPair);
    if (lightboxSideBeforeBtn) lightboxSideBeforeBtn.classList.toggle('active', lightboxContext.side === 'before');
    if (lightboxSideAfterBtn) lightboxSideAfterBtn.classList.toggle('active', lightboxContext.side === 'after');
  }
  function switchLightboxSide(targetSide) {
    const pair = lightboxContext.pair;
    if (!pair || !pair.beforeSrc || !pair.afterSrc) return;
    const nextSide = targetSide === 'before' ? 'before' : 'after';
    if (nextSide === lightboxContext.side) return;
    const nextSrc = nextSide === 'before' ? pair.beforeSrc : pair.afterSrc;
    const nextCap = nextSide === 'before' ? (pair.beforeLabel || 'Before') : (pair.afterLabel || 'After');
    lightboxContext.side = nextSide;
    if (lightboxCaption) lightboxCaption.textContent = nextCap;
    if (lightboxAnnLayer) {
      lightboxAnnLayer.innerHTML = renderAnnotationBoxesHtml(lightboxContext.annotations, nextSide, { isAfterVariant: nextSide === 'after' });
    }
    syncLightboxSideSwitch();
    if (lightboxImg) lightboxImg.src = nextSrc;
  }
  if (lightboxSideBeforeBtn) lightboxSideBeforeBtn.addEventListener('click', (e) => { e.stopPropagation(); switchLightboxSide('before'); });
  if (lightboxSideAfterBtn) lightboxSideAfterBtn.addEventListener('click', (e) => { e.stopPropagation(); switchLightboxSide('after'); });
  if (lightboxClose) {
    lightboxClose.addEventListener('click', (e) => {
      e.stopPropagation();
      closeZoom();
    });
  }
  if (lightboxFooterClose) {
    lightboxFooterClose.addEventListener('click', (e) => {
      e.stopPropagation();
      closeZoom();
    });
  }
  if (lightboxZoomIn) lightboxZoomIn.addEventListener('click', () => zoomLightboxBy(1.35));
  if (lightboxZoomOut) lightboxZoomOut.addEventListener('click', () => zoomLightboxBy(1 / 1.35));
  if (lightboxZoomReset) lightboxZoomReset.addEventListener('click', () => {
    clearLightboxAnimTransition();
    fitLightboxImage();
  });
  if (lightboxAnnAuditBtn) {
    lightboxAnnAuditBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleAnnotationSource(lightboxAnnScope || '__lightbox__', 'audit');
    });
  }
  if (lightboxAnnDiffBtn) {
    lightboxAnnDiffBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleAnnotationSource(lightboxAnnScope || '__lightbox__', 'diff');
    });
  }
  if (lightboxImg) {
    lightboxImg.addEventListener('load', () => {
      if (!lightbox.classList.contains('hidden')) {
        if (lightboxState.scale <= 1.01) fitLightboxImage();
      }
    });
  }
  function openZoom(src, annotations, side, caption, scopeKey, opts = {}) {
    if (!src) return;
    clearLightboxAnimTransition();
    const list = Array.isArray(annotations) ? annotations : [];
    const targetSide = side || 'both';
    const hasAudit = list.some(a => (a.source || 'audit') === 'audit');
    const hasDiff = list.some(a => a.source === 'diff');
    const sourceEl = opts && opts.sourceEl ? opts.sourceEl : null;
    const pair = (opts && opts.pair && opts.pair.beforeSrc && opts.pair.afterSrc) ? opts.pair : null;
    let hintW = 0;
    let hintH = 0;
    if (sourceEl) {
      const refImg = sourceEl.tagName === 'IMG'
        ? sourceEl
        : (sourceEl.querySelector(`img[src="${src}"]`) || sourceEl.querySelector('img'));
      if (refImg && refImg.naturalWidth > 0) {
        hintW = refImg.naturalWidth;
        hintH = refImg.naturalHeight;
      }
    }
    lightboxAnnScope = scopeKey || '__lightbox__';
    lightboxContext.sourceEl = sourceEl;
    lightboxContext.pair = pair;
    lightboxContext.annotations = list;
    lightboxContext.side = targetSide;
    lightboxContext.scopeKey = lightboxAnnScope;
    lightboxContext.hintW = hintW;
    lightboxContext.hintH = hintH;
    getAnnState(lightboxAnnScope, hasAudit, hasDiff);
    if (lightboxCaption) lightboxCaption.textContent = caption || 'Image Preview';
    if (lightboxAnnLayer) {
      lightboxAnnLayer.innerHTML = renderAnnotationBoxesHtml(list, targetSide, { isAfterVariant: targetSide === 'after' });
    }
    if (lightboxAnnAuditBtn) {
      lightboxAnnAuditBtn.classList.toggle('hidden', !hasAudit);
    }
    if (lightboxAnnDiffBtn) {
      lightboxAnnDiffBtn.classList.toggle('hidden', !hasDiff);
    }
    syncLightboxSideSwitch();
    syncAnnotationScope(lightboxAnnScope);
    lightboxImg.src = src;
    if (lightbox.classList.contains('hidden')) {
      lightbox.classList.remove('hidden');
      document.body.classList.add('lightbox-open');
      if (!isDesktop()) pushOverlayHistory();
    }
    fitLightboxImage(hintW, hintH);
    const srcRect = (sourceEl && sourceEl.getBoundingClientRect) ? sourceEl.getBoundingClientRect() : null;
    if (srcRect && srcRect.width >= 16 && srcRect.height >= 16 && lightboxViewport && lightboxTransform && !prefersReducedMotion()) {
      const vpRect = lightboxViewport.getBoundingClientRect();
      const startScale = Math.max(0.08, Math.min(srcRect.width / lightboxState.baseW, srcRect.height / lightboxState.baseH));
      const startTx = (srcRect.left - vpRect.left) + (srcRect.width - lightboxState.baseW * startScale) / 2;
      const startTy = (srcRect.top - vpRect.top) + (srcRect.height - lightboxState.baseH * startScale) / 2;
      lightboxTransform.style.transition = 'none';
      lightboxTransform.style.transform = `translate(${startTx}px, ${startTy}px) scale(${startScale})`;
      void lightboxTransform.offsetWidth;
      lightboxTransform.style.transition = 'transform 280ms cubic-bezier(0.2, 0.9, 0.2, 1)';
      applyLightboxTransform();
      lightboxContext.animTimer = setTimeout(() => {
        clearLightboxAnimTransition();
      }, 300);
    } else {
      requestAnimationFrame(() => fitLightboxImage(hintW, hintH));
    }
  }

  let lockedScrollY = 0;
  function syncOverlayScrollLock() {
    const calVisible = Boolean(typeof calModal !== 'undefined' && calModal && !calModal.classList.contains('hidden'));
    const infoVisible = Boolean(infoModal && !infoModal.classList.contains('hidden'));
    const mobileSheetOpen = isMobileLayout() && (state.drawerOpen || state.stepsDrawerOpen || calVisible || infoVisible);
    const desktopOverlayOpen = !isMobileLayout() && ((state.stepsOverlay && state.stepsDrawerOpen) || calVisible || infoVisible);
    const appShell = document.querySelector('.app-shell');
    if (appShell) appShell.classList.toggle('overlay-pane-lock', desktopOverlayOpen);
    const wasLocked = document.body.classList.contains('drawer-scroll-lock');
    if (mobileSheetOpen && !wasLocked) {
      lockedScrollY = window.scrollY || window.pageYOffset || 0;
      document.body.style.top = `-${lockedScrollY}px`;
      document.body.classList.add('drawer-scroll-lock');
    } else if (!mobileSheetOpen && wasLocked) {
      document.body.classList.remove('drawer-scroll-lock');
      document.body.style.top = '';
      window.scrollTo(0, lockedScrollY);
    }
  }
  function wireOverlayScrollContainment() {
    const backdrop = document.getElementById('drawer-backdrop');
    if (backdrop) {
      ['touchmove', 'wheel'].forEach(evtName => {
        backdrop.addEventListener(evtName, (e) => {
          if (!backdrop.classList.contains('hidden')) e.preventDefault();
        }, { passive: false });
      });
    }
    const guardDrawerScroll = (drawerId, scrollerSelector) => {
      const drawerEl = document.getElementById(drawerId);
      if (!drawerEl) return;
      let touchStartY = 0;
      drawerEl.addEventListener('touchstart', (e) => {
        if (e.touches && e.touches.length > 0) touchStartY = e.touches[0].clientY;
      }, { passive: true });
      drawerEl.addEventListener('touchmove', (e) => {
        if (!drawerEl.classList.contains('open')) return;
        if (!isMobileLayout() && !state.stepsOverlay) return;
        const scroller = e.target && e.target.closest ? e.target.closest(scrollerSelector) : null;
        if (!scroller || scroller.scrollHeight <= scroller.clientHeight + 1) {
          e.preventDefault();
          return;
        }
        if (e.touches && e.touches.length > 0) {
          const dy = e.touches[0].clientY - touchStartY;
          const atTop = scroller.scrollTop <= 0 && dy > 0;
          const atBottom = (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1) && dy < 0;
          if (atTop || atBottom) e.preventDefault();
        }
      }, { passive: false });
      drawerEl.addEventListener('wheel', (e) => {
        if (!drawerEl.classList.contains('open')) return;
        if (!isMobileLayout() && !state.stepsOverlay) return;
        const scroller = e.target && e.target.closest ? e.target.closest(scrollerSelector) : null;
        if (!scroller || scroller.scrollHeight <= scroller.clientHeight + 1) {
          e.preventDefault();
          return;
        }
        const atTop = scroller.scrollTop <= 0 && e.deltaY < 0;
        const atBottom = (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1) && e.deltaY > 0;
        if (atTop || atBottom) e.preventDefault();
      }, { passive: false });
    };
    guardDrawerScroll('steps-drawer', '#steps-panel-body, .steps-drawer-list, .steps-scroll');
    guardDrawerScroll('nav-drawer', '.sidebar-scroll');
  }

  function syncBackdrop() {
    const anyOpen = state.drawerOpen || (state.stepsDrawerOpen && (state.stepsOverlay || isMobileLayout()));
    document.getElementById('drawer-backdrop').classList.toggle('hidden', !anyOpen);
    syncOverlayScrollLock();
  }
  function openDrawer(opts = {}) {
    if (state.stepsDrawerOpen) closeStepsDrawer({ fromPopstate: true });
    if (!state.drawerOpen) {
      state.drawerOpen = true;
      document.getElementById('nav-drawer').classList.add('open');
      syncBackdrop();
      if (!opts.fromPopstate && !isDesktop()) pushOverlayHistory();
    }
  }
  function closeDrawer(opts = {}) {
    if (state.drawerOpen) {
      state.drawerOpen = false;
      document.getElementById('nav-drawer').classList.remove('open');
      syncBackdrop();
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }
  }
  function openStepsDrawer(opts = {}) {
    if (state.drawerOpen) closeDrawer({ fromPopstate: true });
    if (!state.stepsDrawerOpen) {
      state.stepsDrawerOpen = true;
      document.getElementById('steps-drawer').classList.add('open');
      syncBackdrop();
      if (!opts.fromPopstate && !isDesktop()) pushOverlayHistory();
    }
  }
  function closeStepsDrawer(opts = {}) {
    if (state.stepsDrawerOpen) {
      state.stepsDrawerOpen = false;
      document.getElementById('steps-drawer').classList.remove('open');
      syncBackdrop();
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }
  }
  function updateStepsControlsUi() {
    const topBtn = document.getElementById('top-steps-btn');
    const closeBtn = document.getElementById('steps-close-btn');
    if (topBtn) {
      const p = activeStepsContext().path;
      const cnt = (p && p.steps) ? p.steps.length : 0;
      if (state.stepsOverlay) topBtn.textContent = cnt > 0 ? `Steps (${cnt})` : 'Steps';
      else topBtn.textContent = 'Hide Steps';
    }
    if (closeBtn) {
      closeBtn.innerHTML = state.stepsOverlay ? '&times;' : '&rsaquo;';
      closeBtn.title = state.stepsOverlay ? 'Close Exploration Steps' : 'Collapse Exploration Steps panel';
    }
  }
  function syncResponsiveStepsLayout() {
    const appShell = document.querySelector('.app-shell');
    if (!appShell) return;
    if (isMobileLayout()) {
      state.stepsOverlay = true;
      appShell.classList.add('steps-overlay-mode');
      updateStepsControlsUi();
      syncBackdrop();
      return;
    }
    const dd = MODEL.device_display || {};
    const ff = String(dd.form_factor || '').toLowerCase();
    const wideMedia = (ff === 'tablet' || ff === 'desktop');
    const autoThresh = wideMedia ? 1440 : 1280;
    let shouldOverlay = false;
    if (state.stepsDockPref === 'collapsed') shouldOverlay = true;
    else if (state.stepsDockPref === 'docked') shouldOverlay = window.innerWidth < 1020;
    else shouldOverlay = window.innerWidth < autoThresh;

    state.stepsOverlay = shouldOverlay;
    appShell.classList.toggle('steps-overlay-mode', shouldOverlay);
    if (!shouldOverlay && state.stepsDrawerOpen) {
      state.stepsDrawerOpen = false;
      document.getElementById('steps-drawer').classList.remove('open');
    }
    updateStepsControlsUi();
    syncBackdrop();
  }
  function toggleDesktopSteps() {
    const dd = MODEL.device_display || {};
    const ff = String(dd.form_factor || '').toLowerCase();
    const autoThresh = (ff === 'tablet' || ff === 'desktop') ? 1440 : 1280;
    if (state.stepsOverlay) {
      if (!isMobileLayout() && window.innerWidth >= autoThresh && state.stepsDockPref === 'collapsed') {
        state.stepsDockPref = 'auto';
        closeStepsDrawer({ fromPopstate: true });
        syncResponsiveStepsLayout();
        applyPhysicalMediaBounds();
        return;
      }
      if (state.stepsDrawerOpen) closeStepsDrawer();
      else openStepsDrawer();
      return;
    }
    state.stepsDockPref = 'collapsed';
    syncResponsiveStepsLayout();
    applyPhysicalMediaBounds();
  }
  document.getElementById('drawer-backdrop').addEventListener('click', () => {
    closeDrawer();
    closeStepsDrawer();
  });
  document.getElementById('sheet-close-btn').addEventListener('click', () => closeDrawer());
  document.getElementById('steps-close-btn').addEventListener('click', () => {
    if (state.stepsOverlay) {
      closeStepsDrawer();
    } else {
      state.stepsDockPref = 'collapsed';
      syncResponsiveStepsLayout();
      applyPhysicalMediaBounds();
    }
  });

  const calModal = document.getElementById('calibration-modal');
  function syncCalibrationModalUi() {
    const cal = state.displayCal || loadDisplayCalibration();
    const dd = MODEL.device_display || {};
    const sumEl = document.getElementById('cal-device-summary');
    if (sumEl) {
      if (dd.physical_width_mm && dd.physical_height_mm) {
        sumEl.textContent = `Target: ${dd.device_name || 'Captured Device'} (${dd.physical_width_mm} × ${dd.physical_height_mm} mm @ ${dd.ppi || 0} PPI). Bounded automatically to remaining stage space.`;
      } else {
        sumEl.textContent = 'Calibrate your viewer monitor density so screenshots match physical dimensions when stage space allows.';
      }
    }
    document.querySelectorAll('[data-cal-mode]').forEach(btn => {
      btn.classList.toggle('active', btn.getAttribute('data-cal-mode') === cal.mode);
    });
    const slider = document.getElementById('cal-pxpin-slider');
    if (slider) slider.value = String(cal.pxPerIn);
    const readout = document.getElementById('cal-pxpin-readout');
    if (readout) readout.textContent = `${Number(cal.pxPerIn).toFixed(1)} px/in${cal.calibrated ? ' (saved)' : ' (default)'}`;
    const cardPx = Math.round((85.6 / 25.4) * Number(cal.pxPerIn));
    const cardRuler = document.getElementById('cal-card-ruler');
    const cardPxEl = document.getElementById('cal-card-px');
    if (cardRuler) cardRuler.style.width = `${cardPx}px`;
    if (cardPxEl) cardPxEl.textContent = `${cardPx} px`;
    document.querySelectorAll('#cal-presets [data-cal-pxpin]').forEach(btn => {
      const v = parseFloat(btn.getAttribute('data-cal-pxpin') || '0');
      btn.classList.toggle('active', Math.abs(v - Number(cal.pxPerIn)) < 0.6);
    });
  }
  function openCalibrationModal(opts = {}) {
    syncCalibrationModalUi();
    if (calModal.classList.contains('hidden')) {
      calModal.classList.remove('hidden');
      syncOverlayScrollLock();
      if (!opts.fromPopstate && !isDesktop()) pushOverlayHistory();
    }
  }
  function closeCalibrationModal(opts = {}) {
    if (!calModal.classList.contains('hidden')) {
      calModal.classList.add('hidden');
      syncOverlayScrollLock();
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }
  }
  document.getElementById('cal-close-btn').addEventListener('click', () => closeCalibrationModal());
  document.getElementById('cal-done-btn').addEventListener('click', () => closeCalibrationModal());
  calModal.addEventListener('click', (e) => { if (e.target === calModal) closeCalibrationModal(); });
  document.querySelectorAll('[data-cal-mode]').forEach(btn => {
    btn.addEventListener('click', () => {
      const cal = state.displayCal || loadDisplayCalibration();
      saveDisplayCalibration({ ...cal, mode: btn.getAttribute('data-cal-mode') === 'fit' ? 'fit' : 'physical' });
      syncCalibrationModalUi();
      applyPhysicalMediaBounds();
    });
  });
  document.querySelectorAll('#cal-presets [data-cal-pxpin]').forEach(btn => {
    btn.addEventListener('click', () => {
      const px = parseFloat(btn.getAttribute('data-cal-pxpin') || '110');
      saveDisplayCalibration({ mode: 'physical', pxPerIn: px, calibrated: true });
      syncCalibrationModalUi();
      applyPhysicalMediaBounds();
    });
  });
  document.getElementById('cal-pxpin-slider').addEventListener('input', (e) => {
    const px = parseFloat(e.target.value || '110');
    saveDisplayCalibration({ mode: 'physical', pxPerIn: px, calibrated: true });
    syncCalibrationModalUi();
    applyPhysicalMediaBounds();
  });
  document.getElementById('cal-reset-btn').addEventListener('click', () => {
    saveDisplayCalibration({ mode: 'physical', pxPerIn: DEFAULT_DESKTOP_PX_PER_IN, calibrated: false });
    syncCalibrationModalUi();
    applyPhysicalMediaBounds();
  });

  window.addEventListener('popstate', () => {
    if (!lightbox.classList.contains('hidden')) closeZoom({ fromPopstate: true });
    else if (!calModal.classList.contains('hidden')) closeCalibrationModal({ fromPopstate: true });
    else if (!infoModal.classList.contains('hidden')) closeInfoModal({ fromPopstate: true });
    else if (state.stepsDrawerOpen) closeStepsDrawer({ fromPopstate: true });
    else if (state.drawerOpen) closeDrawer({ fromPopstate: true });
    else if (!isDesktop() && state.mapMode === 'fullscreen') setMapMode('hidden', { fromPopstate: true });
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (!lightbox.classList.contains('hidden')) closeZoom();
      else if (!calModal.classList.contains('hidden')) closeCalibrationModal();
      else if (!infoModal.classList.contains('hidden')) closeInfoModal();
      else if (state.stepsDrawerOpen) closeStepsDrawer();
      else if (state.drawerOpen) closeDrawer();
      else if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
      return;
    }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
      const tgt = e.target;
      if (tgt && tgt.closest && tgt.closest('input, textarea, select, video, [contenteditable="true"]')) return;
      if (!lightbox.classList.contains('hidden')) return;
      if (!calModal.classList.contains('hidden')) return;
      if (!infoModal.classList.contains('hidden')) return;
      if (!isDesktop() && state.mapMode === 'fullscreen') return;
      e.preventDefault();
      stepNavigation(e.key === 'ArrowDown' ? 1 : -1);
    }
  });

  const activeWipeObservers = [];
  function syncAllWipeStages() {
    document.querySelectorAll('.wipe-stage').forEach(stage => {
      const overlayImg = stage.querySelector('.wipe-overlay img');
      const overlayAnn = stage.querySelector('.ann-wipe-overlay-layer');
      if (stage.clientWidth > 0) {
        const wPx = stage.clientWidth + 'px';
        if (overlayImg) overlayImg.style.width = wPx;
        if (overlayAnn) overlayAnn.style.width = wPx;
      }
    });
  }
  window.addEventListener('resize', () => {
    syncResponsiveStepsLayout();
    applyPhysicalMediaBounds();
    syncAllWipeStages();
    if (isDesktop() && state.drawerOpen) closeDrawer({ fromPopstate: true });
    if (!isDesktop() && state.mapMode === 'pip') setMapMode('hidden', { fromPopstate: true });
    else {
      applyPipSize();
      if (state.mapMode !== 'hidden') fitMapToViewport();
    }
    document.body.classList.toggle('map-fullscreen-open', !isDesktop() && state.mapMode === 'fullscreen');
    if (!lightbox.classList.contains('hidden')) fitLightboxImage();
  });
  window.addEventListener('orientationchange', () => {
    syncResponsiveStepsLayout();
    applyPhysicalMediaBounds();
    syncAllWipeStages();
    if (state.mapMode !== 'hidden') setTimeout(fitMapToViewport, 120);
    if (!lightbox.classList.contains('hidden')) setTimeout(fitLightboxImage, 120);
  });

  function statusLabel(st) {
    if (st === 'passed') return 'Passed';
    if (st === 'in_progress') return 'In Progress';
    if (st === 'fixed') return 'Fixed';
    if (st === 'open') return 'Open';
    if (st === 'deferred') return 'Deferred';
    return String(st || 'Pending');
  }

  function isServedUnderRunsHub() {
    try {
      const proto = window.location && window.location.protocol;
      if (proto !== 'http:' && proto !== 'https:') return false;
      const path = String(window.location.pathname || '');
      return /\/(?:runs|sessions)\/[^/]+\//.test(path);
    } catch (_e) {
      return false;
    }
  }

  function renderChromeHeaders() {
    const s = MODEL.stats;
    const pct = s.paths_total > 0 ? Math.round((s.paths_passed / s.paths_total) * 100) : 0;
    const showHubBack = isServedUnderRunsHub();
    const sidebarHubBack = showHubBack
      ? '<a class="hub-back-link" href="../../">&larr; All Sessions</a>'
      : '';
    const mobileHubBack = showHubBack
      ? '<a class="btn icon-btn hub-back-mobile" href="../../" aria-label="All sessions" title="All sessions">&larr;</a>'
      : '';
    const roundsPrefix = Number(s.rounds_total || 0) > 0
      ? `${s.rounds_total} ${s.rounds_total === 1 ? 'round' : 'rounds'} &middot; `
      : '';
    document.getElementById('sidebar-head').innerHTML = `
      <div class="sidebar-title-row">
        <div>
          ${sidebarHubBack}
          <div class="sidebar-kicker">${esc(MODEL.platform || 'Auto Refine')}</div>
          <h1>${esc(MODEL.app_name || 'Comparison Report')}</h1>
        </div>
        <div style="display:flex; gap:6px;">
          <button id="display-cal-btn" class="btn icon-btn" type="button" aria-label="Physical size calibration" title="Physical size calibration">${rulerIconSvg()}</button>
          <button id="info-btn" class="btn icon-btn" type="button" aria-label="Session info" title="Session info">${infoIconSvg()}</button>
          <button id="theme-toggle" class="btn icon-btn" type="button" aria-label="Toggle theme" title="Toggle theme">${themeIconSvg(effectiveTheme())}</button>
        </div>
      </div>
      <div class="sidebar-summary">${roundsPrefix}${s.paths_passed}/${s.paths_total} paths &middot; ${s.defects_fixed}/${s.defects_total} fixed (${pct}%)</div>
      <div class="progress-bar"><div class="progress-fill" style="width:${pct}%"></div></div>
    `;
    document.getElementById('nav-map-count').textContent = `${s.screens_total} screens`;

    document.getElementById('mobile-topbar').innerHTML = `
      <div class="mobile-topbar-left">
        ${mobileHubBack}
        <span class="mobile-app-name">${esc(MODEL.app_name || 'Auto Refine')}</span>
        <span class="status-dot ${s.defects_fixed === s.defects_total ? 'passed' : 'in_progress'}"></span>
        <span class="mobile-topbar-meta">${s.defects_fixed}/${s.defects_total} fixed</span>
      </div>
      <div class="mobile-topbar-actions">
        <button id="mobile-info-btn" class="btn icon-btn" type="button" aria-label="Session info">${infoIconSvg()}</button>
        <button id="mobile-theme-toggle" class="btn icon-btn" type="button" aria-label="Toggle theme">${themeIconSvg(effectiveTheme())}</button>
        <button id="mobile-steps-btn" class="btn icon-btn" type="button" aria-label="Exploration steps" title="Exploration steps">${stepsIconSvg()}</button>
      </div>
    `;

    document.getElementById('display-cal-btn').addEventListener('click', openCalibrationModal);
    document.getElementById('info-btn').addEventListener('click', openInfoModal);
    document.getElementById('mobile-info-btn').addEventListener('click', openInfoModal);
    document.getElementById('theme-toggle').addEventListener('click', toggleTheme);
    document.getElementById('mobile-theme-toggle').addEventListener('click', toggleTheme);
    document.getElementById('mobile-steps-btn').addEventListener('click', () => {
      if (state.stepsDrawerOpen) closeStepsDrawer();
      else openStepsDrawer();
    });
  }

  function buildEdgeSvgPath(points, reversed, edgeKind) {
    if (!points || points.length < 2) return '';
    if (edgeKind === 'self_loop' && points.length === 4) {
      const [p0, c1, c2, p3] = points;
      return `M ${p0[0]} ${p0[1]} C ${c1[0]} ${c1[1]}, ${c2[0]} ${c2[1]}, ${p3[0]} ${p3[1]}`;
    }
    if (points.length === 2) {
      return `M ${points[0][0]} ${points[0][1]} L ${points[1][0]} ${points[1][1]}`;
    }
    let d = `M ${points[0][0]} ${points[0][1]}`;
    for (let i = 1; i < points.length - 1; i++) {
      const prev = points[i - 1];
      const curr = points[i];
      const next = points[i + 1];
      const len1 = Math.hypot(curr[0] - prev[0], curr[1] - prev[1]);
      const len2 = Math.hypot(next[0] - curr[0], next[1] - curr[1]);
      const r = Math.min(8, len1 * 0.4, len2 * 0.4);
      if (r < 0.5) {
        d += ` L ${curr[0]} ${curr[1]}`;
      } else {
        const bx = Math.round((curr[0] - ((curr[0] - prev[0]) / len1) * r) * 10) / 10;
        const by = Math.round((curr[1] - ((curr[1] - prev[1]) / len1) * r) * 10) / 10;
        const ax = Math.round((curr[0] + ((next[0] - curr[0]) / len2) * r) * 10) / 10;
        const ay = Math.round((curr[1] + ((next[1] - curr[1]) / len2) * r) * 10) / 10;
        d += ` L ${bx} ${by} Q ${curr[0]} ${curr[1]}, ${ax} ${ay}`;
      }
    }
    const last = points[points.length - 1];
    d += ` L ${last[0]} ${last[1]}`;
    return d;
  }

  function stopMapAnimations() {
    if (mapAnimRaf) {
      cancelAnimationFrame(mapAnimRaf);
      mapAnimRaf = 0;
    }
    if (mapInertiaRaf) {
      cancelAnimationFrame(mapInertiaRaf);
      mapInertiaRaf = 0;
    }
  }

  function clampMapTransform(scale, tx, ty) {
    const vp = document.getElementById('map-viewport');
    const layout = MODEL.graph_layout || { width: 640, height: 280 };
    const vw = (vp && vp.clientWidth) ? vp.clientWidth : 640;
    const vh = (vp && vp.clientHeight) ? vp.clientHeight : 320;
    const minScale = Math.min(0.18, (state.mapFitScale || 0.25) * 0.75);
    const s = Math.min(3.0, Math.max(minScale, scale));
    const gw = (layout.width || 640) * s;
    const gh = (layout.height || 280) * s;
    const marginX = Math.min(vw * 0.48, 180);
    const marginY = Math.min(vh * 0.44, 180);
    const minTx = Math.min(vw - gw - 20, marginX - gw);
    const maxTx = Math.max(20, vw - marginX);
    const minTy = Math.min(vh - gh - 20, marginY - gh);
    const maxTy = Math.max(20, vh - marginY);
    return {
      scale: s,
      tx: Math.min(maxTx, Math.max(minTx, tx)),
      ty: Math.min(maxTy, Math.max(minTy, ty))
    };
  }

  function applyMapTransform() {
    const el = document.getElementById('map-stage-transform');
    const vp = document.getElementById('map-viewport');
    const { scale, tx, ty } = state.mapTransform;
    if (el) {
      el.style.transform = `translate3d(${tx}px, ${ty}px, 0) scale(${scale})`;
    }
    if (vp) {
      vp.style.backgroundPosition = `${Math.round(tx)}px ${Math.round(ty)}px`;
    }
    const pctText = Math.round(scale * 100) + '%';
    const fitBtn = document.getElementById('map-zoom-fit');
    const dockScaleBtn = document.getElementById('dock-scale-fit');
    if (fitBtn) fitBtn.textContent = pctText;
    if (dockScaleBtn) dockScaleBtn.textContent = pctText;
  }

  function animateMapTransformTo(target, durationMs = 250) {
    stopMapAnimations();
    const clamped = clampMapTransform(target.scale, target.tx, target.ty);
    const start = { ...state.mapTransform };
    const t0 = performance.now();
    const tick = (now) => {
      const u = Math.min(1, (now - t0) / Math.max(16, durationMs));
      const ease = 1 - Math.pow(1 - u, 3);
      state.mapTransform = {
        scale: start.scale + (clamped.scale - start.scale) * ease,
        tx: start.tx + (clamped.tx - start.tx) * ease,
        ty: start.ty + (clamped.ty - start.ty) * ease
      };
      applyMapTransform();
      if (u < 1) {
        mapAnimRaf = requestAnimationFrame(tick);
      } else {
        mapAnimRaf = 0;
      }
    };
    mapAnimRaf = requestAnimationFrame(tick);
  }

  function computeMapFitTransform() {
    const vp = document.getElementById('map-viewport');
    const layout = MODEL.graph_layout;
    if (!vp || !layout || !vp.clientWidth || !vp.clientHeight) return null;
    const gw = layout.width || 600;
    const gh = layout.height || 300;
    const pad = state.mapMode === 'pip' ? 16 : 28;
    const sheetEl = document.getElementById('map-node-sheet');
    const bottomReserve = (!isDesktop() && sheetEl && !sheetEl.classList.contains('sheet-hidden'))
      ? ((sheetEl.offsetHeight || 168) + 20)
      : 0;
    const availW = Math.max(100, vp.clientWidth - pad);
    const availH = Math.max(100, vp.clientHeight - pad - bottomReserve);
    const scale = Math.min(1.18, Math.max(0.18, Math.min(availW / gw, availH / gh)));
    state.mapFitScale = scale;
    const tx = (vp.clientWidth - gw * scale) / 2;
    const ty = (availH + pad - gh * scale) / 2;
    return { scale, tx, ty };
  }

  function fitMapToViewport(opts = {}) {
    const target = computeMapFitTransform();
    if (!target) return;
    state.mapFocusedScreenId = null;
    if (opts && opts.animated) {
      animateMapTransformTo(target, 250);
    } else {
      stopMapAnimations();
      state.mapTransform = target;
      applyMapTransform();
    }
    renderMapNodeSheet();
  }

  function zoomMapBy(factor, anchorX, anchorY) {
    const vp = document.getElementById('map-viewport');
    if (!vp) return;
    stopMapAnimations();
    state.mapFocusedScreenId = null;
    const cx = typeof anchorX === 'number' ? anchorX : vp.clientWidth / 2;
    const cy = typeof anchorY === 'number' ? anchorY : vp.clientHeight / 2;
    const oldScale = state.mapTransform.scale;
    const nextScale = Math.min(3.0, Math.max(0.18, oldScale * factor));
    const ratio = nextScale / oldScale;
    state.mapTransform = clampMapTransform(
      nextScale,
      cx - (cx - state.mapTransform.tx) * ratio,
      cy - (cy - state.mapTransform.ty) * ratio
    );
    applyMapTransform();
    renderMapNodeSheet();
  }

  function getRankedPathsForScreen(sid) {
    const layout = MODEL.graph_layout || { nodes: [] };
    const np = (layout.nodes || []).find(item => item.screen_id === sid);
    if (np && Array.isArray(np.path_ids) && np.path_ids.length > 0) return np.path_ids;
    return (MODEL.paths || []).filter(p =>
      p.entry_screen === sid ||
      p.focus_screen === sid ||
      (p.steps || []).some(st => st.from_screen === sid || st.to_screen === sid)
    ).map(p => p.path_id);
  }

  function focusMapNode(sid) {
    const vp = document.getElementById('map-viewport');
    const layout = MODEL.graph_layout || { nodes: [] };
    const np = (layout.nodes || []).find(item => item.screen_id === sid);
    if (!vp || !np || !vp.clientWidth || !vp.clientHeight) return;
    const vw = vp.clientWidth;
    const vh = vp.clientHeight;
    const sheetEl = document.getElementById('map-node-sheet');
    const bottomSafe = (!isDesktop() && sheetEl && !sheetEl.classList.contains('sheet-hidden'))
      ? ((sheetEl.offsetHeight || 168) + 20)
      : 28;
    const availH = Math.max(140, vh - bottomSafe - 24);
    const focusScale = Math.min(1.5, Math.max(1.22, (vw - 72) / (np.w || 196)));
    const alreadyFocused = state.mapFocusedScreenId === sid && state.mapTransform.scale >= focusScale * 0.85;
    if (alreadyFocused) {
      fitMapToViewport({ animated: true });
      return;
    }
    state.mapFocusedScreenId = sid;
    const nodeCx = np.x + np.w / 2;
    const nodeCy = np.y + np.h / 2;
    const targetTx = vw / 2 - nodeCx * focusScale;
    const targetTy = 12 + availH / 2 - nodeCy * focusScale;
    animateMapTransformTo({ scale: focusScale, tx: targetTx, ty: targetTy }, 260);
    renderMapNodeSheet();
  }

  function doubleTapMapCanvas(localX, localY) {
    const fit = computeMapFitTransform();
    if (!fit) return;
    state.mapFocusedScreenId = null;
    if (state.mapTransform.scale > fit.scale * 1.35) {
      animateMapTransformTo(fit, 240);
      renderMapNodeSheet();
      return;
    }
    const nextScale = Math.min(2.2, Math.max(fit.scale * 2.1, 0.95));
    const ratio = nextScale / state.mapTransform.scale;
    const nextTx = localX - (localX - state.mapTransform.tx) * ratio;
    const nextTy = localY - (localY - state.mapTransform.ty) * ratio;
    animateMapTransformTo({ scale: nextScale, tx: nextTx, ty: nextTy }, 240);
    renderMapNodeSheet();
  }

  function renderMapNodeSheet() {
    const sheet = document.getElementById('map-node-sheet');
    if (!sheet) return;
    if (isDesktop() || state.mapMode !== 'fullscreen' || !state.mapSelectedScreenId) {
      sheet.classList.add('sheet-hidden');
      return;
    }
    const layout = MODEL.graph_layout || { nodes: [] };
    const np = (layout.nodes || []).find(item => item.screen_id === state.mapSelectedScreenId);
    if (!np) {
      sheet.classList.add('sheet-hidden');
      return;
    }
    const ranked = getRankedPathsForScreen(np.screen_id);
    if (ranked.length > 0 && !ranked.includes(state.selectedPathId)) {
      state.selectedPathId = ranked[0];
    }
    const idx = Math.max(0, ranked.indexOf(state.selectedPathId));
    const activePid = ranked[idx] || state.selectedPathId;
    const activePath = (MODEL.paths || []).find(p => p.path_id === activePid);
    const isRoot = Boolean(np.is_root || (MODEL.root_screen && np.screen_id === MODEL.root_screen));
    const dCnt = np.defect_count || 0;
    const dLabel = dCnt === 0 ? 'No issues' : (dCnt === 1 ? '1 fix' : `${dCnt} fixes`);
    const pLabel = `${ranked.length} ${ranked.length === 1 ? 'path' : 'paths'}`;

    const kickerEl = document.getElementById('map-sheet-kicker');
    const titleEl = document.getElementById('map-sheet-title');
    const metaEl = document.getElementById('map-sheet-meta');
    const pathEl = document.getElementById('map-sheet-path-title');
    const focusBtn = document.getElementById('map-sheet-focus');
    const cycleBtn = document.getElementById('map-sheet-cycle');

    if (kickerEl) {
      const baseKicker = isRoot ? 'Root Screen' : 'Screen';
      kickerEl.textContent = ranked.length > 0 ? `${baseKicker} · Path ${idx + 1} of ${ranked.length}` : baseKicker;
    }
    if (titleEl) titleEl.textContent = String(np.title || np.screen_id);
    if (metaEl) {
      const dotCls = dCnt > 0 ? 'passed' : '';
      const directMeta = (activePath && activePath.direct_entry)
        ? '<span class="meta-sep">&middot;</span><span>Direct Entry</span>'
        : '';
      metaEl.innerHTML = `<span class="status-pill"><span class="status-dot ${dotCls}"></span>${esc(dLabel)}</span><span class="meta-sep">&middot;</span><span>${esc(pLabel)}</span>${directMeta}`;
    }
    if (pathEl) {
      pathEl.textContent = activePath ? (activePath.title || activePath.path_id) : (activePid || 'No associated path');
    }
    if (focusBtn) {
      focusBtn.textContent = (state.mapFocusedScreenId === np.screen_id) ? 'Reset Fit' : 'Focus';
    }
    if (cycleBtn) {
      cycleBtn.classList.toggle('hidden', ranked.length <= 1);
      cycleBtn.textContent = `Next (${idx + 1}/${ranked.length})`;
    }
    sheet.classList.remove('sheet-hidden');
  }

  function selectMobileMapNode(sid, allowCycle) {
    const ranked = getRankedPathsForScreen(sid);
    if (ranked.length === 0) return;
    if (allowCycle && state.mapSelectedScreenId === sid && ranked.length > 1) {
      const curIdx = ranked.indexOf(state.selectedPathId);
      state.selectedPathId = ranked[(curIdx + 1) % ranked.length];
    } else {
      state.mapSelectedScreenId = sid;
      if (!ranked.includes(state.selectedPathId)) {
        state.selectedPathId = ranked[0];
      }
    }
    state.selectedScreenId = sid;
    const legendPop = document.getElementById('map-mobile-legend-popover');
    if (legendPop) legendPop.classList.add('hidden');
    renderExplorationMap();
    renderSidebarLists();
  }

  function activateDesktopMapNode(sid) {
    const ranked = getRankedPathsForScreen(sid);
    if (ranked.length === 0) return;
    const curIdx = ranked.indexOf(state.selectedPathId);
    const nextId = curIdx >= 0 ? ranked[(curIdx + 1) % ranked.length] : ranked[0];
    state.selectedPathId = nextId;
    state.selectedScreenId = sid;
    state.mode = 'exploration_path';
    if (state.mapMode === 'fullscreen') {
      setMapMode('pip');
    }
    renderApp();
    scrollReviewToTop();
  }

  function renderExplorationMap() {
    const svg = document.getElementById('exploration-svg');
    const layout = MODEL.graph_layout || { nodes: [], edges: [], width: 640, height: 280 };
    const width = layout.width || 640;
    const height = layout.height || 280;
    svg.setAttribute('width', String(width));
    svg.setAttribute('height', String(height));
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);

    const mobMeta = document.getElementById('map-mobile-meta');
    if (mobMeta) {
      mobMeta.textContent = `${MODEL.stats.screens_total} screens · ${MODEL.stats.paths_total} paths`;
    }

    const activeScreens = new Set();
    const selPath = (MODEL.paths || []).find(p => p.path_id === state.selectedPathId);
    if (selPath) {
      if (selPath.entry_screen) activeScreens.add(selPath.entry_screen);
      if (selPath.focus_screen) activeScreens.add(selPath.focus_screen);
      (selPath.steps || []).forEach(st => {
        if (st.from_screen) activeScreens.add(st.from_screen);
        if (st.to_screen) activeScreens.add(st.to_screen);
      });
      const hasVisibleBridge = (layout.edges || []).some(e =>
        e.edge_kind === 'direct_entry' && (e.path_ids || []).includes(selPath.path_id)
      );
      if (hasVisibleBridge && MODEL.root_screen) activeScreens.add(MODEL.root_screen);
    }

    let inner = `
      <defs>
        <marker id="map-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--ink-tertiary)" />
        </marker>
        <marker id="map-arrow-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--route)" />
        </marker>
        <marker id="map-arrow-direct" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 1 1.5 L 9 5 L 1 8.5 z" fill="var(--surface)" stroke="var(--ink-tertiary)" stroke-width="1.3" />
        </marker>
        <marker id="map-arrow-direct-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
          <path d="M 1 1.5 L 9 5 L 1 8.5 z" fill="var(--surface)" stroke="var(--route)" stroke-width="1.5" />
        </marker>
        <marker id="map-arrow-return" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--return-edge)" />
        </marker>
        <marker id="map-arrow-return-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--route)" />
        </marker>
      </defs>
    `;

    const inactiveEdges = [];
    const activeEdges = [];
    (layout.edges || []).forEach(e => {
      const isAct = Boolean(state.selectedPathId && (e.path_ids || []).includes(state.selectedPathId));
      if (isAct) activeEdges.push(e);
      else inactiveEdges.push(e);
    });

    const drawEdge = (e, isAct) => {
      const kind = e.edge_kind || (e.reversed ? 'return' : 'transition');
      const d = buildEdgeSvgPath(e.points, e.reversed, kind);
      if (!d) return '';
      let stroke = isAct ? 'var(--route)' : 'var(--hairline-strong)';
      let dash = '';
      let marker = isAct ? 'url(#map-arrow-active)' : 'url(#map-arrow)';
      if (e.reversed || kind === 'self_loop') {
        stroke = isAct ? 'var(--route)' : 'var(--return-edge)';
        dash = ' stroke-dasharray="2.5 3.5"';
        marker = isAct ? 'url(#map-arrow-return-active)' : 'url(#map-arrow-return)';
      } else if (kind === 'direct_entry') {
        stroke = isAct ? 'var(--route)' : 'var(--ink-tertiary)';
        dash = ' stroke-dasharray="7 4"';
        marker = isAct ? 'url(#map-arrow-direct-active)' : 'url(#map-arrow-direct)';
      }
      const sw = isAct ? '2' : (kind === 'direct_entry' ? '1.35' : '1.2');
      const titleTag = e.action ? `<title>${esc(e.action)}</title>` : '';
      return `<path class="map-edge map-edge-${esc(kind)}" data-edge-kind="${esc(kind)}" d="${d}" fill="none" stroke="${stroke}" stroke-width="${sw}"${dash} marker-end="${marker}">${titleTag}</path>`;
    };

    inactiveEdges.forEach(e => { inner += drawEdge(e, false); });
    activeEdges.forEach(e => { inner += drawEdge(e, true); });

    (layout.nodes || []).forEach(np => {
      const sid = np.screen_id;
      const isAct = activeScreens.has(sid);
      const isSel = Boolean(!isDesktop() && state.mapSelectedScreenId === sid);
      const isRoot = Boolean(np.is_root || (MODEL.root_screen && sid === MODEL.root_screen));
      const dCnt = np.defect_count || 0;
      const countText = dCnt === 0 ? 'No issues' : (dCnt === 1 ? '1 fix' : `${dCnt} fixes`);
      const pCnt = (np.path_ids || []).length;
      const subText = pCnt > 0 ? `${countText} · ${pCnt} ${pCnt === 1 ? 'path' : 'paths'}` : countText;
      const rawTitle = String(np.title || sid);
      const dispTitle = rawTitle.length > 19 ? (rawTitle.slice(0, 18) + '…') : rawTitle;
      const fill = isSel ? 'var(--thumb-bg)' : 'var(--surface)';
      const stroke = isSel ? 'var(--ink)' : (isAct ? 'var(--ink)' : (isRoot ? 'var(--route)' : 'var(--hairline-strong)'));
      const sw = isSel ? '1.8' : (isAct ? '1.6' : (isRoot ? '1.3' : '1'));
      const selFrame = isSel
        ? `<rect class="map-node-sel-frame" x="${np.x - 3.5}" y="${np.y - 3.5}" width="${np.w + 7}" height="${np.h + 7}" rx="11" fill="none" stroke="var(--ink)" stroke-width="1" stroke-opacity="0.45" />`
        : '';
      const rootAccent = isRoot
        ? `<rect x="${np.x}" y="${np.y}" width="4" height="${np.h}" rx="2" fill="var(--route)" /><text class="map-root-badge" x="${np.x + 12}" y="${np.y + 13}" fill="var(--route)" font-size="9" font-weight="700" letter-spacing="0.06em">ROOT</text>`
        : '';
      const titleY = isRoot ? (np.y + 30) : (np.y + 24);
      const subY = isRoot ? (np.y + 46) : (np.y + 42);
      const dot = isAct ? `<circle cx="${np.x + np.w - 13}" cy="${np.y + 17}" r="3.2" fill="var(--route)" />` : '';
      inner += `
        <g class="map-node${isRoot ? ' map-node-root' : ''}${isSel ? ' map-node-selected' : ''}" data-screen="${esc(sid)}" data-is-root="${isRoot ? 'true' : 'false'}" style="cursor:pointer;">
          <title>${esc(rawTitle)}</title>
          ${selFrame}
          <rect x="${np.x}" y="${np.y}" width="${np.w}" height="${np.h}" rx="8" fill="${fill}" stroke="${stroke}" stroke-width="${sw}" />
          ${rootAccent}
          ${dot}
          <text x="${np.x + 12}" y="${titleY}" fill="var(--ink)" font-size="12.5" font-weight="${isSel || isAct ? '600' : '500'}">${esc(dispTitle)}</text>
          <text x="${np.x + 12}" y="${subY}" fill="var(--ink-tertiary)" font-size="11">${esc(subText)}</text>
        </g>
      `;
    });

    svg.innerHTML = inner;
    svg.querySelectorAll('.map-node').forEach(node => {
      node.addEventListener('click', () => {
        if (window.__mapJustDragged || window.__mapHandledByPointerTap) return;
        const sid = node.getAttribute('data-screen');
        if (!isDesktop()) {
          selectMobileMapNode(sid, true);
          return;
        }
        activateDesktopMapNode(sid);
      });
    });

    const mapSelect = document.getElementById('map-path-select');
    if (mapSelect && mapSelect.options.length === 0) {
      (MODEL.paths || []).forEach(p => {
        const opt = document.createElement('option');
        opt.value = p.path_id;
        opt.textContent = p.title;
        mapSelect.appendChild(opt);
      });
    }
    if (mapSelect && state.selectedPathId) mapSelect.value = state.selectedPathId;
    renderMapNodeSheet();
  }

  function wireMapViewport() {
    const vp = document.getElementById('map-viewport');
    if (!vp) return;
    const activePointers = new Map();
    const capturedPointers = new Set();
    const DRAG_THRESHOLD_PX = 6;
    const DBL_TAP_MS = 240;
    const DBL_TAP_PX = 32;
    let gesture = {
      mode: 'none',
      pointerType: 'mouse',
      startX: 0,
      startY: 0,
      origTx: 0,
      origTy: 0,
      startDist: 1,
      startScale: 1,
      startMidX: 0,
      startMidY: 0,
      movedDist: 0,
      downScreenId: null,
      downWasSecondTap: false,
      zoomAnchorX: 0,
      zoomAnchorY: 0
    };
    let pendingTap = null;
    let velocitySamples = [];
    window.__mapJustDragged = false;
    window.__mapHandledByPointerTap = false;

    const clearPressingNode = () => {
      vp.querySelectorAll('.map-node.map-node-pressing').forEach(el => el.classList.remove('map-node-pressing'));
    };
    const clearPendingTap = () => {
      if (pendingTap && pendingTap.timerId) {
        clearTimeout(pendingTap.timerId);
      }
      pendingTap = null;
    };
    clearPendingMapTap = clearPendingTap;

    const commitSingleTap = (tap) => {
      if (!tap || state.mapMode === 'hidden') return;
      if (tap.isMobile) {
        if (tap.screenId) {
          selectMobileMapNode(tap.screenId, true);
        } else {
          const legendPop = document.getElementById('map-mobile-legend-popover');
          if (legendPop) legendPop.classList.add('hidden');
          if (state.mapSelectedScreenId) {
            state.mapSelectedScreenId = null;
            renderExplorationMap();
          }
        }
      } else if (tap.screenId) {
        activateDesktopMapNode(tap.screenId);
      }
    };

    const capturePointer = (pointerId) => {
      if (capturedPointers.has(pointerId)) return;
      try {
        if (!vp.hasPointerCapture || !vp.hasPointerCapture(pointerId)) {
          vp.setPointerCapture(pointerId);
        }
        capturedPointers.add(pointerId);
      } catch (_err) {}
    };
    const releasePointer = (pointerId) => {
      if (!capturedPointers.has(pointerId)) return;
      capturedPointers.delete(pointerId);
      try {
        if (!vp.hasPointerCapture || vp.hasPointerCapture(pointerId)) {
          vp.releasePointerCapture(pointerId);
        }
      } catch (_err) {}
    };
    const getTwoPointers = () => Array.from(activePointers.values()).slice(0, 2);
    const beginPinch = () => {
      clearPendingTap();
      clearPressingNode();
      const [p1, p2] = getTwoPointers();
      const rect = vp.getBoundingClientRect();
      gesture.mode = 'pinch';
      gesture.downWasSecondTap = false;
      gesture.startDist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
      gesture.startScale = state.mapTransform.scale;
      gesture.origTx = state.mapTransform.tx;
      gesture.origTy = state.mapTransform.ty;
      gesture.startMidX = (p1.x + p2.x) / 2 - rect.left;
      gesture.startMidY = (p1.y + p2.y) / 2 - rect.top;
      gesture.movedDist = DRAG_THRESHOLD_PX;
      state.mapFocusedScreenId = null;
      vp.classList.add('dragging');
      for (const pid of activePointers.keys()) capturePointer(pid);
    };
    const beginPan = (pt) => {
      gesture.mode = 'pan';
      gesture.startX = pt.x;
      gesture.startY = pt.y;
      gesture.origTx = state.mapTransform.tx;
      gesture.origTy = state.mapTransform.ty;
      gesture.startScale = state.mapTransform.scale;
    };

    const startMapInertia = (vx, vy) => {
      const speed = Math.hypot(vx, vy);
      if (speed < 0.14) return;
      let curVx = Math.max(-2.4, Math.min(2.4, vx));
      let curVy = Math.max(-2.4, Math.min(2.4, vy));
      let lastT = performance.now();
      const tick = (now) => {
        const dt = Math.min(32, Math.max(4, now - lastT));
        lastT = now;
        const decay = Math.pow(0.92, dt / 16);
        curVx *= decay;
        curVy *= decay;
        const next = clampMapTransform(
          state.mapTransform.scale,
          state.mapTransform.tx + curVx * dt,
          state.mapTransform.ty + curVy * dt
        );
        if (Math.abs(next.tx - state.mapTransform.tx) < 0.04) curVx = 0;
        if (Math.abs(next.ty - state.mapTransform.ty) < 0.04) curVy = 0;
        state.mapTransform = next;
        applyMapTransform();
        if (Math.hypot(curVx, curVy) > 0.03) {
          mapInertiaRaf = requestAnimationFrame(tick);
        } else {
          mapInertiaRaf = 0;
        }
      };
      mapInertiaRaf = requestAnimationFrame(tick);
    };

    vp.addEventListener('pointerdown', (e) => {
      if (e.target && e.target.closest && e.target.closest('#map-node-sheet, #map-mobile-legend-popover, button')) return;
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      stopMapAnimations();
      activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (activePointers.size === 1) {
        const now = performance.now();
        const rect = vp.getBoundingClientRect();
        const lx = e.clientX - rect.left;
        const ly = e.clientY - rect.top;
        const nodeEl = (e.target && e.target.closest) ? e.target.closest('.map-node') : null;
        gesture.pointerType = e.pointerType || 'mouse';
        gesture.downScreenId = nodeEl ? nodeEl.getAttribute('data-screen') : null;
        gesture.movedDist = 0;
        velocitySamples = [{ t: now, x: e.clientX, y: e.clientY }];
        const useDeferredTap = !isDesktop() || gesture.pointerType === 'touch';
        if (pendingTap) {
          const dtTap = now - pendingTap.time;
          const distTap = Math.hypot(lx - pendingTap.x, ly - pendingTap.y);
          const sameTarget = pendingTap.screenId === gesture.downScreenId;
          if (useDeferredTap && dtTap <= DBL_TAP_MS && distTap <= DBL_TAP_PX && sameTarget) {
            clearPendingTap();
            gesture.downWasSecondTap = true;
            gesture.zoomAnchorX = lx;
            gesture.zoomAnchorY = ly;
          } else {
            const prev = pendingTap;
            clearPendingTap();
            commitSingleTap(prev);
            gesture.downWasSecondTap = false;
          }
        } else {
          gesture.downWasSecondTap = false;
        }
        clearPressingNode();
        if (useDeferredTap && gesture.downScreenId) {
          const activeNode = vp.querySelector(`.map-node[data-screen="${gesture.downScreenId}"]`);
          if (activeNode) activeNode.classList.add('map-node-pressing');
        }
        beginPan({ x: e.clientX, y: e.clientY });
      } else if (activePointers.size >= 2) {
        beginPinch();
      }
    });

    window.addEventListener('pointermove', (e) => {
      if (!activePointers.has(e.pointerId)) return;
      activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (activePointers.size >= 2) {
        if (gesture.mode !== 'pinch') beginPinch();
        else {
          vp.classList.add('dragging');
          for (const pid of activePointers.keys()) capturePointer(pid);
        }
        const [p1, p2] = getTwoPointers();
        const rect = vp.getBoundingClientRect();
        const curDist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
        const curMidX = (p1.x + p2.x) / 2 - rect.left;
        const curMidY = (p1.y + p2.y) / 2 - rect.top;
        const nextScale = gesture.startScale * (curDist / gesture.startDist);
        const ratio = nextScale / gesture.startScale;
        state.mapTransform = clampMapTransform(
          nextScale,
          curMidX - (gesture.startMidX - gesture.origTx) * ratio,
          curMidY - (gesture.startMidY - gesture.origTy) * ratio
        );
        gesture.movedDist = Math.max(gesture.movedDist, DRAG_THRESHOLD_PX);
        applyMapTransform();
      } else if (activePointers.size === 1 && (gesture.mode === 'pan' || gesture.mode === 'one_thumb_zoom')) {
        const dx = e.clientX - gesture.startX;
        const dy = e.clientY - gesture.startY;
        gesture.movedDist = Math.max(gesture.movedDist, Math.hypot(dx, dy));
        if (gesture.movedDist >= DRAG_THRESHOLD_PX) {
          clearPressingNode();
          capturePointer(e.pointerId);
          vp.classList.add('dragging');
          state.mapFocusedScreenId = null;
          if (gesture.downWasSecondTap && (!isDesktop() || gesture.pointerType === 'touch')) {
            gesture.mode = 'one_thumb_zoom';
            const factor = Math.exp(dy * 0.0085);
            const nextScale = gesture.startScale * factor;
            const ratio = nextScale / gesture.startScale;
            state.mapTransform = clampMapTransform(
              nextScale,
              gesture.zoomAnchorX - (gesture.zoomAnchorX - gesture.origTx) * ratio,
              gesture.zoomAnchorY - (gesture.zoomAnchorY - gesture.origTy) * ratio
            );
            applyMapTransform();
          } else {
            const now = performance.now();
            velocitySamples.push({ t: now, x: e.clientX, y: e.clientY });
            while (velocitySamples.length > 2 && now - velocitySamples[0].t > 85) {
              velocitySamples.shift();
            }
            state.mapTransform = clampMapTransform(
              state.mapTransform.scale,
              gesture.origTx + dx,
              gesture.origTy + dy
            );
            applyMapTransform();
          }
        }
      }
    });

    const endPointer = (e, isCancel) => {
      if (!activePointers.has(e.pointerId)) return;
      activePointers.delete(e.pointerId);
      releasePointer(e.pointerId);
      if (isCancel) {
        clearPendingTap();
        clearPressingNode();
        if (activePointers.size === 0) {
          gesture.mode = 'none';
          gesture.downWasSecondTap = false;
          vp.classList.remove('dragging');
        }
        return;
      }
      if (activePointers.size >= 2) {
        beginPinch();
      } else if (activePointers.size === 1) {
        const remaining = Array.from(activePointers.values())[0];
        gesture.downWasSecondTap = false;
        beginPan(remaining);
      } else {
        const endedMode = gesture.mode;
        const moved = gesture.movedDist;
        const sid = gesture.downScreenId;
        const wasSecondTap = gesture.downWasSecondTap;
        const pType = gesture.pointerType;
        gesture.mode = 'none';
        gesture.downWasSecondTap = false;
        vp.classList.remove('dragging');
        clearPressingNode();
        if (moved >= DRAG_THRESHOLD_PX) {
          window.__mapJustDragged = true;
          setTimeout(() => { window.__mapJustDragged = false; }, 80);
          clearPendingTap();
          if (endedMode === 'pan' && velocitySamples.length >= 2) {
            const first = velocitySamples[0];
            const last = velocitySamples[velocitySamples.length - 1];
            const dt = Math.max(8, last.t - first.t);
            startMapInertia((last.x - first.x) / dt, (last.y - first.y) / dt);
          }
        } else if (!isDesktop() || pType === 'touch') {
          window.__mapHandledByPointerTap = true;
          setTimeout(() => { window.__mapHandledByPointerTap = false; }, 40);
          const rect = vp.getBoundingClientRect();
          const lx = e.clientX - rect.left;
          const ly = e.clientY - rect.top;
          if (wasSecondTap) {
            clearPendingTap();
            if (sid) focusMapNode(sid);
            else doubleTapMapCanvas(lx, ly);
          } else {
            clearPendingTap();
            const tapRecord = {
              timerId: 0,
              time: performance.now(),
              x: lx,
              y: ly,
              screenId: sid,
              isMobile: !isDesktop()
            };
            tapRecord.timerId = setTimeout(() => {
              if (pendingTap === tapRecord) {
                pendingTap = null;
                commitSingleTap(tapRecord);
              }
            }, DBL_TAP_MS);
            pendingTap = tapRecord;
          }
        }
      }
    };
    window.addEventListener('pointerup', (e) => endPointer(e, false));
    window.addEventListener('pointercancel', (e) => endPointer(e, true));
    vp.addEventListener('dblclick', (e) => {
      e.preventDefault();
      if (!isDesktop()) return;
      if (e.target && e.target.closest && e.target.closest('.map-node, button, #map-node-sheet, #map-mobile-legend-popover')) return;
      const rect = vp.getBoundingClientRect();
      doubleTapMapCanvas(e.clientX - rect.left, e.clientY - rect.top);
    });
    [document.getElementById('map-view'), document.getElementById('mobile-dock')].forEach(root => {
      if (!root) return;
      root.addEventListener('touchmove', (e) => {
        if (state.mapMode === 'fullscreen' && !isDesktop()) e.preventDefault();
      }, { passive: false });
      root.addEventListener('touchend', (e) => {
        if (e.target && e.target.closest && e.target.closest('button, select, a, input, label, summary')) return;
        e.preventDefault();
      }, { passive: false });
      root.addEventListener('dblclick', (e) => {
        e.preventDefault();
      }, { passive: false });
      ['gesturestart', 'gesturechange', 'gestureend'].forEach(evtName => {
        root.addEventListener(evtName, (e) => e.preventDefault(), { passive: false });
      });
    });
    vp.addEventListener('wheel', (e) => {
      e.preventDefault();
      const rect = vp.getBoundingClientRect();
      const factor = e.deltaY < 0 ? 1.12 : 0.89;
      zoomMapBy(factor, e.clientX - rect.left, e.clientY - rect.top);
    }, { passive: false });
  }

  function wirePipResize() {
    const mapView = document.getElementById('map-view');
    if (!mapView) return;
    mapView.querySelectorAll('[data-pip-resize]').forEach(handle => {
      const edge = handle.getAttribute('data-pip-resize');
      let resizing = false;
      let startX = 0;
      let startY = 0;
      let startW = 400;
      let startH = 256;

      handle.addEventListener('pointerdown', (e) => {
        if (state.mapMode !== 'pip' || !isDesktop()) return;
        if (e.button !== 0 && e.pointerType === 'mouse') return;
        e.preventDefault();
        e.stopPropagation();
        const rect = mapView.getBoundingClientRect();
        resizing = true;
        startX = e.clientX;
        startY = e.clientY;
        startW = rect.width;
        startH = rect.height;
        try { handle.setPointerCapture(e.pointerId); } catch (_err) {}
      });

      handle.addEventListener('pointermove', (e) => {
        if (!resizing) return;
        let nextW = startW;
        let nextH = startH;
        if (edge === 'nw' || edge === 'w') nextW = startW + (startX - e.clientX);
        if (edge === 'nw' || edge === 'n') nextH = startH + (startY - e.clientY);
        state.pipSize = clampPipSize(nextW, nextH);
        applyPipSize();
        fitMapToViewport();
      });

      const endResize = (e) => {
        if (!resizing) return;
        resizing = false;
        try { handle.releasePointerCapture(e.pointerId); } catch (_err) {}
        fitMapToViewport();
      };
      handle.addEventListener('pointerup', endResize);
      handle.addEventListener('pointercancel', endResize);
    });
  }

  function setMapMode(nextMode, opts = {}) {
    const prevMode = state.mapMode;
    let resolved = nextMode;
    if (!isDesktop() && resolved === 'pip') resolved = 'hidden';
    state.mapMode = resolved;

    if (!isDesktop()) {
      if (prevMode !== 'fullscreen' && resolved === 'fullscreen' && !opts.fromPopstate) {
        pushOverlayHistory();
      } else if (prevMode === 'fullscreen' && resolved !== 'fullscreen' && !opts.fromPopstate) {
        popOverlayHistoryIfNeeded();
      }
    }

    if (resolved === 'fullscreen') closeDrawer({ fromPopstate: true });

    const appShell = document.querySelector('.app-shell');
    const reviewView = document.getElementById('review-view');
    const mapView = document.getElementById('map-view');
    const navMapBtn = document.getElementById('nav-map-btn');
    const navMapCount = document.getElementById('nav-map-count');
    const dockReview = document.getElementById('dock-review-controls');
    const dockMap = document.getElementById('dock-map-controls');

    mapView.classList.remove('hidden', 'pip', 'fullscreen');
    appShell.classList.toggle('has-pip', resolved === 'pip');

    if (resolved === 'hidden') {
      stopMapAnimations();
      clearPendingMapTap();
      state.mapSelectedScreenId = null;
      state.mapFocusedScreenId = null;
      const legendPop = document.getElementById('map-mobile-legend-popover');
      if (legendPop) legendPop.classList.add('hidden');
      renderMapNodeSheet();
      mapView.classList.add('hidden');
      reviewView.classList.remove('hidden');
      navMapBtn.classList.remove('active');
      navMapCount.textContent = `${MODEL.stats.screens_total} screens`;
      dockReview.classList.remove('hidden');
      dockMap.classList.add('hidden');
    } else if (resolved === 'pip') {
      mapView.classList.add('pip');
      reviewView.classList.remove('hidden');
      navMapBtn.classList.add('active');
      navMapCount.textContent = 'PiP';
      dockReview.classList.remove('hidden');
      dockMap.classList.add('hidden');
      applyPipSize();
      renderExplorationMap();
      fitMapToViewport();
      requestAnimationFrame(fitMapToViewport);
    } else {
      mapView.classList.add('fullscreen');
      if (isDesktop()) reviewView.classList.add('hidden');
      else reviewView.classList.remove('hidden');
      navMapBtn.classList.add('active');
      navMapCount.textContent = 'Full';
      dockReview.classList.add('hidden');
      dockMap.classList.remove('hidden');
      applyPipSize();
      renderExplorationMap();
      fitMapToViewport();
      requestAnimationFrame(fitMapToViewport);
    }
    if (resolved === 'hidden') applyPipSize();
    document.body.classList.toggle('map-fullscreen-open', !isDesktop() && resolved === 'fullscreen');
    updateTopMapButtonLabel();
  }

  function updateTopMapButtonLabel() {
    const topBtn = document.getElementById('top-map-btn');
    if (!topBtn) return;
    if (state.mapMode === 'pip') topBtn.textContent = 'Hide Map';
    else if (state.mapMode === 'fullscreen') topBtn.textContent = 'PiP Map';
    else topBtn.textContent = 'Show Map';
  }

  function scrollReviewToTop() {
    const stagePane = document.getElementById('stage-pane');
    if (isDesktop() && stagePane) stagePane.scrollTo({ top: 0 });
    else window.scrollTo({ top: 0 });
  }

  function renderAnnotationBoxesHtml(annotations, sideFilter, opts = {}) {
    const list = Array.isArray(annotations) ? annotations : [];
    const xScale = typeof opts.xScale === 'number' ? opts.xScale : 1.0;
    const xOffset = typeof opts.xOffset === 'number' ? opts.xOffset : 0.0;
    const forceAfter = Boolean(opts.isAfterVariant);
    let auditNum = 0;
    let diffNum = 0;
    let out = '';
    list.forEach((ann) => {
      const isDiff = ann.source === 'diff';
      const numIdx = isDiff ? diffNum++ : auditNum++;
      const aSide = (ann.side || 'both');
      if (sideFilter && sideFilter !== 'all' && aSide !== 'both' && aSide !== sideFilter) return;
      const isAfter = !isDiff && (forceAfter || aSide === 'after');
      const leftPct = (xOffset + (Number(ann.x) || 0) * xScale) * 100;
      const topPct = (Number(ann.y) || 0) * 100;
      const widthPct = Math.max(1, (Number(ann.w) || 0.02) * xScale * 100);
      const heightPct = Math.max(1, (Number(ann.h) || 0.02) * 100);
      const topEdgeCls = (Number(ann.y) || 0) < 0.05 ? 'ann-top-edge' : '';
      const srcCls = isDiff ? 'ann-src-diff' : 'ann-src-audit';
      const sideCls = isAfter ? 'ann-after' : '';
      const annKey = isDiff ? `diff-${numIdx}` : `audit-${numIdx}`;
      const badgeText = isDiff ? `Δ${numIdx + 1}` : `${numIdx + 1}`;
      const titleAttr = ann.label ? ` title="${esc(ann.label)}"` : '';
      out += `<div class="ann-box ${srcCls} ${sideCls} ${topEdgeCls}" data-ann-idx="${annKey}" style="left:${leftPct.toFixed(3)}%; top:${topPct.toFixed(3)}%; width:${widthPct.toFixed(3)}%; height:${heightPct.toFixed(3)}%;"${titleAttr}><span class="ann-badge">${badgeText}</span></div>`;
    });
    return out;
  }

  function renderAnnotationLegendHtml(annotations) {
    const list = Array.isArray(annotations) ? annotations : [];
    const auditItems = list.filter((ann) => ann && ann.source !== 'diff');
    if (auditItems.length === 0) return '';
    const chipsHtml = auditItems.map((ann, numIdx) => {
      const isAfter = ann.side === 'after';
      const sideCls = isAfter ? 'ann-after' : '';
      const annKey = `audit-${numIdx}`;
      const badgeText = `${numIdx + 1}`;
      const tag = ann.side === 'before' ? 'Before: ' : (ann.side === 'after' ? 'After: ' : '');
      const label = ann.label || `Region #${numIdx + 1}`;
      return `<button class="ann-chip ann-src-audit ${sideCls}" type="button" data-ann-chip-idx="${annKey}"><span class="ann-chip-num">${badgeText}</span><span>${esc(tag + label)}</span><span class="ann-src-tag">AI</span></button>`;
    }).join('');
    return `<div class="ann-legend ann-legend-audit-only" aria-label="Annotated Regions">${chipsHtml}</div>`;
  }

  function resolveMediaPhysicalCssSize(wPx, hPx) {
    const cal = state.displayCal || loadDisplayCalibration();
    const pxPerIn = Number(cal.pxPerIn) || DEFAULT_DESKTOP_PX_PER_IN;
    const dd = MODEL.device_display;
    const iw = Number(wPx) || (dd ? Number(dd.width_px) : 0) || 1206;
    const ih = Number(hPx) || (dd ? Number(dd.height_px) : 0) || 2622;
    let wIn = 0;
    let hIn = 0;
    if (dd && dd.physical_width_mm && dd.physical_height_mm) {
      const baseWIn = Number(dd.physical_width_mm) / 25.4;
      const baseHIn = Number(dd.physical_height_mm) / 25.4;
      const mediaLandscape = iw > ih;
      const devLandscape = baseWIn > baseHIn;
      const physWIn = (mediaLandscape !== devLandscape) ? baseHIn : baseWIn;
      const physHIn = (mediaLandscape !== devLandscape) ? baseWIn : baseHIn;
      wIn = physWIn;
      hIn = physWIn * (ih / Math.max(1, iw));
      if (Math.abs((iw / Math.max(1, ih)) - (physWIn / Math.max(0.1, physHIn))) < 0.08) {
        hIn = physHIn;
      }
    } else if (dd && dd.ppi) {
      wIn = iw / Number(dd.ppi);
      hIn = ih / Number(dd.ppi);
    } else {
      const fallbackPpi = String(MODEL.platform || '').toLowerCase().includes('ios') ? 460.0 : 220.0;
      wIn = iw / fallbackPpi;
      hIn = ih / fallbackPpi;
    }
    return {
      wCss: Math.max(120, wIn * pxPerIn),
      hCss: Math.max(120, hIn * pxPerIn),
      aspect: iw / Math.max(1, ih)
    };
  }

  function applyPhysicalMediaBounds() {
    const stagePane = document.getElementById('stage-pane');
    const contentEl = document.getElementById('stage-review-content');
    if (!contentEl) return;
    const cal = state.displayCal || loadDisplayCalibration();
    const boxes = contentEl.querySelectorAll('[data-media-box]');
    if (isMobileLayout() || cal.mode === 'fit') {
      boxes.forEach(box => {
        const kind = box.getAttribute('data-media-kind');
        if (kind === 'side') {
          box.classList.remove('phys-bounded');
          box.style.removeProperty('--side-col-max');
        } else {
          box.style.maxWidth = '';
          box.style.width = '';
        }
        const wrap = box.closest('.compare-section');
        if (wrap) {
          wrap.querySelectorAll('.wipe-range, .wipe-captions, .video-controls').forEach(el => {
            el.style.maxWidth = '';
          });
        }
      });
      syncAllWipeStages();
      return;
    }

    const availW = Math.max(260, contentEl.clientWidth - 4);
    const paneH = stagePane ? stagePane.clientHeight : window.innerHeight;
    const availH = Math.max(260, paneH - 180);

    boxes.forEach(box => {
      const kind = box.getAttribute('data-media-kind');
      const wPx = Number(box.getAttribute('data-media-w') || 0);
      const hPx = Number(box.getAttribute('data-media-h') || 0);
      const phys = resolveMediaPhysicalCssSize(wPx, hPx);

      if (kind === 'side') {
        const colAvailW = Math.max(160, (availW - 14) / 2);
        const s = Math.min(1.0, colAvailW / phys.wCss, availH / phys.hCss);
        const targetColW = Math.max(150, Math.round(phys.wCss * s));
        box.classList.add('phys-bounded');
        box.style.setProperty('--side-col-max', `${targetColW}px`);
      } else if (kind === 'stitched') {
        const bw = Math.max(0.2, Math.min(0.8, Number(box.getAttribute('data-before-w') || 0.496)));
        const oneWPx = wPx > 0 ? Math.round(wPx * bw) : 0;
        const onePhys = resolveMediaPhysicalCssSize(oneWPx, hPx);
        const totalPhysW = onePhys.wCss / bw;
        const totalPhysH = (wPx > 0 && hPx > 0) ? (totalPhysW * (hPx / wPx)) : onePhys.hCss;
        const oneScale = Math.min(1.0, availW / totalPhysW, availH / totalPhysH);
        const targetTotalW = Math.max(220, Math.round(totalPhysW * oneScale));
        box.style.maxWidth = `${targetTotalW}px`;
        const wrap = box.closest('.compare-section');
        if (wrap) {
          wrap.querySelectorAll('.video-controls').forEach(el => {
            el.style.maxWidth = `${targetTotalW}px`;
          });
        }
      } else {
        const s = Math.min(1.0, availW / phys.wCss, availH / phys.hCss);
        const targetW = Math.max(160, Math.round(phys.wCss * s));
        box.style.maxWidth = `${targetW}px`;
        const wrap = box.closest('.compare-section, .entrance-single-wrap');
        if (wrap) {
          wrap.querySelectorAll('.wipe-range, .wipe-captions, .video-controls').forEach(el => {
            el.style.maxWidth = `${targetW}px`;
          });
        }
      }
    });
    syncAllWipeStages();
  }

  function renderSingleEntranceHtml(key, imgRel, imgSize) {
    const iw = (Array.isArray(imgSize) && imgSize[0]) ? imgSize[0] : '';
    const ih = (Array.isArray(imgSize) && imgSize[1]) ? imgSize[1] : '';
    return `
      <div class="entrance-single-wrap">
        <div class="media-img-wrap" data-media-box="1" data-media-kind="single" data-media-w="${esc(iw)}" data-media-h="${esc(ih)}">
          <img class="entrance-single-frame" src="${esc(imgRel)}" alt="Entrance overview preview" draggable="false" data-zoom-src="${esc(imgRel)}" data-ann-key="${esc(key)}" data-ann-side="after" />
        </div>
        <div class="muted" style="text-align:center;">Unchanged across campaign &mdash; showing representative entrance frame.</div>
      </div>
    `;
  }

  function renderImageComparisonHtml(key, beforeRel, afterRel, beforeLabel, afterLabel, annotations = [], beforeSize = null, afterSize = null) {
    const anns = Array.isArray(annotations) ? annotations : [];
    window.__annRegistry[key] = anns;
    const refSize = (Array.isArray(afterSize) && afterSize[0] && afterSize[1])
      ? afterSize
      : ((Array.isArray(beforeSize) && beforeSize[0] && beforeSize[1]) ? beforeSize : null);
    const mw = refSize ? refSize[0] : '';
    const mh = refSize ? refSize[1] : '';
    const mode = state.compareModes[key] || 'wipe';
    const hasBoth = Boolean(beforeRel && afterRel);
    const hasAudit = anns.some(a => (a.source || 'audit') === 'audit');
    const hasDiff = anns.some(a => a.source === 'diff');
    const scopeCls = annScopeClassNames(key, hasAudit, hasDiff);
    const annControls = renderAnnToggleControlsHtml(key, hasAudit, hasDiff);
    const controls = hasBoth ? `
      <div class="compare-toolbar">
        <span class="micro-label">Before &amp; After</span>
        <div class="compare-toolbar-right">
          ${annControls}
          <div class="segmented segmented-sm" role="group" aria-label="Image Comparison Mode">
            <button class="seg-btn ${mode === 'wipe' ? 'active' : ''}" type="button" data-cmp-key="${esc(key)}" data-cmp-mode="wipe">Wipe Slider</button>
            <button class="seg-btn ${mode === 'side' ? 'active' : ''}" type="button" data-cmp-key="${esc(key)}" data-cmp-mode="side">Side-by-Side</button>
          </div>
        </div>
      </div>
    ` : (annControls ? `
      <div class="compare-toolbar">
        <span class="micro-label">Snapshot</span>
        <div class="compare-toolbar-right">${annControls}</div>
      </div>
    ` : '');
    const legendHtml = renderAnnotationLegendHtml(anns);

    if (hasBoth && mode === 'wipe') {
      const wipeBeforeAnns = renderAnnotationBoxesHtml(anns, 'before', { isAfterVariant: false });
      const wipeAfterAnns = renderAnnotationBoxesHtml(anns, 'after', { isAfterVariant: true });
      return `
        <div class="compare-section ${scopeCls}" data-ann-scope="${esc(key)}">
          ${controls}
          <div class="wipe-stage" data-media-box="1" data-media-kind="wipe" data-media-w="${esc(mw)}" data-media-h="${esc(mh)}" data-wipe-stage="${esc(key)}" data-before-src="${esc(beforeRel)}" data-after-src="${esc(afterRel)}" data-before-label="${esc(beforeLabel)}" data-after-label="${esc(afterLabel)}" data-ann-key="${esc(key)}">
            <img class="base-img" src="${esc(afterRel)}" alt="${esc(afterLabel)}" draggable="false" />
            ${wipeAfterAnns ? `<div class="ann-layer">${wipeAfterAnns}</div>` : ''}
            <div class="wipe-overlay" style="width:50%;">
              <img src="${esc(beforeRel)}" alt="${esc(beforeLabel)}" draggable="false" />
              ${wipeBeforeAnns ? `<div class="ann-wipe-overlay-layer">${wipeBeforeAnns}</div>` : ''}
            </div>
            <div class="wipe-divider" style="left:50%;" aria-hidden="true"></div>
          </div>
          <input class="wipe-range" type="range" min="0" max="100" value="50" data-wipe-input="${esc(key)}" aria-label="Before and After wipe slider" />
          <div class="wipe-captions">
            <span>Left: ${esc(beforeLabel)}</span>
            <span>Right: ${esc(afterLabel)}</span>
          </div>
          ${legendHtml}
        </div>
      `;
    }

    const sideBeforeAnns = renderAnnotationBoxesHtml(anns, 'before', { isAfterVariant: false });
    const sideAfterAnns = renderAnnotationBoxesHtml(anns, 'after', { isAfterVariant: true });
    return `
      <div class="compare-section ${scopeCls}" data-ann-scope="${esc(key)}">
        ${controls}
        <div class="side-grid" data-media-box="1" data-media-kind="side" data-media-w="${esc(mw)}" data-media-h="${esc(mh)}">
          <div class="media-frame">
            <div class="media-frame-label">${esc(beforeLabel)}</div>
            ${beforeRel ? `<div class="media-img-wrap"><img src="${esc(beforeRel)}" alt="${esc(beforeLabel)}" draggable="false" data-zoom-src="${esc(beforeRel)}" data-ann-key="${esc(key)}" data-ann-side="before" data-pair-before="${esc(beforeRel)}" data-pair-after="${esc(afterRel)}" data-pair-before-label="${esc(beforeLabel)}" data-pair-after-label="${esc(afterLabel)}" />${sideBeforeAnns ? `<div class="ann-layer">${sideBeforeAnns}</div>` : ''}</div>` : '<div class="muted">No image recorded</div>'}
          </div>
          <div class="media-frame">
            <div class="media-frame-label">${esc(afterLabel)}</div>
            ${afterRel ? `<div class="media-img-wrap"><img src="${esc(afterRel)}" alt="${esc(afterLabel)}" draggable="false" data-zoom-src="${esc(afterRel)}" data-ann-key="${esc(key)}" data-ann-side="after" data-pair-before="${esc(beforeRel)}" data-pair-after="${esc(afterRel)}" data-pair-before-label="${esc(beforeLabel)}" data-pair-after-label="${esc(afterLabel)}" />${sideAfterAnns ? `<div class="ann-layer">${sideAfterAnns}</div>` : ''}</div>` : '<div class="muted">No image recorded</div>'}
          </div>
        </div>
        ${legendHtml}
      </div>
    `;
  }

  function renderDefectCardHtml(d, showPathJump, showRoundJump = true) {
    const catLabel = d.category === 'motion' ? 'Motion & Transition' : 'Static Layout';
    const cmpKey = `defect-${d.path_id}-${d.defect_id}`;
    const vidKey = `vid-${d.path_id}-${d.defect_id}`;
    const anns = Array.isArray(d.annotations) ? d.annotations : [];
    const hasAudit = anns.some(a => (a.source || 'audit') === 'audit');
    const hasDiff = anns.some(a => a.source === 'diff');
    const scopeCls = annScopeClassNames(cmpKey, hasAudit, hasDiff);
    const annControls = renderAnnToggleControlsHtml(cmpKey, hasAudit, hasDiff);
    let motionHtml = '';
    if (d.category === 'motion') {
      if (d.compare_video_rel) {
        const vl = d.compare_video_layout || { before_x: 0.0, before_w: 0.496, after_x: 0.504, after_w: 0.496 };
        const cvSize = Array.isArray(d.compare_video_size) ? d.compare_video_size : [];
        const vidBeforeBoxes = renderAnnotationBoxesHtml(anns, 'before', { xScale: vl.before_w, xOffset: vl.before_x, isAfterVariant: false });
        const vidAfterBoxes = renderAnnotationBoxesHtml(anns, 'after', { xScale: vl.after_w, xOffset: vl.after_x, isAfterVariant: true });
        const vidBoxes = vidBeforeBoxes + vidAfterBoxes;
        motionHtml = `
          <div class="compare-section video-stage ${scopeCls}" data-ann-scope="${esc(cmpKey)}">
            <div class="compare-toolbar">
              <span class="micro-label">Motion Comparison &middot; Left: Before &middot; Right: After</span>
              ${annControls ? `<div class="compare-toolbar-right">${annControls}</div>` : ''}
            </div>
            <div class="video-canvas-wrap" data-media-box="1" data-media-kind="stitched" data-media-w="${esc(cvSize[0] || '')}" data-media-h="${esc(cvSize[1] || '')}" data-before-w="${esc(vl.before_w)}">
              <video id="${esc(vidKey)}" src="${esc(d.compare_video_rel)}" controls loop playsinline webkit-playsinline muted preload="metadata"></video>
              ${vidBoxes ? `<div class="ann-layer">${vidBoxes}</div>` : ''}
            </div>
            <div class="video-controls">
              <button class="btn" type="button" data-vid-toggle="${esc(vidKey)}">Play / Pause</button>
              <div class="segmented segmented-sm" role="group" aria-label="Playback speed">
                <button class="seg-btn" type="button" data-vid-speed="${esc(vidKey)}" data-rate="0.25">0.25&times;</button>
                <button class="seg-btn" type="button" data-vid-speed="${esc(vidKey)}" data-rate="0.5">0.5&times;</button>
                <button class="seg-btn active" type="button" data-vid-speed="${esc(vidKey)}" data-rate="1">1&times;</button>
              </div>
            </div>
            ${renderAnnotationLegendHtml(anns)}
          </div>
        `;
      } else if (d.before.video_rel || d.after.video_rel) {
        const vidB = renderAnnotationBoxesHtml(anns, 'before', { isAfterVariant: false });
        const vidA = renderAnnotationBoxesHtml(anns, 'after', { isAfterVariant: true });
        const vSize = (Array.isArray(d.after.video_size) && d.after.video_size[0])
          ? d.after.video_size
          : (Array.isArray(d.before.video_size) ? d.before.video_size : []);
        motionHtml = `
          <div class="compare-section video-stage ${scopeCls}" data-ann-scope="${esc(cmpKey)}">
            ${annControls ? `<div class="compare-toolbar"><span class="micro-label">Motion Clips</span><div class="compare-toolbar-right">${annControls}</div></div>` : ''}
            <div class="side-grid" data-media-box="1" data-media-kind="side" data-media-w="${esc(vSize[0] || '')}" data-media-h="${esc(vSize[1] || '')}">
              <div class="media-frame">
                <div class="media-frame-label">Before Clip</div>
                ${d.before.video_rel ? `<div class="media-img-wrap"><video src="${esc(d.before.video_rel)}" controls loop playsinline webkit-playsinline muted preload="metadata"></video>${vidB ? `<div class="ann-layer">${vidB}</div>` : ''}</div>` : '<div class="muted">No clip</div>'}
              </div>
              <div class="media-frame">
                <div class="media-frame-label">After Clip</div>
                ${d.after.video_rel ? `<div class="media-img-wrap"><video src="${esc(d.after.video_rel)}" controls loop playsinline webkit-playsinline muted preload="metadata"></video>${vidA ? `<div class="ann-layer">${vidA}</div>` : ''}</div>` : '<div class="muted">No clip</div>'}
              </div>
            </div>
            ${renderAnnotationLegendHtml(anns)}
          </div>
        `;
      }
    }

    const hasMotionVideo = Boolean(
      d.category === 'motion' && (d.compare_video_rel || d.before.video_rel || d.after.video_rel)
    );
    const imgHtml = (!hasMotionVideo && (d.before.frame_rel || d.after.frame_rel))
      ? renderImageComparisonHtml(
          cmpKey,
          d.before.frame_rel,
          d.after.frame_rel,
          'Before',
          'After',
          anns,
          d.before.frame_size,
          d.after.frame_size
        )
      : '';

    const cleanLegacyVisualText = (raw) => {
      let s = String(raw || '').trim();
      if (!s) return '';
      s = s.replace(/^Verified\s+PASS(?:\s+in\s+run-\d+)?(?:\s+frame_\d+(?:\.png)?)?\s*:\s*/i, '');
      const dtMap = {
        XXXL: 'Extra Extra Extra Large',
        XXL: 'Extra Extra Large',
        XL: 'Extra Large',
        L: 'Large',
        M: 'Medium'
      };
      s = s.replace(/\b(?:UICTContentSizeCategory)?Accessibility(XXXL|XXL|XL|L|M)\b/g, (_m, code) => `Accessibility ${dtMap[code] || code}`);
      return s.trim();
    };

    const rawWhatChanged = Array.isArray(d.what_changed)
      ? d.what_changed.map(item => String(item || '').trim()).filter(Boolean)
      : [];
    let narrativeHtml = '';
    if (rawWhatChanged.length > 0) {
      narrativeHtml = `
        <div class="what-changed-block">
          <div class="micro-label">What Changed</div>
          <ul class="what-changed-list">${rawWhatChanged.map(item => `<li>${esc(item)}</li>`).join('')}</ul>
        </div>
      `;
    } else if (d.status === 'fixed') {
      const fallbackBullets = [];
      const cleanedAfter = cleanLegacyVisualText(d.after && d.after.note);
      const cleanedBefore = cleanLegacyVisualText(d.before && d.before.note);
      if (cleanedAfter) fallbackBullets.push(cleanedAfter);
      else if (cleanedBefore) fallbackBullets.push(cleanedBefore);
      else fallbackBullets.push('Visual issue resolved and verified in the updated capture.');
      narrativeHtml = `
        <div class="what-changed-block">
          <div class="micro-label">What Changed</div>
          <ul class="what-changed-list">${fallbackBullets.map(item => `<li>${esc(item)}</li>`).join('')}</ul>
        </div>
      `;
    } else {
      const observed = cleanLegacyVisualText(d.before && d.before.note) || 'Visual issue observed prior to fix.';
      narrativeHtml = `
        <div class="what-changed-block">
          <div class="micro-label">Observed Issue</div>
          <div class="observed-issue-copy">${esc(observed)}</div>
        </div>
      `;
    }

    const hasFixSummary = Boolean(d.fix_summary && String(d.fix_summary).trim());
    const changedFiles = Array.isArray(d.changed_files) ? d.changed_files.filter(Boolean) : [];
    const implHtml = (hasFixSummary || changedFiles.length > 0)
      ? `<details class="impl-details changed-files"><summary>Implementation Details${changedFiles.length > 0 ? ` &middot; ${changedFiles.length} ${changedFiles.length === 1 ? 'file' : 'files'}` : ''}</summary><div class="impl-details-body">${hasFixSummary ? `<div class="fix-summary"><strong>Technical Change:</strong> ${esc(d.fix_summary)}</div>` : ''}${changedFiles.length > 0 ? `<div><strong>Changed Files:</strong><ul class="mono changed-files-list">${changedFiles.map(f => `<li>${esc(f)}</li>`).join('')}</ul></div>` : ''}</div></details>`
      : '';

    return `
      <article class="defect-entry" id="card-${esc(d.path_id)}-${esc(d.defect_id)}">
        <div class="defect-header">
          <div class="defect-header-main">
            <h3>${esc(cleanLegacyVisualText(d.title))}</h3>
            <div class="meta-row" style="margin-top:4px;">
              <span class="status-pill"><span class="status-dot ${esc(d.status)}"></span>${esc(statusLabel(d.status))}</span>
              <span class="meta-sep">&middot;</span>
              <span>${esc(catLabel)}</span>
              <span class="meta-sep">&middot;</span>
              <span>${esc(d.severity || 'medium')} severity</span>
              ${d.scene_screen ? `<span class="meta-sep">&middot;</span><span class="mono">${esc(d.scene_screen)}</span>` : ''}
              ${(showRoundJump && d.round_id && d.round_label) ? `<span class="meta-sep">&middot;</span><button class="round-badge-btn" type="button" data-jump-round="${esc(d.round_id)}" data-jump-defect-card="${esc(d.path_id)}-${esc(d.defect_id)}">${esc(d.round_label)}</button>` : ''}
              ${showPathJump ? `<span class="meta-sep">&middot;</span><span>${esc(d.path_title || d.path_id)}</span>` : ''}
            </div>
          </div>
          ${showPathJump ? `<div class="defect-header-aside"><button class="ghost-link" type="button" data-jump-path="${esc(d.path_id)}" data-jump-defect="${esc(d.defect_id)}">View in Path &rarr;</button></div>` : ''}
        </div>
        ${motionHtml}
        ${imgHtml}
        ${narrativeHtml}
        ${implHtml}
      </article>
    `;
  }

  function wireInteractiveControls(root) {
    root.querySelectorAll('[data-cmp-key]').forEach(btn => {
      btn.addEventListener('click', () => {
        const key = btn.getAttribute('data-cmp-key');
        const mode = btn.getAttribute('data-cmp-mode');
        state.compareModes[key] = mode;
        renderReviewStage();
      });
    });

    while (activeWipeObservers.length > 0) {
      const obs = activeWipeObservers.pop();
      try { obs.disconnect(); } catch (_err) {}
    }

    root.querySelectorAll('[data-wipe-input]').forEach(input => {
      const key = input.getAttribute('data-wipe-input');
      const stage = root.querySelector(`[data-wipe-stage="${key}"]`);
      if (!stage) return;
      const overlay = stage.querySelector('.wipe-overlay');
      const divider = stage.querySelector('.wipe-divider');
      const baseImg = stage.querySelector('img.base-img');
      const overlayImg = overlay ? overlay.querySelector('img') : null;
      const overlayAnn = overlay ? overlay.querySelector('.ann-wipe-overlay-layer') : null;
      const syncWidth = () => {
        if (stage.clientWidth > 0) {
          const wPx = stage.clientWidth + 'px';
          if (overlayImg) overlayImg.style.width = wPx;
          if (overlayAnn) overlayAnn.style.width = wPx;
        }
      };
      const applyPct = (pctVal) => {
        const clamped = Math.max(0, Math.min(100, Number(pctVal) || 0));
        const rounded = Math.round(clamped * 10) / 10;
        input.value = String(Math.round(rounded));
        const pct = rounded + '%';
        if (overlay) overlay.style.width = pct;
        if (divider) divider.style.left = pct;
        syncWidth();
      };

      syncWidth();
      requestAnimationFrame(syncWidth);
      if (baseImg) baseImg.addEventListener('load', syncWidth);
      if (overlayImg) overlayImg.addEventListener('load', syncWidth);
      if (typeof ResizeObserver !== 'undefined') {
        const ro = new ResizeObserver(syncWidth);
        ro.observe(stage);
        activeWipeObservers.push(ro);
      }

      input.addEventListener('input', () => {
        applyPct(input.value);
      });

      let dragStartX = 0;
      let dragStartY = 0;
      let tracking = false;
      let dragging = false;
      let suppressNextClick = false;
      const pctFromClientX = (clientX) => {
        const rect = stage.getBoundingClientRect();
        if (!rect.width) return 50;
        return ((clientX - rect.left) / rect.width) * 100;
      };
      stage.addEventListener('dragstart', (e) => {
        e.preventDefault();
      });
      stage.addEventListener('pointerdown', (e) => {
        if (e.button !== 0 && e.pointerType === 'mouse') return;
        const onDivider = Boolean(e.target && e.target.closest && e.target.closest('.wipe-divider'));
        if (onDivider) {
          e.preventDefault();
          tracking = true;
          dragging = true;
          suppressNextClick = true;
          dragStartX = e.clientX;
          dragStartY = e.clientY;
          stage.classList.add('is-scrubbing');
          try { stage.setPointerCapture(e.pointerId); } catch (_err) {}
          applyPct(pctFromClientX(e.clientX));
          return;
        }
        if (e.pointerType === 'mouse') e.preventDefault();
        tracking = true;
        dragging = false;
        dragStartX = e.clientX;
        dragStartY = e.clientY;
      });
      stage.addEventListener('pointermove', (e) => {
        if (!tracking) return;
        const dx = e.clientX - dragStartX;
        const dy = e.clientY - dragStartY;
        if (!dragging) {
          if (Math.abs(dx) < 6 && Math.abs(dy) < 6) return;
          if (Math.abs(dy) > Math.abs(dx)) {
            tracking = false;
            return;
          }
          dragging = true;
          suppressNextClick = true;
          stage.classList.add('is-scrubbing');
          try { stage.setPointerCapture(e.pointerId); } catch (_err) {}
        }
        if (dragging) {
          applyPct(pctFromClientX(e.clientX));
        }
      });
      const endDrag = (e) => {
        if (!tracking) return;
        if (dragging) {
          applyPct(pctFromClientX(e.clientX));
          try { stage.releasePointerCapture(e.pointerId); } catch (_err) {}
        }
        stage.classList.remove('is-scrubbing');
        tracking = false;
        dragging = false;
      };
      stage.addEventListener('pointerup', endDrag);
      stage.addEventListener('pointercancel', endDrag);
      stage.addEventListener('click', (e) => {
        const onDivider = Boolean(e.target && e.target.closest && e.target.closest('.wipe-divider'));
        if (suppressNextClick || onDivider) {
          suppressNextClick = false;
          e.preventDefault();
          e.stopPropagation();
          return;
        }
        const pct = pctFromClientX(e.clientX);
        const curSplit = parseFloat(input.value || '50');
        const chooseBefore = pct <= curSplit;
        const src = stage.getAttribute(chooseBefore ? 'data-before-src' : 'data-after-src');
        const label = stage.getAttribute(chooseBefore ? 'data-before-label' : 'data-after-label');
        const annKey = stage.getAttribute('data-ann-key');
        const anns = (annKey && window.__annRegistry && window.__annRegistry[annKey]) || [];
        openZoom(src, anns, chooseBefore ? 'before' : 'after', label, annKey, {
          sourceEl: stage,
          pair: {
            beforeSrc: stage.getAttribute('data-before-src'),
            afterSrc: stage.getAttribute('data-after-src'),
            beforeLabel: stage.getAttribute('data-before-label') || 'Before',
            afterLabel: stage.getAttribute('data-after-label') || 'After',
          },
        });
      });
    });

    root.querySelectorAll('[data-zoom-src]').forEach(img => {
      img.addEventListener('click', () => {
        const src = img.getAttribute('data-zoom-src');
        const annKey = img.getAttribute('data-ann-key');
        const annSide = img.getAttribute('data-ann-side') || 'both';
        const anns = (annKey && window.__annRegistry && window.__annRegistry[annKey]) || [];
        const pBefore = img.getAttribute('data-pair-before');
        const pAfter = img.getAttribute('data-pair-after');
        const pair = (pBefore && pAfter) ? {
          beforeSrc: pBefore,
          afterSrc: pAfter,
          beforeLabel: img.getAttribute('data-pair-before-label') || 'Before',
          afterLabel: img.getAttribute('data-pair-after-label') || 'After',
        } : null;
        openZoom(src, anns, annSide, img.getAttribute('alt') || '', annKey, {
          sourceEl: img,
          pair,
        });
      });
    });

    root.querySelectorAll('[data-toggle-ann]').forEach(btn => {
      btn.addEventListener('click', () => {
        const sec = btn.closest('[data-ann-scope]');
        const scopeKey = btn.getAttribute('data-ann-scope') || (sec && sec.getAttribute('data-ann-scope')) || '__default__';
        toggleAnnotationSource(scopeKey, btn.getAttribute('data-toggle-ann'));
      });
    });

    root.querySelectorAll('.compare-section').forEach(section => {
      const chips = section.querySelectorAll('[data-ann-chip-idx]');
      const boxes = section.querySelectorAll('[data-ann-idx]');
      if (chips.length === 0 || boxes.length === 0) return;
      const setHighlight = (targetIdx) => {
        boxes.forEach(b => {
          const active = targetIdx !== null && b.getAttribute('data-ann-idx') === targetIdx;
          b.classList.toggle('highlighted', active);
          b.classList.toggle('dimmed', targetIdx !== null && !active);
        });
        chips.forEach(c => {
          const active = targetIdx !== null && c.getAttribute('data-ann-chip-idx') === targetIdx;
          c.classList.toggle('highlighted', active);
        });
      };
      chips.forEach(chip => {
        const idx = chip.getAttribute('data-ann-chip-idx');
        chip.addEventListener('mouseenter', () => setHighlight(idx));
        chip.addEventListener('mouseleave', () => setHighlight(null));
        chip.addEventListener('click', () => {
          const already = chip.classList.contains('highlighted');
          setHighlight(already ? null : idx);
        });
      });
    });

    root.querySelectorAll('[data-vid-toggle]').forEach(btn => {
      btn.addEventListener('click', () => {
        const vid = document.getElementById(btn.getAttribute('data-vid-toggle'));
        if (!vid) return;
        if (vid.paused) vid.play();
        else vid.pause();
      });
    });

    root.querySelectorAll('[data-vid-speed]').forEach(btn => {
      btn.addEventListener('click', () => {
        const vidId = btn.getAttribute('data-vid-speed');
        const rate = parseFloat(btn.getAttribute('data-rate') || '1');
        const vid = document.getElementById(vidId);
        if (vid) vid.playbackRate = rate;
        root.querySelectorAll(`[data-vid-speed="${vidId}"]`).forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
      });
    });

    root.querySelectorAll('[data-jump-path]').forEach(btn => {
      btn.addEventListener('click', () => {
        const pid = btn.getAttribute('data-jump-path');
        const did = btn.getAttribute('data-jump-defect');
        state.selectedPathId = pid;
        state.mode = 'exploration_path';
        if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
        renderApp();
        const target = document.getElementById(`card-${pid}-${did}`);
        if (target) target.scrollIntoView({ behavior: 'smooth', block: 'center' });
      });
    });

    root.querySelectorAll('[data-jump-round]').forEach(btn => {
      btn.addEventListener('click', () => {
        const rid = btn.getAttribute('data-jump-round');
        const cardSuffix = btn.getAttribute('data-jump-defect-card');
        const targetRound = (MODEL.rounds || []).find(r => r.round_id === rid);
        if (!targetRound) return;
        if (state.roundFilter === 'refined' && !targetRound.refined) {
          state.roundFilter = 'all';
        }
        state.selectedRoundId = rid;
        if (targetRound.primary_path_id) state.selectedPathId = targetRound.primary_path_id;
        state.mode = 'round';
        if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
        renderApp();
        if (cardSuffix) {
          const target = document.getElementById(`card-${cardSuffix}`);
          if (target) target.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      });
    });
  }

  function scrollActiveSidebarItemIntoView() {
    let containerId = 'path-sidebar';
    if (state.mode === 'round') containerId = 'round-sidebar';
    else if (state.mode === 'all_issues') containerId = 'issues-nav-list';
    const container = document.getElementById(containerId);
    if (!container) return;
    const activeBtn = container.querySelector('.path-item.active');
    if (activeBtn && typeof activeBtn.scrollIntoView === 'function') {
      activeBtn.scrollIntoView({ block: 'nearest' });
    }
  }

  function stepNavigation(delta) {
    if (state.mode === 'round') {
      const list = visibleRounds();
      if (list.length === 0) return;
      const curIdx = Math.max(0, list.findIndex(r => r.round_id === state.selectedRoundId));
      const nextIdx = Math.max(0, Math.min(list.length - 1, curIdx + delta));
      if (nextIdx === curIdx && list[curIdx].round_id === state.selectedRoundId) return;
      state.selectedRoundId = list[nextIdx].round_id;
      if (list[nextIdx].primary_path_id) state.selectedPathId = list[nextIdx].primary_path_id;
    } else if (state.mode === 'exploration_path') {
      const paths = MODEL.paths || [];
      if (paths.length === 0) return;
      const curIdx = Math.max(0, paths.findIndex(p => p.path_id === state.selectedPathId));
      const nextIdx = Math.max(0, Math.min(paths.length - 1, curIdx + delta));
      if (nextIdx === curIdx && paths[curIdx].path_id === state.selectedPathId) return;
      state.selectedPathId = paths[nextIdx].path_id;
    } else {
      const list = filteredDefects();
      if (list.length === 0) return;
      const curIdx = Math.max(0, list.findIndex(d => issueKeyOf(d) === state.selectedIssueKey));
      const nextIdx = Math.max(0, Math.min(list.length - 1, curIdx + delta));
      if (nextIdx === curIdx && issueKeyOf(list[curIdx]) === state.selectedIssueKey) return;
      state.selectedIssueKey = issueKeyOf(list[nextIdx]);
    }
    if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    renderApp();
    scrollActiveSidebarItemIntoView();
    scrollReviewToTop();
  }

  function renderSidebarLists() {
    const allRounds = MODEL.rounds || [];
    const refinedTotal = allRounds.filter(r => r.refined).length;
    const chipRefined = document.getElementById('round-filter-refined');
    const chipAll = document.getElementById('round-filter-all');
    if (chipRefined) {
      chipRefined.textContent = `Refined (${refinedTotal})`;
      chipRefined.classList.toggle('active', state.roundFilter === 'refined');
    }
    if (chipAll) {
      chipAll.textContent = `All (${allRounds.length})`;
      chipAll.classList.toggle('active', state.roundFilter === 'all');
    }

    const roundsVis = visibleRounds();
    const roundEl = document.getElementById('round-sidebar');
    if (roundEl) {
      if (allRounds.length === 0) {
        roundEl.innerHTML = '<div class="muted" style="padding:8px;">No rounds recorded yet.</div>';
      } else if (roundsVis.length === 0) {
        roundEl.innerHTML = `
          <div class="muted" style="padding:8px; display:flex; flex-direction:column; gap:8px;">
            <span>No rounds recorded defect fixes.</span>
            <button id="show-all-rounds-btn" class="btn" type="button">Show All Rounds (${allRounds.length})</button>
          </div>
        `;
        const showAllBtn = document.getElementById('show-all-rounds-btn');
        if (showAllBtn) {
          showAllBtn.addEventListener('click', () => {
            state.roundFilter = 'all';
            renderApp();
          });
        }
      } else {
        if (!roundsVis.some(r => r.round_id === state.selectedRoundId)) {
          state.selectedRoundId = roundsVis[0].round_id;
        }
        const pathById = Object.fromEntries((MODEL.paths || []).map(p => [p.path_id, p]));
        roundEl.innerHTML = roundsVis.map(r => {
          const isAct = r.round_id === state.selectedRoundId;
          const pObj = r.primary_path_id ? pathById[r.primary_path_id] : null;
          const pathSubtitle = pObj ? pObj.title : ((r.path_ids && r.path_ids.length > 0) ? r.path_ids.join(', ') : 'Audit pass');
          const metaParts = [];
          if (r.wave != null) metaParts.push(`Wave ${r.wave}`);
          if (r.defects_total > 0) metaParts.push(`${r.defects_fixed}/${r.defects_total} fixed`);
          else metaParts.push('Clean pass');
          const durTxt = formatDurationSec(r.duration_sec);
          if (durTxt) metaParts.push(durTxt);
          const dotStatus = r.defects_total > 0 ? (r.defects_fixed === r.defects_total ? 'passed' : 'in_progress') : r.status;
          return `
            <button class="path-item ${isAct ? 'active' : ''}" type="button" data-select-round="${esc(r.round_id)}">
              <div class="path-item-title">
                <span>${esc(r.label)}</span>
                <span class="status-dot ${esc(dotStatus)}"></span>
              </div>
              <div class="path-item-meta" style="color:var(--ink-secondary);">${esc(pathSubtitle)}</div>
              <div class="path-item-meta">${metaParts.map(esc).join(' &middot; ')}</div>
            </button>
          `;
        }).join('');
        roundEl.querySelectorAll('[data-select-round]').forEach(btn => {
          btn.addEventListener('click', () => {
            const rid = btn.getAttribute('data-select-round');
            state.selectedRoundId = rid;
            const rObj = roundsVis.find(item => item.round_id === rid);
            if (rObj && rObj.primary_path_id) state.selectedPathId = rObj.primary_path_id;
            closeDrawer();
            if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
            renderApp();
            scrollReviewToTop();
          });
        });
      }
    }
    const paths = MODEL.paths || [];
    const pathEl = document.getElementById('path-sidebar');
    if (paths.length === 0) {
      pathEl.innerHTML = '<div class="muted" style="padding:8px;">No exploration paths recorded yet.</div>';
    } else {
      pathEl.innerHTML = paths.map(p => {
        const fixedCnt = (p.defects || []).filter(d => d.status === 'fixed').length;
        const totalCnt = (p.defects || []).length;
        const isAct = p.path_id === state.selectedPathId;
        return `
          <button class="path-item ${isAct ? 'active' : ''}" type="button" data-select-path="${esc(p.path_id)}">
            <div class="path-item-title">
              <span>${esc(p.title)}</span>
              <span class="status-dot ${esc(p.status)}"></span>
            </div>
            <div class="path-item-meta">${esc(p.priority)} &middot; ${fixedCnt}/${totalCnt} fixed &middot; ${(p.steps || []).length} steps</div>
          </button>
        `;
      }).join('');
      pathEl.querySelectorAll('[data-select-path]').forEach(btn => {
        btn.addEventListener('click', () => {
          state.selectedPathId = btn.getAttribute('data-select-path');
          closeDrawer();
          if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
          renderApp();
          scrollReviewToTop();
        });
      });
    }

    const issues = filteredDefects();
    const issueNavEl = document.getElementById('issues-nav-list');
    if (issues.length === 0) {
      issueNavEl.innerHTML = '<div class="muted" style="padding:8px;">No issues match the current filters.</div>';
    } else {
      if (!issues.some(d => issueKeyOf(d) === state.selectedIssueKey)) {
        state.selectedIssueKey = issueKeyOf(issues[0]);
      }
      issueNavEl.innerHTML = issues.map(d => {
        const k = issueKeyOf(d);
        const isAct = k === state.selectedIssueKey;
        const cat = d.category === 'motion' ? 'Motion' : 'Static';
        return `
          <button class="path-item ${isAct ? 'active' : ''}" type="button" data-select-issue="${esc(k)}">
            <div class="path-item-title">
              <span>${esc(d.title)}</span>
              <span class="status-dot ${esc(d.status)}"></span>
            </div>
            <div class="path-item-meta">${esc(cat)} &middot; ${esc(d.severity || 'medium')} &middot; ${esc(d.path_title)}</div>
          </button>
        `;
      }).join('');
      issueNavEl.querySelectorAll('[data-select-issue]').forEach(btn => {
        btn.addEventListener('click', () => {
          state.selectedIssueKey = btn.getAttribute('data-select-issue');
          closeDrawer();
          if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
          renderApp();
          scrollReviewToTop();
        });
      });
    }
  }

  function activeStepsContext() {
    const paths = MODEL.paths || [];
    if (state.mode === 'round') {
      const roundsVis = visibleRounds();
      const activeRound = roundsVis.find(r => r.round_id === state.selectedRoundId) || roundsVis[0] || null;
      if (!activeRound) return { path: null, highlightStep: null, highlightSteps: new Set(), fromIssuesMode: false };
      const p = paths.find(item => item.path_id === activeRound.primary_path_id) || null;
      const keySet = new Set(activeRound.defect_keys || []);
      const hiSet = new Set();
      if (p) {
        (p.defects || []).forEach(d => {
          if (keySet.has(issueKeyOf(d)) && d.step_index != null) {
            hiSet.add(Number(d.step_index));
          }
        });
      }
      return { path: p, highlightStep: null, highlightSteps: hiSet, fromIssuesMode: false };
    }
    if (state.mode === 'exploration_path') {
      const p = paths.find(item => item.path_id === state.selectedPathId) || paths[0] || null;
      return { path: p, highlightStep: null, highlightSteps: new Set(), fromIssuesMode: false };
    }
    const issues = filteredDefects();
    const activeDefect = issues.find(d => issueKeyOf(d) === state.selectedIssueKey) || issues[0] || null;
    if (!activeDefect) return { path: null, highlightStep: null, highlightSteps: new Set(), fromIssuesMode: true };
    const parentPath = paths.find(item => item.path_id === activeDefect.path_id) || null;
    const hi = activeDefect.step_index != null ? Number(activeDefect.step_index) : null;
    return { path: parentPath, highlightStep: hi, highlightSteps: hi !== null ? new Set([hi]) : new Set(), fromIssuesMode: true };
  }

  function renderStepsPanel() {
    const subEl = document.getElementById('steps-panel-subtitle');
    const bodyEl = document.getElementById('steps-panel-body');
    if (!bodyEl) return;
    const ctx = activeStepsContext();
    const p = ctx.path;
    if (subEl) {
      if (!p) subEl.textContent = 'No active path';
      else if (ctx.fromIssuesMode) subEl.textContent = `Path: ${p.title}`;
      else {
        const prefix = p.direct_entry ? 'Direct Entry · ' : '';
        subEl.textContent = `${prefix}${(p.steps || []).length} steps · Entry: ${p.entry_screen || MODEL.root_screen || 'root'}`;
      }
    }
    if (!p || !(p.steps || []).length) {
      bodyEl.innerHTML = '<div class="muted">No exploration steps recorded.</div>';
      updateStepsControlsUi();
      return;
    }
    const listHtml = p.steps.map((st, idx) => {
      const stepNum = st.step_index != null ? Number(st.step_index) : (idx + 1);
      const isHighlight = (ctx.highlightStep !== null && stepNum === ctx.highlightStep) || Boolean(ctx.highlightSteps && ctx.highlightSteps.has(stepNum));
      const routeParts = [];
      if (st.from_screen) routeParts.push(st.from_screen);
      if (st.to_screen) routeParts.push(st.to_screen);
      return `
        <li class="step-card ${isHighlight ? 'active' : ''}" data-step-index="${stepNum}">
          <div class="step-card-top">
            <div class="step-card-title">
              <span class="step-num">${stepNum}</span>
              <span>${esc(st.action || 'Step')}</span>
            </div>
            ${isHighlight ? '<span class="step-issue-tag">Issue Step</span>' : ''}
          </div>
          ${routeParts.length ? `<div class="step-card-sub mono">${esc(routeParts.join(' -> '))}</div>` : ''}
          ${st.accessibility_target ? `<div class="step-card-sub mono">${esc(st.accessibility_target)}</div>` : ''}
          ${st.expected_outcome ? `<div class="step-card-sub">${esc(st.expected_outcome)}</div>` : ''}
        </li>
      `;
    }).join('');
    bodyEl.innerHTML = `<ol class="steps-panel-list">${listHtml}</ol>`;
    updateStepsControlsUi();
  }

  function renderStageTopbarAndDock(idx, total, label) {
    const topEl = document.getElementById('stage-topbar');
    const canPrev = total > 0 && idx > 0;
    const canNext = total > 0 && idx < total - 1;
    topEl.innerHTML = `
      <div class="meta-row">
        <span style="font-weight:600; color:var(--ink);">${esc(label)}</span>
        <span class="meta-sep">&middot;</span>
        <span>${total > 0 ? `${idx + 1} of ${total}` : '0 items'}</span>
      </div>
      <div class="stage-topbar-actions">
        <button class="btn" type="button" id="top-prev-btn" ${canPrev ? '' : 'disabled'}>&larr; Prev</button>
        <button class="btn" type="button" id="top-next-btn" ${canNext ? '' : 'disabled'}>Next &rarr;</button>
        <button class="btn" type="button" id="top-steps-btn">Steps</button>
        <button class="btn" type="button" id="top-map-btn">Map</button>
      </div>
    `;
    document.getElementById('top-prev-btn').addEventListener('click', () => stepNavigation(-1));
    document.getElementById('top-next-btn').addEventListener('click', () => stepNavigation(1));
    document.getElementById('top-steps-btn').addEventListener('click', toggleDesktopSteps);
    document.getElementById('top-map-btn').addEventListener('click', () => {
      if (state.mapMode === 'hidden') setMapMode(isDesktop() ? 'pip' : 'fullscreen');
      else if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
      else setMapMode('hidden');
    });
    updateTopMapButtonLabel();
    updateStepsControlsUi();

    const dockPrev = document.getElementById('dock-prev');
    const dockNext = document.getElementById('dock-next');
    const dockText = document.getElementById('dock-picker-text');
    dockPrev.disabled = !canPrev;
    dockNext.disabled = !canNext;
    dockText.textContent = total > 0 ? `${idx + 1}/${total} · ${label}` : label;
  }

  function renderReviewStage() {
    const contentEl = document.getElementById('stage-review-content');
    if (state.mode === 'round') {
      const roundsVis = visibleRounds();
      if (roundsVis.length === 0) {
        renderStageTopbarAndDock(0, 0, 'No Matching Rounds');
        contentEl.innerHTML = `
          <div class="empty-state">
            <div>No rounds match the current filter.</div>
            <button id="stage-show-all-rounds" class="btn" type="button">Show All Rounds</button>
          </div>
        `;
        const btnAll = document.getElementById('stage-show-all-rounds');
        if (btnAll) {
          btnAll.addEventListener('click', () => {
            state.roundFilter = 'all';
            renderApp();
          });
        }
        renderStepsPanel();
        return;
      }
      let curIdx = roundsVis.findIndex(r => r.round_id === state.selectedRoundId);
      if (curIdx < 0) {
        curIdx = 0;
        state.selectedRoundId = roundsVis[0].round_id;
      }
      const r = roundsVis[curIdx];
      const paths = MODEL.paths || [];
      const p = r.primary_path_id ? paths.find(item => item.path_id === r.primary_path_id) : null;
      if (p) state.selectedPathId = p.path_id;
      const topLabel = p ? `${r.label} · ${p.title}` : r.label;
      renderStageTopbarAndDock(curIdx, roundsVis.length, topLabel);

      let entranceSectionHtml = '';
      if (p) {
        const baseFrame = p.baseline ? p.baseline.frame_rel : null;
        const finFrame = p.final ? p.final.frame_rel : null;
        const baseSize = p.baseline ? p.baseline.frame_size : null;
        const finSize = p.final ? p.final.frame_size : null;
        if (p.entrance_changed && baseFrame && finFrame) {
          entranceSectionHtml = `
            <div>
              <div class="section-heading">Entrance Overview</div>
              ${renderImageComparisonHtml(`overview-${p.path_id}`, baseFrame, finFrame, 'Entrance Before (Baseline)', 'Entrance After (Final)', p.entrance_annotations || [], baseSize, finSize)}
            </div>
          `;
        } else if (finFrame || baseFrame) {
          entranceSectionHtml = `
            <div>
              <div class="section-heading">Entrance Overview</div>
              ${renderSingleEntranceHtml(`overview-${p.path_id}`, finFrame || baseFrame, finFrame ? finSize : baseSize)}
            </div>
          `;
        }
      }

      const keySet = new Set(r.defect_keys || []);
      const roundDefects = allDefectsFlat().filter(d => keySet.has(issueKeyOf(d)) || d.round_id === r.round_id);
      const multiPathRound = (r.path_ids || []).length > 1;
      const defectsHtml = roundDefects.length > 0
        ? roundDefects.map(d => renderDefectCardHtml(d, multiPathRound, false)).join('')
        : `<div class="round-clean-pass"><strong>Clean Audit Pass</strong> &mdash; No visual or interaction defects required fixes in ${esc(r.label)}${p ? ` on ${esc(p.title)}` : ''}.</div>`;

      const durTxt = formatDurationSec(r.duration_sec);
      const commitShort = r.commit ? String(r.commit).slice(0, 7) : '';
      const dotCls = roundDefects.length > 0
        ? (r.defects_fixed === roundDefects.length ? 'passed' : 'in_progress')
        : r.status;

      contentEl.innerHTML = `
        <div class="detail-panel">
          <div class="path-detail-header">
            <h2>${esc(p ? `${r.label}: ${p.title}` : r.label)}</h2>
            <div class="meta-row">
              <span class="status-pill"><span class="status-dot ${esc(dotCls)}"></span>${esc(statusLabel(r.status))}</span>
              ${r.wave != null ? `<span class="meta-sep">&middot;</span><span>Wave ${esc(r.wave)}</span>` : ''}
              ${commitShort ? `<span class="meta-sep">&middot;</span><span class="mono">commit ${esc(commitShort)}</span>` : ''}
              ${durTxt ? `<span class="meta-sep">&middot;</span><span>${esc(durTxt)}</span>` : ''}
              ${p ? `<span class="meta-sep">&middot;</span><span>${esc(p.priority)}</span><span class="meta-sep">&middot;</span><span class="mono">${esc(p.path_id)}</span><span class="meta-sep">&middot;</span><span>Entry: <span class="mono">${esc(p.entry_screen || MODEL.root_screen || 'root')}</span></span>` : ''}
              ${(p && p.focus_screen && p.focus_screen !== p.entry_screen) ? `<span class="meta-sep">&middot;</span><span>Scene: <span class="mono">${esc(p.focus_screen)}</span></span>` : ''}
              ${(p && p.direct_entry) ? `<span class="meta-sep">&middot;</span><span class="status-pill">Direct Entry</span>` : ''}
            </div>
          </div>

          ${entranceSectionHtml}

          <div>
            <div class="section-heading">Fixed Issues (${roundDefects.length})</div>
            <div class="issues-list">${defectsHtml}</div>
          </div>
        </div>
      `;
      wireInteractiveControls(contentEl);
      renderStepsPanel();
      applyPhysicalMediaBounds();
    } else if (state.mode === 'exploration_path') {
      const paths = MODEL.paths || [];
      const curIdx = paths.findIndex(p => p.path_id === state.selectedPathId);
      const p = curIdx >= 0 ? paths[curIdx] : paths[0];
      if (!p) {
        renderStageTopbarAndDock(0, 0, 'No Exploration Paths');
        contentEl.innerHTML = '<div class="empty-state">No exploration paths recorded yet.</div>';
        renderStepsPanel();
        return;
      }
      state.selectedPathId = p.path_id;
      renderStageTopbarAndDock(Math.max(0, curIdx), paths.length, p.title);

      const baseFrame = p.baseline ? p.baseline.frame_rel : null;
      const finFrame = p.final ? p.final.frame_rel : null;
      const baseSize = p.baseline ? p.baseline.frame_size : null;
      const finSize = p.final ? p.final.frame_size : null;
      let entranceSectionHtml = '';
      if (p.entrance_changed && baseFrame && finFrame) {
        entranceSectionHtml = `
          <div>
            <div class="section-heading">Entrance Overview</div>
            ${renderImageComparisonHtml(`overview-${p.path_id}`, baseFrame, finFrame, 'Entrance Before (Baseline)', 'Entrance After (Final)', p.entrance_annotations || [], baseSize, finSize)}
          </div>
        `;
      } else if (finFrame || baseFrame) {
        entranceSectionHtml = `
          <div>
            <div class="section-heading">Entrance Overview</div>
            ${renderSingleEntranceHtml(`overview-${p.path_id}`, finFrame || baseFrame, finFrame ? finSize : baseSize)}
          </div>
        `;
      }

      const defectsHtml = (p.defects || []).length > 0
        ? p.defects.map(d => renderDefectCardHtml({ ...d, path_title: p.title }, false)).join('')
        : '<div class="muted">No defects found on this exploration path.</div>';

      contentEl.innerHTML = `
        <div class="detail-panel">
          <div class="path-detail-header">
            <h2>${esc(p.title)}</h2>
            <div class="meta-row">
              <span class="status-pill"><span class="status-dot ${esc(p.status)}"></span>${esc(statusLabel(p.status))}</span>
              <span class="meta-sep">&middot;</span>
              <span>${esc(p.priority)}</span>
              <span class="meta-sep">&middot;</span>
              <span class="mono">${esc(p.path_id)}</span>
              <span class="meta-sep">&middot;</span>
              <span>Entry: <span class="mono">${esc(p.entry_screen || MODEL.root_screen || 'root')}</span></span>
              ${p.focus_screen && p.focus_screen !== p.entry_screen ? `<span class="meta-sep">&middot;</span><span>Scene: <span class="mono">${esc(p.focus_screen)}</span></span>` : ''}
              ${p.direct_entry ? `<span class="meta-sep">&middot;</span><span class="status-pill">Direct Entry</span>` : ''}
            </div>
          </div>

          ${entranceSectionHtml}

          <div>
            <div class="section-heading">Fixed Issues (${(p.defects || []).length})</div>
            <div class="issues-list">${defectsHtml}</div>
          </div>
        </div>
      `;
      wireInteractiveControls(contentEl);
      renderStepsPanel();
      applyPhysicalMediaBounds();
    } else {
      const issues = filteredDefects();
      if (issues.length === 0) {
        renderStageTopbarAndDock(0, 0, 'No Matching Issues');
        contentEl.innerHTML = `
          <div class="empty-state">
            <div>No issues match the current filters.</div>
            <button id="reset-filters-btn" class="btn" type="button">Reset Filters</button>
          </div>
        `;
        const resetBtn = document.getElementById('reset-filters-btn');
        if (resetBtn) {
          resetBtn.addEventListener('click', () => {
            document.getElementById('filter-category').value = 'all';
            document.getElementById('filter-status').value = 'all';
            const fRound = document.getElementById('filter-round');
            if (fRound) fRound.value = 'all';
            document.getElementById('filter-path').value = 'all';
            document.getElementById('filter-search').value = '';
            state.selectedIssueKey = null;
            renderApp();
          });
        }
        renderStepsPanel();
        return;
      }
      let curIdx = issues.findIndex(d => issueKeyOf(d) === state.selectedIssueKey);
      if (curIdx < 0) {
        curIdx = 0;
        state.selectedIssueKey = issueKeyOf(issues[0]);
      }
      const d = issues[curIdx];
      if (d && d.path_id) state.selectedPathId = d.path_id;
      renderStageTopbarAndDock(curIdx, issues.length, d.title);
      contentEl.innerHTML = `<div class="detail-panel">${renderDefectCardHtml(d, true)}</div>`;
      wireInteractiveControls(contentEl);
      renderStepsPanel();
      applyPhysicalMediaBounds();
    }
  }

  function syncModeTabs() {
    const roundBtn = document.getElementById('mode-round-btn');
    const pathBtn = document.getElementById('mode-path-btn');
    const issueBtn = document.getElementById('mode-issues-btn');
    const roundNav = document.getElementById('nav-round-section');
    const pathNav = document.getElementById('nav-path-section');
    const issueNav = document.getElementById('nav-issues-section');
    const isRound = state.mode === 'round';
    const isPath = state.mode === 'exploration_path';
    const isIssue = state.mode === 'all_issues';
    if (roundBtn) {
      roundBtn.classList.toggle('active', isRound);
      roundBtn.setAttribute('aria-selected', isRound ? 'true' : 'false');
    }
    pathBtn.classList.toggle('active', isPath);
    pathBtn.setAttribute('aria-selected', isPath ? 'true' : 'false');
    issueBtn.classList.toggle('active', isIssue);
    issueBtn.setAttribute('aria-selected', isIssue ? 'true' : 'false');
    if (roundNav) roundNav.classList.toggle('hidden', !isRound);
    pathNav.classList.toggle('hidden', !isPath);
    issueNav.classList.toggle('hidden', !isIssue);
  }

  function renderApp() {
    syncModeTabs();
    renderSidebarLists();
    renderReviewStage();
    if (state.mapMode !== 'hidden') renderExplorationMap();
  }

  document.getElementById('mode-round-btn').addEventListener('click', () => {
    state.mode = 'round';
    if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    renderApp();
    scrollReviewToTop();
  });
  document.getElementById('round-filter-refined').addEventListener('click', () => {
    state.roundFilter = 'refined';
    renderApp();
    scrollReviewToTop();
  });
  document.getElementById('round-filter-all').addEventListener('click', () => {
    state.roundFilter = 'all';
    renderApp();
    scrollReviewToTop();
  });

  document.getElementById('mode-path-btn').addEventListener('click', () => {
    state.mode = 'exploration_path';
    if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    renderApp();
    scrollReviewToTop();
  });
  document.getElementById('mode-issues-btn').addEventListener('click', () => {
    state.mode = 'all_issues';
    if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    renderApp();
    scrollReviewToTop();
  });

  document.getElementById('nav-map-btn').addEventListener('click', () => {
    if (state.mapMode === 'hidden') setMapMode(isDesktop() ? 'pip' : 'fullscreen');
    else if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    else setMapMode('hidden');
  });
  document.getElementById('map-expand-btn').addEventListener('click', () => setMapMode('fullscreen'));
  document.getElementById('map-pip-btn').addEventListener('click', () => setMapMode('pip'));
  document.getElementById('map-hide-btn').addEventListener('click', () => setMapMode('hidden'));
  document.getElementById('map-zoom-in').addEventListener('click', () => zoomMapBy(1.25));
  document.getElementById('map-zoom-out').addEventListener('click', () => zoomMapBy(1 / 1.25));
  document.getElementById('map-zoom-fit').addEventListener('click', () => fitMapToViewport({ animated: true }));
  document.getElementById('map-path-select').addEventListener('change', (e) => {
    state.selectedPathId = e.target.value;
    renderExplorationMap();
    renderSidebarLists();
  });
  const mobileLegendBtn = document.getElementById('map-mobile-legend-btn');
  if (mobileLegendBtn) {
    mobileLegendBtn.addEventListener('click', () => {
      const pop = document.getElementById('map-mobile-legend-popover');
      if (pop) pop.classList.toggle('hidden');
    });
  }
  const sheetCloseBtn = document.getElementById('map-sheet-close');
  if (sheetCloseBtn) {
    sheetCloseBtn.addEventListener('click', () => {
      state.mapSelectedScreenId = null;
      state.mapFocusedScreenId = null;
      renderExplorationMap();
    });
  }
  const sheetFocusBtn = document.getElementById('map-sheet-focus');
  if (sheetFocusBtn) {
    sheetFocusBtn.addEventListener('click', () => {
      if (state.mapSelectedScreenId) focusMapNode(state.mapSelectedScreenId);
    });
  }
  const sheetCycleBtn = document.getElementById('map-sheet-cycle');
  if (sheetCycleBtn) {
    sheetCycleBtn.addEventListener('click', () => {
      if (!state.mapSelectedScreenId) return;
      selectMobileMapNode(state.mapSelectedScreenId, true);
    });
  }
  const sheetOpenBtn = document.getElementById('map-sheet-open');
  if (sheetOpenBtn) {
    sheetOpenBtn.addEventListener('click', () => {
      state.mode = 'exploration_path';
      setMapMode('hidden');
      renderApp();
      scrollReviewToTop();
    });
  }

  document.getElementById('dock-prev').addEventListener('click', () => stepNavigation(-1));
  document.getElementById('dock-next').addEventListener('click', () => stepNavigation(1));
  document.getElementById('dock-picker').addEventListener('click', () => {
    if (state.drawerOpen) closeDrawer();
    else openDrawer();
  });
  document.getElementById('dock-map').addEventListener('click', () => setMapMode('fullscreen'));
  document.getElementById('dock-zoom-in').addEventListener('click', () => zoomMapBy(1.25));
  document.getElementById('dock-zoom-out').addEventListener('click', () => zoomMapBy(1 / 1.25));
  document.getElementById('dock-scale-fit').addEventListener('click', () => fitMapToViewport({ animated: true }));
  document.getElementById('dock-map-back').addEventListener('click', () => setMapMode('hidden'));

  const roundSelect = document.getElementById('filter-round');
  if (roundSelect) {
    (MODEL.rounds || []).forEach(r => {
      const opt = document.createElement('option');
      opt.value = r.round_id;
      opt.textContent = r.label;
      roundSelect.appendChild(opt);
    });
  }
  const pathSelect = document.getElementById('filter-path');
  (MODEL.paths || []).forEach(p => {
    const opt = document.createElement('option');
    opt.value = p.path_id;
    opt.textContent = p.title;
    pathSelect.appendChild(opt);
  });
  ['filter-category', 'filter-status', 'filter-round', 'filter-path'].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('change', () => {
      state.selectedIssueKey = null;
      renderSidebarLists();
      renderReviewStage();
    });
  });
  document.getElementById('filter-search').addEventListener('input', () => {
    renderSidebarLists();
    renderReviewStage();
  });

  try {
    const savedTheme = localStorage.getItem('auto-refine-theme');
    if (savedTheme === 'light' || savedTheme === 'dark') {
      document.documentElement.setAttribute('data-theme', savedTheme);
      state.theme = savedTheme;
    }
  } catch (_e) {}
  wireMapViewport();
  wirePipResize();
  wireLightboxViewport();
  wireOverlayScrollContainment();
  renderChromeHeaders();
  syncCalibrationModalUi();
  syncResponsiveStepsLayout();
  if (typeof ResizeObserver === 'function') {
    const stagePaneEl = document.querySelector('.stage-pane');
    if (stagePaneEl) {
      const ro = new ResizeObserver(() => {
        syncResponsiveStepsLayout();
        applyPhysicalMediaBounds();
      });
      ro.observe(stagePaneEl);
    }
  }
  window.addEventListener('resize', () => {
    syncResponsiveStepsLayout();
    applyPhysicalMediaBounds();
  });
  setMapMode(state.mapMode, { fromPopstate: true });
  renderApp();
  syncResponsiveStepsLayout();
  applyPhysicalMediaBounds();
