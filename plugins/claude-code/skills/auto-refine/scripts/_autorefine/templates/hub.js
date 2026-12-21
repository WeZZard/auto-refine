    (function() {
      const root = document.documentElement;
      try {
        const saved = localStorage.getItem('auto-refine-theme');
        if (saved === 'light' || saved === 'dark') {
          root.setAttribute('data-theme', saved);
        }
      } catch (_e) {}
      function effectiveTheme() {
        const attr = root.getAttribute('data-theme');
        if (attr === 'light' || attr === 'dark') return attr;
        return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
      }
      function themeIconSvg(theme) {
        if (theme === 'dark') {
          return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
        }
        return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
      }
      const themeBtn = document.getElementById('theme-toggle');
      function syncThemeBtn() {
        if (themeBtn) themeBtn.innerHTML = themeIconSvg(effectiveTheme());
      }
      syncThemeBtn();
      if (themeBtn) {
        themeBtn.addEventListener('click', () => {
          const next = effectiveTheme() === 'dark' ? 'light' : 'dark';
          root.setAttribute('data-theme', next);
          try { localStorage.setItem('auto-refine-theme', next); } catch (_e) {}
          syncThemeBtn();
        });
      }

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
