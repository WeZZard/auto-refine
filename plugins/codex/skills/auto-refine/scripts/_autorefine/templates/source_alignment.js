(() => {
  const CTX = window.__AUTO_REFINE_SOURCE_CTX__;
  if (!CTX) return;
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  const quality = CTX.quality;
  const behaviors = CTX.behaviors || [];
  const checks = quality?.items || [];
  const bs = CTX.behavior_summary;
  const heading = quality ? (bs ? 'Build Quality and Source Fidelity' : 'Build Quality') : 'Behavior Checklist';
  const status = CTX.completion_status || 'incomplete';
  const statusText = status === 'complete' ? 'Complete' : status === 'in_progress' ? 'In progress' : 'Incomplete';
  const paths = new Map((typeof MODEL === 'object' ? MODEL.paths || [] : []).map(p => [p.path_id, p]));

  function metric(label, score, description, items, success) {
    const counts = new Map();
    for (const item of items) {
      if (item.status === success) continue;
      const name = item.status === 'FAIL' ? 'failed' : (item.status || 'pending').replaceAll('_', ' ');
      counts.set(name, (counts.get(name) || 0) + 1);
    }
    const remaining = Array.from(counts, ([name, count]) => `${count} ${name}`).join(' · ');
    return `<section class="ar-metric"><div class="micro-label">${label}</div>
      <h3>${esc(score)}</h3>${remaining ? `<strong>${esc(remaining)}</strong>` : ''}
      <p>${description}</p></section>`;
  }

  function evidence(item, behavior) {
    const path = paths.get(item.journey_id || item.edge_id);
    const name = behavior ? item.title || item.behavior_id : path?.title || item.edge_id;
    const title = item.step ? name + ' · Step ' + item.step : name;
    const check = (item.check_type || '').replaceAll('_', ' ');
    const details = behavior ? `
      <p>Given ${esc(item.given)}<br>When ${esc(item.when)}</p>
      <p><b>${esc(CTX.source_label)}</b><br>${esc(item.then_source)}</p>
      <p><b>${esc(CTX.app_label)}</b><br>${esc(item.app_observation?.then_app || 'No observation yet.')}</p>` : '';
    const note = behavior ? item.verdict_note : item.note;
    const ref = behavior ? item.behavior_id : item.item_id;
    return `<details class="ar-evidence">
      <summary><span>${esc((item.status || 'pending').replaceAll('_', ' '))}${check ? ' · ' + esc(check) : ''}</span> ${esc(title)}</summary>
      <div><code>${esc(ref || item.edge_id)}</code>${details}
      <p>${esc(note || 'No verdict recorded yet.')}</p>
      ${path ? `<button class="btn" type="button" data-review="${esc(path.path_id)}">Open Path &rarr;</button>` : ''}</div>
    </details>`;
  }

  function group(label, items, behavior = false) {
    if (!items.length) return '';
    return `<details class="ar-group"><summary>${label} (${items.length})</summary>
      ${items.map(item => evidence(item, behavior)).join('')}</details>`;
  }

  function qualitySummary() {
    const agreement = [];
    for (const [label, result] of [['quality checks', quality], ['behaviors', bs]]) {
      const pair = result?.judge_agreement;
      if (pair?.judged_with_two_judges) {
        agreement.push(`${pair.initial_agreements} of ${pair.judged_with_two_judges} ${label}`);
      }
    }
    const stats = typeof MODEL === 'object' && MODEL.stats;
    const open = stats && stats.defects_total - stats.defects_fixed;
    const instructions = CTX.instructions || [];
    const divergences = CTX.divergences || [];
    const required = bs?.unrecorded_source_edges || [];
    const outstanding = group('Failed checks', checks.filter(c => c.status === 'FAIL')) +
      group('Missing behaviors', behaviors.filter(b => b.status === 'missing'), true) +
      group('Checks awaiting a decision', checks.filter(c => !['PASS', 'FAIL'].includes(c.status))) +
      group('Behaviors awaiting a decision', behaviors.filter(b => !['implemented', 'missing'].includes(b.status)), true);
    const complete = group('Passed checks', checks.filter(c => c.status === 'PASS')) +
      group('Implemented behaviors', behaviors.filter(b => b.status === 'implemented'), true);
    return `<header><div><div class="micro-label">Entire session</div><h2 id="ar-quality-title">${heading}</h2></div>
      <button class="btn icon-btn" type="button" aria-label="Close session quality" data-dismiss>&times;</button></header>
      <div class="ar-quality-body">
        <p><span class="ar-src-pill ${esc(status)}">${statusText}</span>
          ${open > 0 ? `${open} recorded ${open === 1 ? 'issue remains' : 'issues remain'} unfixed.` : ''}
          ${outstanding ? 'Review failed or missing items first. Pending items still need a verdict.' : ''}</p>
        <div class="ar-metrics">
          ${quality ? metric('Build quality', `${quality.passed} of ${quality.total} checks passed`,
            'Checks look for problems in the app’s appearance, motion and interactions.', checks, 'PASS') : ''}
          ${bs ? metric('Source fidelity', `${bs.implemented_count} of ${bs.total} behaviors implemented`,
            'Each behavior compares what happens in the app with the expected result in the source.', behaviors, 'implemented') : ''}
        </div>
        ${agreement.length ? `<p><b>Judge agreement</b> &middot; Both judges gave the same initial verdict on ${esc(agreement.join(' and '))}. This includes agreement on failures. Only items reviewed by both judges count here.</p>` : ''}
        ${outstanding || required.length ? '<h3>Needs attention</h3>' : ''}
        ${required.map(id => `<p>Source evidence is still needed for ${esc(id)}.</p>`).join('')}
        ${outstanding}
        ${complete ? `<h3>Completed</h3>${complete}` : ''}
        ${instructions.length ? `<h3>Instructions</h3>${instructions.map(q => `<p>${esc(q)}</p>`).join('')}` : ''}
        ${divergences.length ? `<h3>Destination Fixes &amp; Source Back-Port List</h3><ul>` +
          divergences.map(d => `<li><code>${esc(d.edge_id || d.divergence_id || d.scenario_id)}</code> ${esc(d.summary)}
            <br>${esc(d.backport_suggestion)}</li>`).join('') + '</ul>' : ''}
      </div>`;
  }

  // One session-wide dialog. Create its evidence only on the first request.
  const trigger = document.createElement('button');
  trigger.type = 'button';
  trigger.id = 'session-quality';
  trigger.className = 'map-trigger-btn';
  trigger.setAttribute('aria-haspopup', 'dialog');
  trigger.innerHTML = `Session quality <span class="ar-src-pill ${esc(status)}">${statusText}</span>`;
  const sidebar = document.querySelector('.sidebar-controls');
  if (sidebar) sidebar.prepend(trigger);
  else document.body.append(trigger);
  const dialog = document.createElement('dialog');
  dialog.className = 'ar-quality';
  dialog.setAttribute('aria-labelledby', 'ar-quality-title');
  document.body.append(dialog);
  trigger.addEventListener('click', () => {
    if (!dialog.childElementCount) dialog.innerHTML = qualitySummary();
    dialog.showModal();
  });
  dialog.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (event.target === dialog || button?.hasAttribute('data-dismiss')) dialog.close();
    if (button?.dataset.review && typeof openReviewPath === 'function') {
      dialog.close();
      openReviewPath(button.dataset.review);
    }
  });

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
