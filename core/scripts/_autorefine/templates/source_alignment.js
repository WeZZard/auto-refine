(() => {
  const CTX = window.__AUTO_REFINE_SOURCE_CTX__;
  if (!CTX) return;
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  function buildBannerHtml() {
    const bs = CTX.behavior_summary;
    const st = CTX.completion_status || 'incomplete';
    const isComplete = st === 'complete';
    const statusText = st === 'complete'
      ? 'Complete · All observed behaviors implemented'
      : (st === 'in_progress' ? 'In Progress · Verification rounds remaining' : 'Incomplete · Observed behaviors remaining');
    let statsLine = '';
    if (bs && bs.total > 0) {
      const ja = bs.judge_agreement && bs.judge_agreement.agreement_rate != null
        ? ` · Judge agreement ${Math.round(bs.judge_agreement.agreement_rate * 100)}%`
        : '';
      statsLine = `${bs.implemented_count} / ${bs.total} behaviors implemented${ja}`;
    }
    const instHtml = (CTX.instructions && CTX.instructions.length)
      ? `<div style="margin-top:8px;font-size:12.5px;"><strong>Instructions:</strong> ${CTX.instructions.map(q => `&ldquo;${esc(q)}&rdquo;`).join(' &middot; ')}</div>`
      : '';
    const rowsHtml = (CTX.behaviors && CTX.behaviors.length)
      ? `<table class="ar-src-table"><thead><tr><th>Behavior</th><th>Observed in ${esc(CTX.source_label)}</th><th>Observed in ${esc(CTX.app_label)}</th><th>Status</th></tr></thead><tbody>` +
        CTX.behaviors.map(b => `<tr><td><strong>${esc(b.title || b.behavior_id)}</strong><div style="opacity:.75;font-size:11.5px;">Given ${esc(b.given)} &middot; When ${esc(b.when)}</div></td><td>${esc(b.then_source)}</td><td>${esc((b.app_observation && b.app_observation.then_app) || '—')}</td><td><code>${esc(b.status)}</code></td></tr>`).join('') +
        `</tbody></table>`
      : '';
    const unmatchedList = (CTX.pair_coverage && Array.isArray(CTX.pair_coverage.unmatched_interactions))
      ? CTX.pair_coverage.unmatched_interactions
      : [];
    const unmatchedHtml = unmatchedList.length
      ? `<div style="margin-top:10px;font-size:12.5px;"><strong>Unmatched ${esc(CTX.source_label)} Interactions (${unmatchedList.length}):</strong><ul style="margin:4px 0 0 18px;">` +
        unmatchedList.map(u => `<li><code>${esc(u.pair_id)}</code> (<code>${esc(u.scenario_id)}</code>): ${esc(u.description)} &mdash; <em>${esc(u.reason)}</em></li>`).join('') +
        `</ul></div>`
      : '';
    const divHtml = (CTX.divergences && CTX.divergences.length)
      ? `<div style="margin-top:10px;font-size:12.5px;"><strong>App-Only Fixes (${esc(CTX.source_label)} Back-Port List):</strong><ul style="margin:4px 0 0 18px;">` +
        CTX.divergences.map(d => `<li><code>${esc(d.scenario_id)}</code>: ${esc(d.summary)} &mdash; <em>Back-port:</em> ${esc(d.backport_suggestion)}</li>`).join('') +
        `</ul></div>`
      : '';
    return `<details class="ar-src-banner" ${!isComplete ? 'open' : ''}><summary style="cursor:pointer;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;"><span><strong>${esc(CTX.source_label)} Alignment &amp; Behavior Checklist</strong>${statsLine ? ` <span style="opacity:.75;font-size:12.5px;">&middot; ${esc(statsLine)}</span>` : ''}</span><span class="ar-src-pill ${esc(st)}">${esc(statusText)}</span></summary>${instHtml}${rowsHtml}${unmatchedHtml}${divHtml}</details>`;
  }

  function resolveActivePath() {
    if (typeof MODEL !== 'object' || !MODEL || !Array.isArray(MODEL.paths)) return null;
    if (typeof state === 'object' && state && state.selectedPathId) {
      const found = MODEL.paths.find(p => p.path_id === state.selectedPathId);
      if (found) return found;
    }
    return MODEL.paths[0] || null;
  }

  function decorateStage() {
    const stage = document.getElementById('stage-review-content');
    if (!stage) return;
    const panel = stage.querySelector('.detail-panel');
    if (!panel) return;
    if (!stage.querySelector('.ar-src-banner')) {
      panel.insertAdjacentHTML('afterbegin', buildBannerHtml());
    }
    const activePath = resolveActivePath();
    if (activePath && activePath.source_reference && activePath.source_reference.frame_rel && !panel.querySelector('.ar-entrance-src-ref')) {
      const headings = Array.from(panel.querySelectorAll('.section-heading'));
      const entHeading = headings.find(h => (h.textContent || '').trim() === 'Entrance Overview');
      const cardMarkup = `<div class="ar-entrance-src-ref"><div style="font-size:11.5px;font-weight:600;opacity:.75;">${esc(CTX.source_label)} Entrance Reference${activePath.source_reference.note ? ` &middot; ${esc(activePath.source_reference.note)}` : ''}</div><img src="${esc(activePath.source_reference.frame_rel)}" alt="${esc(CTX.source_label)} entrance reference" /></div>`;
      if (entHeading && entHeading.parentElement) {
        entHeading.parentElement.insertAdjacentHTML('beforeend', cardMarkup);
      } else {
        const hdr = panel.querySelector('.path-detail-header');
        if (hdr) hdr.insertAdjacentHTML('afterend', cardMarkup);
      }
    }
    if (typeof MODEL === 'object' && MODEL && Array.isArray(MODEL.paths)) {
      for (const p of MODEL.paths) {
        for (const d of (p.defects || [])) {
          if (d.source_reference && d.source_reference.frame_rel) {
            const card = document.getElementById(`card-${p.path_id}-${d.defect_id}`);
            if (card && !card.querySelector('.ar-src-ref-card')) {
              const header = card.querySelector('.defect-header');
              if (header) {
                header.insertAdjacentHTML(
                  'afterend',
                  `<div class="ar-src-ref-card"><div style="font-size:11.5px;font-weight:600;opacity:.75;">${esc(CTX.source_label)} Reference${d.source_reference.note ? ` &middot; ${esc(d.source_reference.note)}` : ''}</div><img src="${esc(d.source_reference.frame_rel)}" alt="${esc(CTX.source_label)} reference" /></div>`
                );
              }
            }
          }
        }
      }
    }
  }

  const target = document.getElementById('stage-review-content');
  if (target) {
    decorateStage();
    new MutationObserver(() => decorateStage()).observe(target, { childList: true });
  }
})();
