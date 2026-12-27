// Both pages have finished creating their theme buttons when this runs.
(() => {
  const root = document.documentElement;
  const buttons = document.querySelectorAll('#theme-toggle, #mobile-theme-toggle');
  try {
    const saved = localStorage.getItem('auto-refine-theme');
    if (saved === 'light' || saved === 'dark') root.setAttribute('data-theme', saved);
  } catch (_e) {}

  function effectiveTheme() {
    const explicit = root.getAttribute('data-theme');
    if (explicit === 'dark' || explicit === 'light') return explicit;
    return (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
  }

  function themeIconSvg(theme) {
    if (theme === 'dark') {
      return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
    }
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
  }

  function syncIcons() {
    const icon = themeIconSvg(effectiveTheme());
    for (const button of buttons) button.innerHTML = icon;
  }

  function toggleTheme() {
    const next = effectiveTheme() === 'dark' ? 'light' : 'dark';
    root.setAttribute('data-theme', next);
    try { localStorage.setItem('auto-refine-theme', next); } catch (_e) {}
    syncIcons();
  }

  for (const button of buttons) button.addEventListener('click', toggleTheme);
  syncIcons();
})();
