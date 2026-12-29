(() => {
  const CTX = window.__AUTO_REFINE_SOURCE_CTX__;
  if (!CTX) return;
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  function buildBannerHtml() {
    const bs = CTX.behavior_summary;
    const st = CTX.completion_status || 'incomplete';
    const isComplete = st === 'complete';
    const quality = CTX.quality;
    const statusText = st === 'complete' ? 'Complete' : (st === 'in_progress' ? 'In progress' : 'Incomplete');
    const heading = quality ? (bs ? 'Build Quality and Source Fidelity' : 'Build Quality') : 'Behavior Checklist';
    let statsLine = '';
    if (bs && bs.total > 0) {
      const ja = bs.judge_agreement && bs.judge_agreement.agreement_rate != null
        ? ` · Judge agreement ${Math.round(bs.judge_agreement.agreement_rate * 100)}%`
        : '';
      statsLine = `${bs.implemented_count} / ${bs.total} behaviors implemented${ja}`;
    }
    let qualityHtml = '';
    if (quality) {
      statsLine = `${quality.passed} / ${quality.total} quality checks passed` + (statsLine ? ' · ' + statsLine : '');
      const qa = quality.judge_agreement;
      if (qa?.judged_with_two_judges) {
        statsLine += ` · Quality agreement ${qa.initial_agreements}/${qa.judged_with_two_judges}`;
      }
      qualityHtml = '<table class="ar-src-table"><thead><tr><th>Interaction</th><th>Check</th><th>Status</th><th>Evidence</th></tr></thead><tbody>' +
        quality.items.map(c => `<tr><td>${esc(c.edge_id)}</td><td>${esc(c.item_id || c.check_type)}</td><td>${esc(c.status)}</td><td>${esc(c.note)}</td></tr>`).join('') +
        '</tbody></table>';
    }
    const instHtml = (CTX.instructions && CTX.instructions.length)
      ? `<div style="margin-top:8px;font-size:12.5px;"><strong>Instructions:</strong> ${CTX.instructions.map(q => `&ldquo;${esc(q)}&rdquo;`).join(' &middot; ')}</div>`
      : '';
    const unrecorded = (bs?.unrecorded_source_edges || []).map(id =>
      `<p>Source behavior evidence is still required for ${esc(id)}.</p>`).join('');
    const rowsHtml = (CTX.behaviors && CTX.behaviors.length)
      ? `<table class="ar-src-table"><thead><tr><th>Behavior</th><th>${esc(CTX.source_label)}</th><th>${esc(CTX.app_label)}</th><th>Status</th><th>Evidence and rationale</th></tr></thead><tbody>` +
        CTX.behaviors.map(b => `<tr><td><strong>${esc(b.title || b.behavior_id)}</strong><div style="opacity:.75;font-size:11.5px;">Given ${esc(b.given)} &middot; When ${esc(b.when)}</div></td><td>${esc(b.then_source)}</td><td>${esc((b.app_observation && b.app_observation.then_app) || '—')}</td><td><code>${esc(b.status)}</code></td><td>${esc(b.verdict_note)}</td></tr>`).join('') +
        `</tbody></table>`
      : '';
    const divHtml = (CTX.divergences && CTX.divergences.length)
      ? `<div style="margin-top:10px;font-size:12.5px;"><strong>Destination Fixes &amp; Source Back-Port List</strong><ul style="margin:4px 0 0 18px;">` +
        CTX.divergences.map(d => {
          const ref = d.edge_id || d.divergence_id || d.scenario_id || '';
          return `<li><code>${esc(ref)}</code>: ${esc(d.summary)} &mdash; <em>Back-port:</em> ${esc(d.backport_suggestion)}</li>`;
        }).join('') +
        `</ul></div>`
      : '';
    return `<details class="ar-src-banner" ${!isComplete ? 'open' : ''}><summary style="cursor:pointer;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;"><span><strong>${heading}</strong>${statsLine ? ` <span style="opacity:.75;font-size:12.5px;">&middot; ${esc(statsLine)}</span>` : ''}</span><span class="ar-src-pill ${esc(st)}">${esc(statusText)}</span></summary>${instHtml}${qualityHtml}${unrecorded}${rowsHtml}${divHtml}</details>`;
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
      const cardMarkup = `<div class="ar-entrance-src-ref"><div style="font-size:11.5px;font-weight:600;opacity:.75;">${esc(CTX.source_label)} · Initial state${activePath.source_reference.note ? ` &middot; ${esc(activePath.source_reference.note)}` : ''}</div><img src="${esc(activePath.source_reference.frame_rel)}" alt="${esc(CTX.source_label)} initial state" /></div>`;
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
                  `<div class="ar-src-ref-card"><div style="font-size:11.5px;font-weight:600;opacity:.75;">${esc(CTX.source_label)}${d.source_reference.note ? ` &middot; ${esc(d.source_reference.note)}` : ''}</div><img src="${esc(d.source_reference.frame_rel)}" alt="${esc(CTX.source_label)} frame" /></div>`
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
