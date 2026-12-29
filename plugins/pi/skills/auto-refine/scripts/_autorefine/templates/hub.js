    (function() {
      const allRows = Array.from(document.querySelectorAll('.run-row'));
      let selectedIdx = -1;
      function visibleRows() {
        return allRows.filter(r => !r.classList.contains('hidden'));
      }
      function syncKeyboardSelection(scrollIntoView) {
        const vis = visibleRows();
        allRows.forEach(r => r.classList.remove('keyboard-selected'));
        if (selectedIdx < 0 || vis.length === 0) return;
        if (selectedIdx >= vis.length) selectedIdx = vis.length - 1;
        const target = vis[selectedIdx];
        if (target) {
          target.classList.add('keyboard-selected');
          if (scrollIntoView && typeof target.scrollIntoView === 'function') {
            target.scrollIntoView({ block: 'nearest' });
          }
        }
      }

      const filterInput = document.getElementById('run-filter');
      const countEl = document.getElementById('run-count');
      if (filterInput) {
        filterInput.addEventListener('input', () => {
          const q = filterInput.value.trim().toLowerCase();
          let shown = 0;
          for (const row of allRows) {
            const hay = row.getAttribute('data-search') || '';
            const match = !q || hay.includes(q);
            row.classList.toggle('hidden', !match);
            if (match) shown += 1;
          }
          if (countEl) countEl.textContent = shown + (shown === 1 ? ' session' : ' sessions');
          if (selectedIdx >= 0) {
            selectedIdx = shown > 0 ? 0 : -1;
            syncKeyboardSelection(false);
          }
        });
      }

      document.addEventListener('keydown', (e) => {
        if (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
        const tag = e.target && e.target.tagName;
        if (tag === 'TEXTAREA' || tag === 'SELECT') return;
        const vis = visibleRows();
        if (vis.length === 0) return;
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          selectedIdx = selectedIdx < 0 ? 0 : Math.min(vis.length - 1, selectedIdx + 1);
          syncKeyboardSelection(true);
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          selectedIdx = selectedIdx <= 0 ? 0 : selectedIdx - 1;
          syncKeyboardSelection(true);
        } else if (e.key === 'Enter' && selectedIdx >= 0 && selectedIdx < vis.length) {
          if (e.target && e.target.classList && e.target.classList.contains('run-row')) return;
          const href = vis[selectedIdx].getAttribute('href');
          if (href) {
            e.preventDefault();
            window.location.href = href;
          }
        }
      });
    })();
