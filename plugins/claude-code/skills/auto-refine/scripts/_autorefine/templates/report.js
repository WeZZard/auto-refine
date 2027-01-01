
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
    g.setGraph({ rankdir: 'LR', nodesep: 48, ranksep: 112, marginx: pad, marginy: pad });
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

    // Route from left to right, then reverse the control points for return
    // arrows. Sort the ports on each side by the height of the other screen.
    const routes = regularEdges.map(edge => {
      const a = positioned.get(edge.from);
      const b = positioned.get(edge.to);
      const reversed = a.x > b.x;
      return { edge, reversed, left: reversed ? b : a, right: reversed ? a : b };
    });
    const ports = new Map();
    for (const route of routes) {
      for (const side of ['left', 'right']) {
        const node = route[side];
        const key = side + node.screen_id;
        if (!ports.has(key)) ports.set(key, []);
        ports.get(key).push({ route, side, node, other: side === 'left' ? route.right : route.left });
      }
    }
    for (const group of ports.values()) {
      group.sort((a, b) => a.other.y - b.other.y || a.route.reversed - b.route.reversed);
      group.forEach(({ route, side, node }, i) => {
        const spacing = Math.min(19, (node.h - 16) / Math.max(1, group.length - 1));
        route[side + 'Y'] = node.y + node.h / 2 + (i - (group.length - 1) / 2) * spacing;
      });
    }

    const loops = new Set(selfLoopEdges.map(edge => edge.from));
    const lanes = [];
    function curve(left, right, y1, y2, bend) {
      const start = left.x + left.w;
      const end = right.x;
      const gap = end - start;
      // Adjacent screens always have a clear gap. No trip around the graph
      // is necessary, even if the reverse transition uses the same gap.
      const obstacles = nodesOut.filter(n => n.x < end && n.x + n.w > start);
      if (!obstacles.length) {
        const dy = y2 - y1;
        const arc = Math.abs(dy) < 24 ? bend * 10 : 0;
        // Fan the longer curves closer to the busier end. Giving every
        // pair the same offset makes adjacent pairs nearly overlap.
        const fan = Math.sign(ports.get('left' + left.screen_id).length - ports.get('right' + right.screen_id).length);
        const bias = fan * Math.min(0.18, Math.abs(dy) / gap * 0.1) + Math.sign(dy) * bend * 0.035;
        return [[start, y1], [start + gap * (0.46 - bias), y1 + arc],
          [end - gap * (0.46 + bias), y2 + arc], [end, y2]];
      }

      // For a skipped rank, cross the intermediate columns in the nearest
      // clear horizontal band. Include space for the loops above their nodes.
      const bands = obstacles.map(n => [n.y - (loops.has(n.screen_id) ? 40 : 13), n.y + n.h + 13]);
      // Stay level at the far end when possible, leaving the center of
      // the adjacent gap clear for short transitions and their click targets.
      const choices = [y2, y1, ...bands.flat()];
      const cost = y => Math.abs(y - y2) + lanes.reduce((sum, lane) =>
        sum + (lane.start < end && lane.end > start && Math.abs(lane.y - y) < 9 ? 50 : 0), 0);
      const free = choices.filter(y => !bands.some(([a, b]) => y > a && y < b));
      const lane = free.reduce((best, y) => cost(y) < cost(best) ? y : best);
      lanes.push({ start, end, y: lane });
      const x1 = Math.min(...obstacles.map(n => n.x)) - 6;
      const x2 = Math.max(...obstacles.map(n => n.x + n.w)) + 6;
      const a = (start + x1) / 2, b = (end + x2) / 2;
      return [[start, y1], [a, y1], [a, lane], [x1, lane],
        [x1, lane], [x2, lane], [x2, lane], [b, lane], [b, y2], [end, y2]];
    }

    const pairs = new Set(regularEdges.map(e => JSON.stringify([e.from, e.to])));
    const edgesOut = routes.map(({ edge, reversed, left, right, leftY, rightY }) => {
      const paired = pairs.has(JSON.stringify([edge.to, edge.from]));
      const points = curve(left, right, leftY, rightY, paired ? (reversed ? 1 : -1) : 0);
      return { ...edge, reversed, points: reversed ? points.reverse() : points };
    });
    for (const edge of selfLoopEdges) {
      const { x, y, w } = positioned.get(edge.from);
      edgesOut.push({ ...edge, edge_kind: 'self_loop', reversed: true, points: [
        [x + w * 0.7, y], [x + w * 0.81, y - 36],
        [x + w * 0.19, y - 36], [x + w * 0.3, y],
      ] });
    }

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

  // Report data stays fixed while the reader changes filters and selection.
  const pathById = Object.fromEntries((MODEL.paths || []).map(p => [p.path_id, p]));
  const reportDefects = (MODEL.paths || []).flatMap(p =>
    (p.defects || []).map(d => ({ ...d, path_title: p.title }))
  );
  const allRounds = Array.isArray(MODEL.rounds) ? MODEL.rounds : [];
  const _defaultRoundFilter = !allRounds.some(r => r.step_results) && MODEL.stats && Number(MODEL.stats.rounds_refined || 0) > 0 ? 'refined' : 'all';
  const refinedRounds = allRounds.filter(r => r.refined);
  const _initVisibleRounds = _defaultRoundFilter === 'all' ? allRounds : refinedRounds;
  let _initMode = allRounds.length > 0 ? 'round' : 'exploration_path';
  let _initRoundId = _initVisibleRounds.length > 0
    ? _initVisibleRounds[0].round_id
    : (allRounds.length > 0 ? allRounds[0].round_id : null);
  try {
    const _params = new URLSearchParams(window.location.search || '');
    const _qMode = (_params.get('mode') || '').trim().toLowerCase();
    if (_qMode === 'path' || _qMode === 'exploration_path') _initMode = 'exploration_path';
    else if (_qMode === 'issues' || _qMode === 'all_issues') _initMode = 'all_issues';
    else if (_qMode === 'round' && allRounds.length > 0) _initMode = 'round';
    const _qRound = (_params.get('round') || '').trim();
    if (_qRound && allRounds.some(r => r.round_id === _qRound)) {
      _initRoundId = _qRound;
      _initMode = 'round';
    }
  } catch (_e) {}
  const _initRoundObj = allRounds.find(r => r.round_id === _initRoundId) || null;
  const _effectiveRoundFilter = (_initRoundObj && !_initRoundObj.refined) ? 'all' : _defaultRoundFilter;

  const state = {
    mode: _initMode,
    roundFilter: _effectiveRoundFilter,
    selectedRoundId: _initRoundId,
    mapMode: isDesktop() ? 'pip' : 'hidden',
    lastMapMode: null,
    reviewScrollTop: 0,
    selectedPathId: (_initRoundObj && _initRoundObj.primary_path_id)
      ? _initRoundObj.primary_path_id
      : ((MODEL.paths && MODEL.paths.length > 0) ? MODEL.paths[0].path_id : null),
    selectedIssueKey: null,
    compareModes: {},
    annStates: {},
    drawerOpen: false,
    stepsDrawerOpen: false,
    desktopPanelOpen: null,
    inspection: null,
    mapAtFit: true,
    mapFitScale: 1,
    mapTransform: { scale: 1, tx: 24, ty: 24 }
  };
  let mapAnimRaf = 0;
  let lightboxAnnScope = null;
  window.__annRegistry = {};

  function stepsIconSvg() {
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="4" cy="6" r="1" fill="currentColor"/><circle cx="4" cy="12" r="1" fill="currentColor"/><circle cx="4" cy="18" r="1" fill="currentColor"/></svg>';
  }

  function issueKeyOf(d) {
    return `${d.path_id}::${d.defect_id}`;
  }

  function filteredDefects() {
    const catFilter = document.getElementById('filter-category').value;
    const stFilter = document.getElementById('filter-status').value;
    const roundSelectEl = document.getElementById('filter-round');
    const roundFilterVal = roundSelectEl ? roundSelectEl.value : 'all';
    const pathFilter = document.getElementById('filter-path').value;
    const query = document.getElementById('filter-search').value.trim().toLowerCase();
    return reportDefects.filter(d => {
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
    return state.roundFilter === 'refined' ? refinedRounds : allRounds;
  }

  function formatDurationSec(sec) {
    const n = Number(sec);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n < 60) return `${Math.round(n)}s`;
    const mins = Math.floor(n / 60);
    const rem = Math.round(n % 60);
    return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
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
    }
  }

  function toggleAnnotationSource(scopeKey, source) {
    const key = String(scopeKey || '__default__');
    const st = getAnnState(key, true, true);
    if (source === 'diff') st.diff = !st.diff;
    else st.audit = !st.audit;
    syncAnnotationScope(key);
  }

  const infoModal = document.getElementById('info-modal');
  function openInfoModal() {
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
    }
  }
  function closeInfoModal() {
    if (!infoModal.classList.contains('hidden')) {
      infoModal.classList.add('hidden');
      syncOverlayScrollLock();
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
  const lightboxZoomIn = document.getElementById('lightbox-zoom-in');
  const lightboxZoomOut = document.getElementById('lightbox-zoom-out');
  const lightboxZoomReset = document.getElementById('lightbox-zoom-reset');

  const lightboxState = { scale: 1, tx: 0, ty: 0, baseW: 0, baseH: 0 };
  const lightboxContext = { pair: null, annotations: [], side: 'both', scopeKey: null };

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
      lightboxState.tx = Math.max(vw - scaledW - 24, Math.min(24, lightboxState.tx));
    }
    if (scaledH <= vh) {
      lightboxState.ty = (vh - scaledH) / 2;
    } else {
      lightboxState.ty = Math.max(vh - scaledH - 24, Math.min(24, lightboxState.ty));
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

  function fitLightboxImage() {
    if (!lightboxViewport || !lightboxStage || !lightboxImg) return;
    const vw = lightboxViewport.clientWidth || window.innerWidth;
    const vh = lightboxViewport.clientHeight || window.innerHeight;
    const pad = isDesktop() ? 32 : 16;
    const natW = lightboxImg.naturalWidth || 800;
    const natH = lightboxImg.naturalHeight || 600;
    const fitRatio = Math.min(Math.max(120, vw - pad * 2) / natW, Math.max(120, vh - pad * 2) / natH);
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
    let dragging = false;
    let moved = false;
    let startX = 0;
    let startY = 0;
    let origTx = 0;
    let origTy = 0;

    lightboxViewport.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      dragging = true;
      moved = false;
      startX = e.clientX;
      startY = e.clientY;
      origTx = lightboxState.tx;
      origTy = lightboxState.ty;
      try { lightboxViewport.setPointerCapture(e.pointerId); } catch (_err) {}
      lightboxViewport.classList.add('dragging');
    });
    lightboxViewport.addEventListener('pointermove', (e) => {
      if (!dragging) return;
      const dx = e.clientX - startX;
      const dy = e.clientY - startY;
      if (Math.hypot(dx, dy) >= 6) moved = true;
      if (lightboxState.scale > 1.01) {
        lightboxState.tx = origTx + dx;
        lightboxState.ty = origTy + dy;
        applyLightboxTransform();
      }
    });
    const endDrag = (e) => {
      if (!dragging) return;
      dragging = false;
      lightboxViewport.classList.remove('dragging');
      try { lightboxViewport.releasePointerCapture(e.pointerId); } catch (_err) {}
      if (!moved && e.target === lightboxViewport && lightboxState.scale <= 1.02) {
        closeZoom();
      }
    };
    lightboxViewport.addEventListener('pointerup', endDrag);
    lightboxViewport.addEventListener('pointercancel', endDrag);
    lightboxViewport.addEventListener('wheel', (e) => {
      e.preventDefault();
      const rect = lightboxViewport.getBoundingClientRect();
      zoomLightboxBy(e.deltaY < 0 ? 1.15 : 0.87, e.clientX - rect.left, e.clientY - rect.top);
    }, { passive: false });
  }

  function closeZoom() {
    if (!lightbox.classList.contains('hidden')) {
      lightbox.classList.add('hidden');
      document.body.classList.remove('lightbox-open');
      if (lightboxAnnLayer) lightboxAnnLayer.innerHTML = '';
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
    lightboxContext.side = nextSide;
    if (lightboxCaption) {
      lightboxCaption.textContent = nextSide === 'before' ? (pair.beforeLabel || 'Before') : (pair.afterLabel || 'After');
    }
    if (lightboxAnnLayer) {
      lightboxAnnLayer.innerHTML = renderAnnotationBoxesHtml(lightboxContext.annotations, nextSide, { isAfterVariant: nextSide === 'after' });
    }
    syncLightboxSideSwitch();
    if (lightboxImg) lightboxImg.src = nextSide === 'before' ? pair.beforeSrc : pair.afterSrc;
  }
  if (lightboxSideBeforeBtn) lightboxSideBeforeBtn.addEventListener('click', (e) => { e.stopPropagation(); switchLightboxSide('before'); });
  if (lightboxSideAfterBtn) lightboxSideAfterBtn.addEventListener('click', (e) => { e.stopPropagation(); switchLightboxSide('after'); });
  if (lightboxClose) lightboxClose.addEventListener('click', (e) => { e.stopPropagation(); closeZoom(); });
  if (lightboxFooterClose) lightboxFooterClose.addEventListener('click', (e) => { e.stopPropagation(); closeZoom(); });
  if (lightboxZoomIn) lightboxZoomIn.addEventListener('click', () => zoomLightboxBy(1.35));
  if (lightboxZoomOut) lightboxZoomOut.addEventListener('click', () => zoomLightboxBy(1 / 1.35));
  if (lightboxZoomReset) lightboxZoomReset.addEventListener('click', () => fitLightboxImage());
  if (lightboxAnnAuditBtn) {
    lightboxAnnAuditBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleAnnotationSource(lightboxAnnScope || '__lightbox__', 'audit');
    });
  }
  if (lightboxImg) {
    lightboxImg.addEventListener('load', () => {
      if (!lightbox.classList.contains('hidden') && lightboxState.scale <= 1.01) fitLightboxImage();
    });
  }
  function openZoom(src, annotations, side, caption, scopeKey, opts = {}) {
    if (!src) return;
    const list = Array.isArray(annotations) ? annotations : [];
    const targetSide = side || 'both';
    const hasAudit = list.some(a => (a.source || 'audit') === 'audit');
    const pair = (opts && opts.pair && opts.pair.beforeSrc && opts.pair.afterSrc) ? opts.pair : null;
    lightboxAnnScope = scopeKey || '__lightbox__';
    lightboxContext.pair = pair;
    lightboxContext.annotations = list;
    lightboxContext.side = targetSide;
    lightboxContext.scopeKey = lightboxAnnScope;
    getAnnState(lightboxAnnScope, hasAudit, false);
    if (lightboxCaption) lightboxCaption.textContent = caption || 'Image Preview';
    if (lightboxAnnLayer) {
      lightboxAnnLayer.innerHTML = renderAnnotationBoxesHtml(list, targetSide, { isAfterVariant: targetSide === 'after' });
    }
    if (lightboxAnnAuditBtn) lightboxAnnAuditBtn.classList.toggle('hidden', !hasAudit);
    syncLightboxSideSwitch();
    syncAnnotationScope(lightboxAnnScope);
    lightboxImg.src = src;
    lightbox.classList.remove('hidden');
    document.body.classList.add('lightbox-open');
    requestAnimationFrame(() => fitLightboxImage());
  }

  let lockedScrollY = 0;
  function syncOverlayScrollLock() {
    const infoVisible = Boolean(infoModal && !infoModal.classList.contains('hidden'));
    const mobileSheetOpen = isMobileLayout() && (state.drawerOpen || state.stepsDrawerOpen || infoVisible);
    const desktopOverlayOpen = isDesktop() && infoVisible;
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
        if (isDesktop()) return;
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
        if (isDesktop()) return;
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
    const anyOpen = state.drawerOpen || state.stepsDrawerOpen;
    document.getElementById('drawer-backdrop').classList.toggle('hidden', !anyOpen);
    syncOverlayScrollLock();
  }
  function openDrawer() {
    if (state.stepsDrawerOpen) closeStepsDrawer();
    if (!state.drawerOpen) {
      state.drawerOpen = true;
      document.getElementById('nav-drawer').classList.add('open');
      syncBackdrop();
    }
  }
  function closeDrawer() {
    if (state.drawerOpen) {
      state.drawerOpen = false;
      document.getElementById('nav-drawer').classList.remove('open');
      syncBackdrop();
    }
  }
  function openStepsDrawer() {
    if (state.drawerOpen) closeDrawer();
    if (!state.stepsDrawerOpen) {
      state.stepsDrawerOpen = true;
      document.getElementById('steps-drawer').classList.add('open');
      syncBackdrop();
    }
  }
  function closeStepsDrawer() {
    if (state.stepsDrawerOpen) {
      state.stepsDrawerOpen = false;
      document.getElementById('steps-drawer').classList.remove('open');
      syncBackdrop();
    }
  }
  const rightPanel = document.getElementById('steps-drawer');
  const panelToggle = document.getElementById('right-panel-toggle');
  function syncResponsiveStepsLayout() {
    const desktop = isDesktop();
    const docked = desktop && (state.desktopPanelOpen ?? window.innerWidth >= 1280);
    document.querySelector('.app-shell').classList.toggle('panel-collapsed', !docked);
    if (desktop && state.stepsDrawerOpen) closeStepsDrawer();
    panelToggle.setAttribute('aria-expanded', String(docked));
    panelToggle.title = docked ? 'Hide right panel' : 'Show right panel';
    panelToggle.setAttribute('aria-label', panelToggle.title);
    syncBackdrop();
  }
  panelToggle.addEventListener('click', () => {
    state.desktopPanelOpen = panelToggle.getAttribute('aria-expanded') !== 'true';
    syncResponsiveStepsLayout();
  });
  document.getElementById('drawer-backdrop').addEventListener('click', () => {
    closeDrawer();
    closeStepsDrawer();
  });
  document.getElementById('sheet-close-btn').addEventListener('click', () => closeDrawer());
  document.getElementById('steps-close-btn').addEventListener('click', closeStepsDrawer);

  document.addEventListener('keydown', (e) => {
    if (document.querySelector('dialog[open]')) return;
    if (e.key === 'Escape') {
      if (!lightbox.classList.contains('hidden')) closeZoom();
      else if (!infoModal.classList.contains('hidden')) closeInfoModal();
      else if (state.stepsDrawerOpen) closeStepsDrawer();
      else if (state.drawerOpen) closeDrawer();
      else if (state.mapMode !== 'hidden' && state.inspection) inspectMap(null);
      else if (state.mapMode === 'fullscreen') setMapMode('hidden');
      return;
    }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
      const tgt = e.target;
      if (tgt && tgt.closest && tgt.closest('input, textarea, select, video, [contenteditable="true"]')) return;
      if (!lightbox.classList.contains('hidden')) return;
      if (!infoModal.classList.contains('hidden')) return;
      if (state.mapMode === 'fullscreen' || tgt.closest?.('#map-view, #map-inspector')) return;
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
    syncAllWipeStages();
    if (isDesktop() && state.drawerOpen) closeDrawer();
    if (!isDesktop() && state.mapMode === 'pip') setMapMode('hidden');
    else if (state.mapMode !== 'hidden') {
      document.getElementById('review-view').classList.toggle('hidden', isDesktop() && state.mapMode === 'fullscreen');
      renderMapInspector();
    }
    document.body.classList.toggle('map-fullscreen-open', !isDesktop() && state.mapMode === 'fullscreen');
    if (!lightbox.classList.contains('hidden')) fitLightboxImage();
  });
  window.addEventListener('orientationchange', () => {
    syncResponsiveStepsLayout();
    syncAllWipeStages();
    if (!lightbox.classList.contains('hidden')) setTimeout(fitLightboxImage, 120);
  });

  function statusLabel(st) {
    if (st === 'passed') return 'Passed';
    if (st === 'failed') return 'Failed';
    if (st === 'superseded') return 'Replaced';
    if (st === 'verifying') return 'Verifying';
    if (st === 'pending') return 'Pending';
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
          <button id="info-btn" class="btn icon-btn" type="button" aria-label="Session info" title="Session info">${infoIconSvg()}</button>
          <button id="theme-toggle" class="btn icon-btn" type="button" aria-label="Toggle theme" title="Toggle theme"></button>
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
        <button id="mobile-theme-toggle" class="btn icon-btn" type="button" aria-label="Toggle theme"></button>
        <button id="mobile-steps-btn" class="btn icon-btn" type="button" aria-label="Exploration steps" title="Exploration steps">${stepsIconSvg()}</button>
      </div>
    `;

    document.getElementById('info-btn').addEventListener('click', openInfoModal);
    document.getElementById('mobile-info-btn').addEventListener('click', openInfoModal);
    document.getElementById('mobile-steps-btn').addEventListener('click', () => {
      if (state.stepsDrawerOpen) closeStepsDrawer();
      else openStepsDrawer();
    });
  }

  function buildEdgeSvgPath(points) {
    if (!points || points.length < 2) return '';
    const [start, ...rest] = points;
    const command = rest.length % 3 === 0 ? 'C' : 'L';
    return 'M ' + start.join(' ') + ' ' + command + ' ' + rest.map(p => p.join(' ')).join(' ');
  }

  function stopMapAnimations() {
    if (mapAnimRaf) {
      cancelAnimationFrame(mapAnimRaf);
      mapAnimRaf = 0;
    }
  }

  function clampMapScale(scale) {
    return Math.min(3, Math.max(Math.min(0.18, state.mapFitScale * 0.75), scale));
  }

  function clampMapTransform(scale, tx, ty) {
    const vw = mapViewport.clientWidth;
    const vh = visibleMapHeight();
    const s = clampMapScale(scale);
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
    const { scale, tx, ty } = state.mapTransform;
    mapSvg.setAttribute('transform', `translate(${tx} ${ty}) scale(${scale})`);
    mapSvg.style.setProperty('--map-hit', `${(isDesktop() ? 16 : 26) / scale}px`);
    mapSvg.style.setProperty('--map-stroke', `${Math.max(1.4, 0.85 / scale)}px`);
    mapViewport.style.backgroundPosition = `${Math.round(tx)}px ${Math.round(ty)}px`;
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
    const vp = mapViewport;
    if (!vp.clientWidth || !vp.clientHeight) return null;
    const gw = layout.width || 600;
    const gh = layout.height || 300;
    const pad = state.mapMode === 'pip' ? 16 : 28;
    const availW = Math.max(64, vp.clientWidth - pad);
    const availH = Math.max(64, visibleMapHeight() - pad);
    const scale = Math.min(1.18, availW / gw, availH / gh);
    state.mapFitScale = scale;
    const tx = (vp.clientWidth - gw * scale) / 2;
    const ty = (availH + pad - gh * scale) / 2;
    return { scale, tx, ty };
  }

  function fitMapToViewport(opts = {}) {
    const target = computeMapFitTransform();
    if (!target) return;
    state.mapAtFit = true;
    if (opts && opts.animated) {
      animateMapTransformTo(target, 250);
    } else {
      stopMapAnimations();
      state.mapTransform = target;
      applyMapTransform();
    }
  }

  function zoomMapBy(factor, anchorX, anchorY) {
    const vp = mapViewport;
    stopMapAnimations();
    state.mapAtFit = false;
    const cx = typeof anchorX === 'number' ? anchorX : vp.clientWidth / 2;
    const cy = typeof anchorY === 'number' ? anchorY : visibleMapHeight() / 2;
    const oldScale = state.mapTransform.scale;
    const nextScale = clampMapScale(oldScale * factor);
    const ratio = nextScale / oldScale;
    state.mapTransform = clampMapTransform(
      nextScale,
      cx - (cx - state.mapTransform.tx) * ratio,
      cy - (cy - state.mapTransform.ty) * ratio
    );
    applyMapTransform();
  }

  const mapViewport = document.getElementById('map-viewport');
  const mapSvg = document.getElementById('map-stage-transform');
  const inspector = document.getElementById('map-inspector');
  const summary = document.getElementById('inspector-summary');
  const layout = MODEL.graph_layout || { nodes: [], edges: [], width: 640, height: 280 };
  const screens = new Map((MODEL.screens || []).map(s => [s.screen_id, s]));
  const nodes = new Map(layout.nodes.map(n => [n.screen_id, n]));
  const titleOf = id => nodes.get(id)?.title || id;
  const routeOf = edge => `${titleOf(edge.from)} → ${titleOf(edge.to)}`;
  function mapPathTitle(path, edge) {
    if (!path) return edge.action;
    const title = path.title || edge.action;
    // Variants such as launches in dark and light mode often share a title.
    if (!edge.path_ids.some(id => id !== path.path_id && pathById[id]?.title === path.title)) return title;
    const { appearance, dataset_id, reduce_motion } = path.conditions || {};
    const variant = [appearance, dataset_id, reduce_motion ? 'reduced motion' : ''].filter(Boolean).join(' · ');
    return title + ' · ' + (variant || path.path_id).replaceAll('_', ' ');
  }
  const mapSearch = document.getElementById('map-search');
  const mapResults = document.getElementById('map-results');

  function visibleMapHeight() {
    const reserved = isMobileLayout() && !inspector.hidden ? rightPanel.offsetHeight : 0;
    return Math.max(64, mapViewport.clientHeight - reserved);
  }

  function keepInspectionVisible() {
    if (state.mapMode === 'hidden' || !mapViewport.clientWidth) return;
    if (state.mapAtFit) {
      fitMapToViewport();
      return;
    }
    // Reveal just the obscured portion. Preserve the user's zoom and pan
    // when the object is already visible beside the panel or above the sheet.
    const picked = mapSvg.querySelector('[aria-pressed="true"]');
    if (!picked) return;
    const box = picked.getBoundingClientRect();
    const rect = mapViewport.getBoundingClientRect();
    const shift = (lo, hi, size) => {
      if (hi - lo > size - 24) return lo > size || hi < 0 ? (size - lo - hi) / 2 : 0;
      return Math.max(0, 12 - lo) + Math.min(0, size - 12 - hi);
    };
    const dx = shift(box.left - rect.left, box.right - rect.left, rect.width);
    const dy = shift(box.top - rect.top, box.bottom - rect.top, visibleMapHeight());
    if (dx || dy) {
      const { scale, tx, ty } = state.mapTransform;
      state.mapTransform = clampMapTransform(scale, tx + dx, ty + dy);
      applyMapTransform();
    }
  }

  function renderMapInspector() {
    const { node, edge, pathId } = state.inspection || {};
    const active = state.mapMode !== 'hidden' && Boolean(state.inspection);
    const inspecting = active || (state.mapMode === 'fullscreen' && isDesktop());
    rightPanel.classList.toggle('inspecting', inspecting);
    rightPanel.setAttribute('aria-label', inspecting ? 'Map inspector' : 'Exploration Steps');
    inspector.hidden = !inspecting;
    if (!inspecting) return;
    if (node) {
      const image = screens.get(node.screen_id)?.entrance_frame_rel;
      const missing = node.screen_id === '__ar_virtual_entry__'
        ? 'Entry represents the start of each launch.' : 'No entrance screenshot was recorded for this scene.';
      summary.innerHTML = `
        <div class="micro-label">Scene entrance</div>
        <h3>${esc(titleOf(node.screen_id))}</h3>
        ${image ? `<img class="scene-entrance" src="${esc(image)}" alt="${esc(titleOf(node.screen_id))} entrance" />`
                : `<p class="muted">${missing}</p>`}`;
    } else if (edge) {
      const ids = edge.path_ids || [];
      const path = pathById[pathId];
      summary.innerHTML = `
        <div class="inspector-row">
          <span class="micro-label">Path</span>
          ${ids.length > 1 ? `<div class="path-cycle">
            <button type="button" class="btn" aria-label="Previous path" data-cycle="-1">‹</button>
            <span>${ids.indexOf(pathId) + 1} of ${ids.length}</span>
            <button type="button" class="btn" aria-label="Next path" data-cycle="1">›</button>
          </div>` : ''}
        </div>
        <h3>${esc(routeOf(edge))}</h3>
        <p class="inspector-action">${esc(mapPathTitle(path, edge))}</p>
        ${path ? '<button type="button" class="btn btn-ink" id="open-inspected-path">Open Path &rarr;</button>' : ''}`;
    } else {
      summary.innerHTML = '<div class="micro-label">Inspector</div><p class="muted">Select a scene or arrow to inspect it.</p>';
    }
  }

  // Map selection is independent of the round, issue or path under review.
  function inspectMap(item, preferredPath) {
    if (item?.path_ids && !item.screen_id) {
      const ids = item.path_ids;
      const current = preferredPath || state.selectedPathId;
      state.inspection = { edge: item, pathId: ids.includes(current) ? current : ids[0] };
    } else {
      state.inspection = item ? { node: item } : null;
    }
    if (item && isDesktop() && panelToggle.getAttribute('aria-expanded') !== 'true') {
      state.desktopPanelOpen = true;
      syncResponsiveStepsLayout();
    }
    document.getElementById('map-mobile-legend-popover').classList.add('hidden');
    renderMapInspector();
    highlightMap();
    keepInspectionVisible();
  }

  summary.addEventListener('click', event => {
    const { edge, pathId } = state.inspection || {};
    if (!edge) return;
    const button = event.target.closest('button');
    if (!button) return;
    if (button.dataset.cycle) {
      const ids = edge.path_ids;
      const i = (ids.indexOf(pathId) + Number(button.dataset.cycle) + ids.length) % ids.length;
      inspectMap(edge, ids[i]);
      summary.querySelector(`[data-cycle="${button.dataset.cycle}"]`).focus({ preventScroll: true });
    } else if (button.id === 'open-inspected-path') {
      openReviewPath(pathId);
    }
  });

  function openReviewPath(pathId) {
    if (!pathById[pathId]) return;
    state.selectedPathId = pathId;
    state.mode = 'exploration_path';
    setMapMode('hidden');
    closeDrawer();
    renderApp();
    scrollReviewToTop();
    scrollActiveSidebarItemIntoView();
  }

  function highlightMap() {
    const { node, edge } = state.inspection || {};
    const activeNodes = new Set();
    if (node) activeNodes.add(node.screen_id);
    if (edge) {
      activeNodes.add(edge.from);
      activeNodes.add(edge.to);
    }
    mapSvg.querySelectorAll('.map-edge').forEach(mark => {
      const link = layout.edges[mark.dataset.edge];
      const selected = link === edge;
      const current = !state.inspection && link.path_ids?.includes(state.selectedPathId);
      if (current) {
        activeNodes.add(link.from);
        activeNodes.add(link.to);
      }
      mark.classList.toggle('active', selected || current);
      mark.classList.toggle('dimmed', !!state.inspection && !selected &&
        !(node && (link.from === node.screen_id || link.to === node.screen_id)));
      mark.setAttribute('aria-pressed', String(selected));
      const marker = selected || current ? 'active' : link.reversed ? 'return' : 'forward';
      mark.querySelector('.map-edge-line').setAttribute('marker-end', `url(#map-arrow-${marker})`);
    });
    mapSvg.querySelectorAll('.map-node').forEach(mark => {
      const id = mark.dataset.screen;
      mark.classList.toggle('active', activeNodes.has(id));
      mark.setAttribute('aria-pressed', String(id === node?.screen_id));
    });
  }

  function renderExplorationMap() {
    if (!mapSvg.childElementCount) {
      const arrows = [['forward', 'ink-tertiary'], ['return', 'return-edge'], ['active', 'route']];
      const defs = arrows.map(([name, token]) =>
        `<marker id="map-arrow-${name}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--${token})"/>
        </marker>`).join('');
      const edges = layout.edges.map((edge, index) => {
        const d = buildEdgeSvgPath(edge.points);
        const kind = edge.edge_kind || 'transition';
        return `<g class="map-edge map-edge-${esc(kind)}${edge.reversed ? ' reverse' : ''}" data-edge="${index}"
                   data-edge-kind="${esc(kind)}" role="button" tabindex="0" aria-label="${esc(routeOf(edge))}">
          <path class="map-edge-hit" d="${esc(d)}" />
          <path class="map-edge-line" d="${esc(d)}" />
        </g>`;
      });
      const cards = layout.nodes.map(n => {
        const root = n.is_root || n.screen_id === MODEL.root_screen;
        const title = titleOf(n.screen_id);
        const short = title.length > 22 ? title.slice(0, 21) + '…' : title;
        const count = n.path_ids?.length || 0;
        const issues = n.defect_count || 0;
        const fixed = n.fixed_count || 0;
        const result = !issues ? 'No issues' : fixed === issues ? `${fixed} fixed` : `${fixed}/${issues} fixed`;
        return `<g class="map-node${root ? ' map-node-root' : ''}" data-screen="${esc(n.screen_id)}"
                   transform="translate(${n.x} ${n.y})" tabindex="0" role="button" aria-label="${esc(title)}">
          <rect width="${n.w}" height="${n.h}" rx="8"/>
          ${root ? '<text x="12" y="13" class="map-root-badge">ROOT</text>' : ''}
          <text x="12" y="${root ? 30 : 24}" class="map-title">${esc(short)}</text>
          <text x="12" y="${root ? 46 : 42}" class="map-subtitle">${result} · ${count} ${count === 1 ? 'path' : 'paths'}</text>
        </g>`;
      });
      mapSvg.innerHTML = `<defs>${defs}</defs>` + edges.join('') + cards.join('');
    }
    highlightMap();
  }

  function wireMapSearch() {
    const index = layout.nodes.map(node => ({ item: node, title: titleOf(node.screen_id), label: 'Scene' }));
    const firstLink = new Map();
    for (const edge of layout.edges) {
      for (const id of edge.path_ids || []) if (!firstLink.has(id)) firstLink.set(id, edge);
    }
    for (const path of MODEL.paths || []) {
      const item = firstLink.get(path.path_id);
      if (item) index.push({ item, pathId: path.path_id, title: mapPathTitle(path, item), label: routeOf(item) });
    }
    function match() {
      const q = mapSearch.value.trim().toLowerCase();
      mapResults.classList.toggle('hidden', !q);
      mapResults.replaceChildren();
      if (!q) return;
      for (const result of index) {
        if (![result.title, result.pathId, result.item.screen_id, result.label].join(' ').toLowerCase().includes(q)) continue;
        const button = document.createElement('button');
        button.type = 'button';
        button.innerHTML = `<span class="micro-label">${esc(result.label)}</span>${esc(result.title)}`;
        button.addEventListener('click', () => {
          mapSearch.value = '';
          match();
          inspectMap(result.item, result.pathId);
          mapSvg.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
        });
        mapResults.append(button);
      }
      if (!mapResults.childElementCount) mapResults.innerHTML = '<div class="muted">No matches</div>';
    }
    mapSearch.addEventListener('input', match);
    mapSearch.addEventListener('focus', match);
    mapSearch.addEventListener('keydown', e => {
      if (e.key === 'Enter') mapResults.querySelector('button')?.click();
      if (e.key === 'Escape') {
        e.stopPropagation();
        mapSearch.value = '';
        match();
      }
    });
    document.addEventListener('pointerdown', e => {
      if (!e.target.closest('.map-search')) mapResults.classList.add('hidden');
    });
  }

  // Wide invisible strokes keep thin links selectable even in the miniature.
  // At a crossing, prefer the curve closest to the pointer in screen space.
  function mapTarget(event) {
    const card = event.target.closest('.map-node');
    if (card) return nodes.get(card.dataset.screen);
    const edge = event.target.closest('.map-edge');
    if (edge && event.detail === 0) return layout.edges[edge.dataset.edge];
    const hits = document.elementsFromPoint(event.clientX, event.clientY)
      .filter(el => el.classList.contains('map-edge-hit'));
    if (!hits.length) return null;
    if (hits.length > 1) {
      const distance = path => {
        const matrix = path.getScreenCTM();
        const len = path.getTotalLength();
        const samples = Math.max(1, Math.ceil(len * matrix.a / 2));
        let best = Infinity;
        for (let i = 0; i <= samples; i++) {
          const p = path.getPointAtLength(len * i / samples).matrixTransform(matrix);
          best = Math.min(best, Math.hypot(p.x - event.clientX, p.y - event.clientY));
        }
        return best;
      };
      const distances = new Map(hits.map(path => [path, distance(path)]));
      hits.sort((a, b) => distances.get(a) - distances.get(b));
    }
    return layout.edges[hits[0].parentNode.dataset.edge];
  }

  function panMap(dx, dy) {
    stopMapAnimations();
    state.mapAtFit = false;
    const { scale, tx, ty } = state.mapTransform;
    state.mapTransform = clampMapTransform(scale, tx + dx, ty + dy);
    applyMapTransform();
  }

  function wireMapViewport() {
    const vp = mapViewport;
    const fingers = new Map();
    let moved = false;
    const excluded = e => e.target.closest('#map-mobile-legend-popover');
    vp.addEventListener('wheel', e => {
      if (excluded(e)) return;
      e.preventDefault();
      const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? vp.clientHeight : 1;
      if (e.shiftKey || e.ctrlKey) {
        // Some browsers remap a shifted vertical wheel onto the X axis.
        const delta = Math.abs(e.deltaY) >= Math.abs(e.deltaX) ? e.deltaY : e.deltaX;
        const rect = vp.getBoundingClientRect();
        zoomMapBy(Math.exp(-delta * unit * (e.ctrlKey ? 0.01 : 0.004)),
          e.clientX - rect.left, e.clientY - rect.top);
      } else {
        panMap(-e.deltaX * unit, -e.deltaY * unit);
      }
    }, { passive: false });
    vp.addEventListener('pointerdown', e => {
      if (excluded(e) || e.button !== 0) return;
      if (fingers.size === 0) moved = false;
      fingers.set(e.pointerId, e);
      if (fingers.size > 1) moved = true;
    });
    vp.addEventListener('pointermove', e => {
      const prev = fingers.get(e.pointerId);
      if (!prev) return;
      const dx = e.clientX - prev.clientX;
      const dy = e.clientY - prev.clientY;
      if (!moved && Math.hypot(dx, dy) < 5) return;
      moved = true;
      vp.setPointerCapture(e.pointerId);
      vp.classList.add('dragging');
      fingers.set(e.pointerId, e);
      if (fingers.size === 1) {
        panMap(dx, dy);
      } else if (fingers.size === 2) {
        const other = [...fingers.values()].find(p => p.pointerId !== e.pointerId);
        const distance = p => Math.max(1, Math.hypot(p.clientX - other.clientX, p.clientY - other.clientY));
        const rect = vp.getBoundingClientRect();
        zoomMapBy(distance(e) / distance(prev), (prev.clientX + other.clientX) / 2 - rect.left,
          (prev.clientY + other.clientY) / 2 - rect.top);
        panMap(dx / 2, dy / 2);
      }
    });
    function release(e) {
      fingers.delete(e.pointerId);
      if (!fingers.size) vp.classList.remove('dragging');
    }
    window.addEventListener('pointerup', release);
    window.addEventListener('pointercancel', release);
    vp.addEventListener('click', e => {
      if (moved || excluded(e)) return;
      inspectMap(mapTarget(e));
    });
    vp.addEventListener('dblclick', e => {
      if (moved || excluded(e) || e.target.closest('.map-node, .map-edge')) return;
      const rect = vp.getBoundingClientRect();
      if (state.mapTransform.scale > state.mapFitScale * 1.5) fitMapToViewport({ animated: true });
      else zoomMapBy(2, e.clientX - rect.left, e.clientY - rect.top);
    });
    mapSvg.addEventListener('keydown', e => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      e.preventDefault();
      const mark = e.target.dataset;
      inspectMap(mark.screen ? nodes.get(mark.screen) : layout.edges[mark.edge]);
    });

    document.getElementById('inspector-dismiss').addEventListener('click', () => inspectMap(null));
    const grip = document.getElementById('inspector-grip');
    let startY;
    grip.addEventListener('pointerdown', e => {
      startY = e.clientY;
      grip.setPointerCapture(e.pointerId);
    });
    grip.addEventListener('pointerup', e => {
      if (e.clientY > startY + 40) inspectMap(null);
    });
    const observer = new ResizeObserver(() => {
      if (state.mapAtFit || state.inspection) keepInspectionVisible();
    });
    observer.observe(vp);
    observer.observe(inspector);
  }

  function setMapMode(mode) {
    if (mode === 'pip' && !isDesktop()) mode = 'hidden';
    if (mode !== 'hidden' && mode !== state.lastMapMode) {
      state.mapAtFit = true;
      state.lastMapMode = mode;
    }
    const stage = document.getElementById('stage-pane');
    const wasFull = state.mapMode === 'fullscreen';
    const full = mode === 'fullscreen';
    if (isDesktop() && full && !wasFull) state.reviewScrollTop = stage.scrollTop;
    state.mapMode = mode;
    const visible = mode !== 'hidden';
    if (full) {
      closeDrawer();
      closeStepsDrawer();
    }
    stopMapAnimations();
    const view = document.getElementById('map-view');
    view.classList.remove('hidden', 'pip', 'fullscreen');
    view.classList.add(mode);
    document.querySelector('.app-shell').classList.toggle('has-pip', mode === 'pip');
    document.getElementById('review-view').classList.toggle('hidden', isDesktop() && full);
    if (isDesktop() && wasFull && !full) stage.scrollTop = state.reviewScrollTop;
    document.getElementById('nav-map-btn').classList.toggle('active', visible);
    document.getElementById('nav-map-btn').setAttribute('aria-pressed', String(visible));
    document.getElementById('nav-map-count').textContent = full ? 'Full' : visible ? 'PiP' : `${MODEL.stats.screens_total} screens`;
    document.getElementById('dock-review-controls').classList.toggle('hidden', full);
    document.getElementById('dock-map-controls').classList.toggle('hidden', !full);
    document.getElementById('map-mobile-legend-popover').classList.add('hidden');
    document.body.classList.toggle('map-fullscreen-open', !isDesktop() && full);
    mapResults.classList.add('hidden');
    renderMapInspector();
    if (visible) {
      renderExplorationMap();
      keepInspectionVisible();
    }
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

  function renderSingleEntranceHtml(key, imgRel) {
    return `
      <div class="entrance-single-wrap">
        <div class="media-img-wrap">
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
      const fallbackText = String((d.after && d.after.note) || (d.before && d.before.note) || '').trim()
        || 'Visual issue resolved and verified in the updated capture.';
      narrativeHtml = `
        <div class="what-changed-block">
          <div class="micro-label">What Changed</div>
          <ul class="what-changed-list"><li>${esc(fallbackText)}</li></ul>
        </div>
      `;
    } else {
      const observed = String((d.before && d.before.note) || '').trim() || 'Visual issue observed prior to fix.';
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
            <h3>${esc(String(d.title || '').trim())}</h3>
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
        state.inspection = null;
        if (state.mapMode === 'fullscreen') setMapMode('hidden');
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
        state.inspection = null;
        if (state.mapMode === 'fullscreen') setMapMode('hidden');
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
    function nextItem(items, selected, keyOf) {
      if (!items.length) return null;
      const index = items.findIndex(item => keyOf(item) === selected);
      const next = Math.max(0, Math.min(items.length - 1, Math.max(0, index) + delta));
      return next === index ? null : items[next];
    }

    if (state.mode === 'round') {
      const round = nextItem(visibleRounds(), state.selectedRoundId, r => r.round_id);
      if (!round) return;
      state.selectedRoundId = round.round_id;
      if (round.primary_path_id) state.selectedPathId = round.primary_path_id;
    } else if (state.mode === 'exploration_path') {
      const path = nextItem(MODEL.paths || [], state.selectedPathId, p => p.path_id);
      if (!path) return;
      state.selectedPathId = path.path_id;
    } else {
      const issue = nextItem(filteredDefects(), state.selectedIssueKey, issueKeyOf);
      if (!issue) return;
      state.selectedIssueKey = issueKeyOf(issue);
    }
    state.inspection = null;
    if (state.mapMode === 'fullscreen') setMapMode('hidden');
    renderApp();
    scrollActiveSidebarItemIntoView();
    scrollReviewToTop();
  }

  function showReviewSelection() {
    state.inspection = null;
    if (state.mapMode === 'fullscreen') setMapMode('hidden');
    renderApp();
    scrollReviewToTop();
  }

  function bindSidebarSelection(id, attribute, select) {
    const list = document.getElementById(id);
    if (!list) return;
    list.addEventListener('click', event => {
      const button = event.target.closest('[' + attribute + ']');
      if (!button || !list.contains(button)) return;
      select(button.getAttribute(attribute));
      closeDrawer();
      showReviewSelection();
    });
  }

  function renderSidebarLists(issues = filteredDefects()) {
    const chipRefined = document.getElementById('round-filter-refined');
    const chipAll = document.getElementById('round-filter-all');
    if (chipRefined) {
      chipRefined.textContent = `Refined (${refinedRounds.length})`;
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
        roundEl.innerHTML = roundsVis.map(r => {
          const isAct = r.round_id === state.selectedRoundId;
          const pObj = r.primary_path_id ? pathById[r.primary_path_id] : null;
          const pathSubtitle = r.step_results ? roundScope(r) : (pObj ? pObj.title : (r.path_ids?.join(', ') || 'Audit pass'));
          const metaParts = [];
          if (r.wave != null) metaParts.push(`Wave ${r.wave}`);
          if (r.defects_total > 0) metaParts.push(`${r.defects_fixed}/${r.defects_total} fixed`);
          else metaParts.push(r.status === 'passed' ? 'Clean pass' : statusLabel(r.status));
          const durTxt = formatDurationSec(r.duration_sec);
          if (durTxt) metaParts.push(durTxt);
          const dotStatus = !r.step_results && r.defects_total > 0 ? (r.defects_fixed === r.defects_total ? 'passed' : 'in_progress') : r.status;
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
            <div class="path-item-meta">${esc(p.priority)} &middot; ${fixedCnt}/${totalCnt} fixed &middot; ${stepCount(p)}</div>
          </button>
        `;
      }).join('');
    }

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
    }
  }

  function activeStepsContext(issues) {
    const paths = MODEL.paths || [];
    if (state.mode === 'round') {
      const roundsVis = visibleRounds();
      const activeRound = roundsVis.find(r => r.round_id === state.selectedRoundId) || roundsVis[0] || null;
      if (!activeRound) return { path: null, highlightStep: null, highlightSteps: new Set(), fromIssuesMode: false };
      if (activeRound.step_results) return { round: activeRound };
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
    const matches = issues || filteredDefects();
    const activeDefect = matches.find(d => issueKeyOf(d) === state.selectedIssueKey) || matches[0] || null;
    if (!activeDefect) return { path: null, highlightStep: null, highlightSteps: new Set(), fromIssuesMode: true };
    const parentPath = paths.find(item => item.path_id === activeDefect.path_id) || null;
    const hi = activeDefect.step_index != null ? Number(activeDefect.step_index) : null;
    return { path: parentPath, highlightStep: hi, highlightSteps: hi !== null ? new Set([hi]) : new Set(), fromIssuesMode: true };
  }

  function stepCount(path) {
    const n = path.steps?.length || 0;
    return n === 1 ? '1 step' : n + ' steps';
  }

  function roundScope(round) {
    const paths = round.path_ids.length;
    return `${paths} path${paths === 1 ? '' : 's'} · ${round.step_count} step${round.step_count === 1 ? '' : 's'}`;
  }

  function renderRoundSteps(body, round) {
    const issues = new Set(round.defect_keys);
    const list = document.createDocumentFragment();
    for (const snapshot of round.journeys) {
      const id = snapshot.path_id;
      const path = { defects: [], ...pathById[id], ...snapshot };
      const group = document.createElement('details');
      group.className = 'round-path';
      const passed = path.steps.filter(step => round.step_results[id + ':' + step.step_index]?.status === 'passed').length;
      group.innerHTML = `<summary>${esc(path.title)}<span>${passed}/${stepCount(path)} passed</span></summary>`;
      const fill = () => {
        if (!group.open || group.querySelector('ol')) return;
        const highlightSteps = new Set(path.defects.filter(d => issues.has(issueKeyOf(d))).map(d => d.step_index));
        const counts = [
          (snapshot.implementation_iterations || 0) + (snapshot.implementation_iterations === 1 ? ' implementation pass' : ' implementation passes'),
          (snapshot.evaluation_iterations || 0) + (snapshot.evaluation_iterations === 1 ? ' evaluation' : ' evaluations'),
          (snapshot.verified_iterations || 0) + ' verified'
        ];
        group.insertAdjacentHTML('beforeend', '<div class="step-card-sub">' + esc(counts.join(' · ')) +
          '</div>' + stepsList(path, { highlightSteps, round }));
      };
      group.addEventListener('toggle', fill);
      if (id === round.primary_path_id) {
        group.open = true;
        fill();
      }
      list.appendChild(group);
    }
    body.replaceChildren(list);
  }

  function renderStepsPanel(ctx) {
    const subEl = document.getElementById('steps-panel-subtitle');
    const bodyEl = document.getElementById('steps-panel-body');
    if (!bodyEl) return;
    if (ctx.round) {
      if (subEl) subEl.textContent = roundScope(ctx.round);
      renderRoundSteps(bodyEl, ctx.round);
      return;
    }
    const p = ctx.path;
    if (subEl) {
      if (!p) subEl.textContent = 'No active path';
      else if (ctx.fromIssuesMode) subEl.textContent = `Path: ${p.title}`;
      else {
        subEl.textContent = `${stepCount(p)} · Entry: ${p.entry_screen || MODEL.root_screen || 'root'}`;
      }
    }
    if (!p || !(p.steps || []).length) {
      bodyEl.innerHTML = '<div class="muted">No exploration steps recorded.</div>';
      return;
    }
    bodyEl.innerHTML = stepsList(p, ctx);
  }

  function stepsList(p, ctx) {
    const listHtml = p.steps.map((st, idx) => {
      const stepNum = st.step_index != null ? Number(st.step_index) : (idx + 1);
      const result = ctx.round?.step_results[p.path_id + ':' + stepNum];
      const attempts = result?.attempts > 1 ? ` · ${result.attempts} attempts` : '';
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
          ${ctx.round ? `<div class="step-card-sub">${esc(statusLabel(result?.status || 'pending'))}${attempts}</div>` : ''}
          ${routeParts.length ? `<div class="step-card-sub mono">${esc(routeParts.join(' -> '))}</div>` : ''}
          ${st.accessibility_target ? `<div class="step-card-sub mono">${esc(st.accessibility_target)}</div>` : ''}
          ${st.expected_outcome ? `<div class="step-card-sub">${esc(st.expected_outcome)}</div>` : ''}
        </li>
      `;
    }).join('');
    return `<ol class="steps-panel-list">${listHtml}</ol>`;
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
      </div>
    `;
    document.getElementById('top-prev-btn').addEventListener('click', () => stepNavigation(-1));
    document.getElementById('top-next-btn').addEventListener('click', () => stepNavigation(1));

    const dockPrev = document.getElementById('dock-prev');
    const dockNext = document.getElementById('dock-next');
    const dockText = document.getElementById('dock-picker-text');
    dockPrev.disabled = !canPrev;
    dockNext.disabled = !canNext;
    dockText.textContent = total > 0 ? `${idx + 1}/${total} · ${label}` : label;
  }

  function renderEntranceOverview(p) {
    const before = p?.baseline?.frame_rel;
    const after = p?.final?.frame_rel;
    if (!before && !after) return '';
    const key = `overview-${p.path_id}`;
    const media = p.entrance_changed && before && after
      ? renderImageComparisonHtml(
          key, before, after, 'Entrance Before (Baseline)', 'Entrance After (Final)',
          p.entrance_annotations || [], p.baseline.frame_size, p.final.frame_size
        )
      : renderSingleEntranceHtml(key, after || before);
    return `
      <div>
        <div class="section-heading">Entrance Overview</div>
        ${media}
      </div>
    `;
  }

  function renderReviewStage(issues) {
    if (!issues && state.mode === 'all_issues') issues = filteredDefects();
    renderReviewContent(issues);
    const steps = activeStepsContext(issues);
    renderStepsPanel(steps);
    renderMapInspector();
  }

  function renderReviewContent(issues) {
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
        return;
      }
      let curIdx = roundsVis.findIndex(r => r.round_id === state.selectedRoundId);
      if (curIdx < 0) {
        curIdx = 0;
        state.selectedRoundId = roundsVis[0].round_id;
      }
      const r = roundsVis[curIdx];
      const paths = MODEL.paths || [];
      const p = !r.step_results && r.primary_path_id ? paths.find(item => item.path_id === r.primary_path_id) : null;
      if (p) state.selectedPathId = p.path_id;
      const topLabel = r.step_results ? `${r.label} · ${roundScope(r)}` : (p ? `${r.label} · ${p.title}` : r.label);
      renderStageTopbarAndDock(curIdx, roundsVis.length, topLabel);

      const keySet = new Set(r.defect_keys || []);
      const roundDefects = reportDefects.filter(d => keySet.has(issueKeyOf(d)) || d.round_id === r.round_id);
      const multiPathRound = (r.path_ids || []).length > 1;
      const defectsHtml = roundDefects.length > 0
        ? roundDefects.map(d => renderDefectCardHtml(d, multiPathRound, false)).join('')
        : r.status !== 'passed' ? '<div class="muted">Verification is incomplete.</div>'
        : `<div class="round-clean-pass"><strong>Clean Audit Pass</strong> &mdash; No visual or interaction defects required fixes in ${esc(r.label)}${p ? ` on ${esc(p.title)}` : ''}.</div>`;

      const durTxt = formatDurationSec(r.duration_sec);
      const commitShort = r.commit ? String(r.commit).slice(0, 7) : '';
      const dotCls = !r.step_results && roundDefects.length > 0
        ? (r.defects_fixed === roundDefects.length ? 'passed' : 'in_progress')
        : r.status;

      contentEl.innerHTML = `
        <div class="detail-panel">
          <div class="path-detail-header">
            <h2>${esc(r.step_results ? topLabel : (p ? `${r.label}: ${p.title}` : r.label))}</h2>
            <div class="meta-row">
              <span class="status-pill"><span class="status-dot ${esc(dotCls)}"></span>${esc(statusLabel(r.status))}</span>
              ${r.wave != null ? `<span class="meta-sep">&middot;</span><span>Wave ${esc(r.wave)}</span>` : ''}
              ${commitShort ? `<span class="meta-sep">&middot;</span><span class="mono">commit ${esc(commitShort)}</span>` : ''}
              ${durTxt ? `<span class="meta-sep">&middot;</span><span>${esc(durTxt)}</span>` : ''}
              ${p ? `<span class="meta-sep">&middot;</span><span>${esc(p.priority)}</span><span class="meta-sep">&middot;</span><span class="mono">${esc(p.path_id)}</span><span class="meta-sep">&middot;</span><span>Entry: <span class="mono">${esc(p.entry_screen || MODEL.root_screen || 'root')}</span></span>` : ''}
              ${(p && p.focus_screen && p.focus_screen !== p.entry_screen) ? `<span class="meta-sep">&middot;</span><span>Scene: <span class="mono">${esc(p.focus_screen)}</span></span>` : ''}
            </div>
          </div>

          ${(r.builds || []).map(b => `<div class="meta-row"><strong>Build ${esc(b.id)}</strong>
            <span>${esc(statusLabel(b.status))} · ${b.passed}/${b.total} paths passed · ${b.failed} failed</span></div>`).join('')}
          ${p ? renderEntranceOverview(p) : ''}

          <div>
            <div class="section-heading">Issues (${roundDefects.length})</div>
            <div class="issues-list">${defectsHtml}</div>
          </div>
        </div>
      `;
      wireInteractiveControls(contentEl);
    } else if (state.mode === 'exploration_path') {
      const paths = MODEL.paths || [];
      const curIdx = paths.findIndex(p => p.path_id === state.selectedPathId);
      const p = curIdx >= 0 ? paths[curIdx] : paths[0];
      if (!p) {
        renderStageTopbarAndDock(0, 0, 'No Exploration Paths');
        contentEl.innerHTML = '<div class="empty-state">No exploration paths recorded yet.</div>';
        return;
      }
      state.selectedPathId = p.path_id;
      renderStageTopbarAndDock(Math.max(0, curIdx), paths.length, p.title);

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
            </div>
          </div>

          ${renderEntranceOverview(p)}

          <div>
            <div class="section-heading">Issues (${(p.defects || []).length})</div>
            <div class="issues-list">${defectsHtml}</div>
          </div>
        </div>
      `;
      wireInteractiveControls(contentEl);
    } else {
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
    }
  }

  const modeTabs = [
    ['round', 'round'], ['path', 'exploration_path'], ['issues', 'all_issues']
  ].map(([id, mode]) => ({
    mode,
    button: document.getElementById(`mode-${id}-btn`),
    section: document.getElementById(`nav-${id}-section`)
  }));

  function syncModeTabs() {
    for (const {mode, button, section} of modeTabs) {
      const active = state.mode === mode;
      button.classList.toggle('active', active);
      button.setAttribute('aria-selected', String(active));
      if (section) section.classList.toggle('hidden', !active);
    }
  }

  function renderListsAndReview() {
    const issues = filteredDefects();
    renderSidebarLists(issues);
    renderReviewStage(issues);
  }

  function renderApp() {
    syncModeTabs();
    renderListsAndReview();
    if (state.mapMode !== 'hidden') renderExplorationMap();
  }

  function toggleMap() {
    setMapMode(state.mapMode === 'hidden' ? 'fullscreen' : 'hidden');
  }

  bindSidebarSelection('round-sidebar', 'data-select-round', id => {
    state.selectedRoundId = id;
    const round = visibleRounds().find(r => r.round_id === id);
    if (round && round.primary_path_id) state.selectedPathId = round.primary_path_id;
  });
  bindSidebarSelection('path-sidebar', 'data-select-path', id => { state.selectedPathId = id; });
  bindSidebarSelection('issues-nav-list', 'data-select-issue', key => { state.selectedIssueKey = key; });

  for (const {mode, button} of modeTabs) {
    button.addEventListener('click', () => {
      state.mode = mode;
      showReviewSelection();
    });
  }
  for (const filter of ['refined', 'all']) {
    document.getElementById('round-filter-' + filter).addEventListener('click', () => {
      state.roundFilter = filter;
      showReviewSelection();
    });
  }

  document.getElementById('nav-map-btn').addEventListener('click', toggleMap);
  document.getElementById('map-expand-btn').addEventListener('click', () => setMapMode('fullscreen'));
  document.getElementById('map-pip-btn').addEventListener('click', () => setMapMode('pip'));
  document.getElementById('map-hide-btn').addEventListener('click', () => setMapMode('hidden'));
  document.getElementById('map-zoom-in').addEventListener('click', () => zoomMapBy(1.25));
  document.getElementById('map-zoom-out').addEventListener('click', () => zoomMapBy(1 / 1.25));
  document.getElementById('map-zoom-fit').addEventListener('click', () => fitMapToViewport({ animated: true }));
  const mobileLegendBtn = document.getElementById('map-mobile-legend-btn');
  if (mobileLegendBtn) {
    mobileLegendBtn.addEventListener('click', () => {
      const pop = document.getElementById('map-mobile-legend-popover');
      if (pop) pop.classList.toggle('hidden');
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
      renderListsAndReview();
    });
  });
  document.getElementById('filter-search').addEventListener('input', renderListsAndReview);

  wireMapSearch();
  wireMapViewport();
  wireLightboxViewport();
  wireOverlayScrollContainment();
  renderChromeHeaders();
  syncResponsiveStepsLayout();
  if (typeof ResizeObserver === 'function') {
    const stagePaneEl = document.querySelector('.stage-pane');
    if (stagePaneEl) {
      const ro = new ResizeObserver(() => {
        syncResponsiveStepsLayout();
      });
      ro.observe(stagePaneEl);
    }
  }
  setMapMode(state.mapMode);
  renderApp();
  syncResponsiveStepsLayout();
