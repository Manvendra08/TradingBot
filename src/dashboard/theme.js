/**
 * Global Theme Manager + Shared Mobile Navigation & Accessibility Enhancer
 * Applies theme/color-scheme immediately; wires mobile popover menu, aria-current,
 * table header scopes, and keyboard-scrollable wrappers safely without overriding
 * per-page toggle handlers if already registered.
 */
(function () {
  const KEY = 'nsebot-theme';
  const LIGHT = 'light';
  const DARK = 'dark';

  function getActiveTheme() {
    const htmlTheme = document.documentElement.getAttribute('data-theme');
    const bodyTheme = document.body ? document.body.getAttribute('data-theme') : null;
    if (htmlTheme === LIGHT || bodyTheme === LIGHT) return LIGHT;
    if (htmlTheme === DARK || bodyTheme === DARK) return DARK;
    return localStorage.getItem(KEY) === LIGHT ? LIGHT : DARK;
  }

  function syncColorScheme() {
    const theme = getActiveTheme();
    document.documentElement.style.colorScheme = theme;
    let meta = document.querySelector('meta[name="color-scheme"]');
    if (!meta && document.head) {
      meta = document.createElement('meta');
      meta.name = 'color-scheme';
      document.head.appendChild(meta);
    }
    if (meta) meta.setAttribute('content', theme);
  }

  /* ── Apply saved theme immediately (before paint) without clobbering explicit dark attrs ── */
  const saved = localStorage.getItem(KEY) || DARK;
  if (saved === LIGHT) {
    document.documentElement.setAttribute('data-theme', LIGHT);
  } else if (!document.documentElement.hasAttribute('data-theme')) {
    document.documentElement.setAttribute('data-theme', DARK);
  }
  syncColorScheme();

  /* ── Only define fallback toggleTheme if page does not provide its own ── */
  if (typeof window.toggleTheme !== 'function') {
    window.toggleTheme = function () {
      const current = document.documentElement.getAttribute('data-theme') === LIGHT ? LIGHT : DARK;
      const next = current === LIGHT ? DARK : LIGHT;
      if (next === LIGHT) {
        document.documentElement.setAttribute('data-theme', LIGHT);
      } else {
        document.documentElement.removeAttribute('data-theme');
      }
      localStorage.setItem(KEY, next);
      const btn = document.getElementById('theme-toggle-btn');
      if (btn) btn.textContent = next === LIGHT ? '🌙' : '☀️';
      syncColorScheme();
      document.dispatchEvent(new CustomEvent('themechange', { detail: { theme: next } }));
    };
  }

  function enhanceShell() {
    syncColorScheme();

    /* Observe theme mutations triggered by per-page scripts */
    const observer = new MutationObserver(syncColorScheme);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    if (document.body) {
      observer.observe(document.body, { attributes: true, attributeFilter: ['data-theme'] });
    }
    document.addEventListener('themechange', syncColorScheme);

    /* Wire fallback theme button if no onclick is attached */
    const btn = document.getElementById('theme-toggle-btn');
    if (btn && !btn.onclick && !btn.getAttribute('onclick')) {
      btn.textContent = getActiveTheme() === LIGHT ? '🌙' : '☀️';
      btn.onclick = window.toggleTheme;
    }

    /* Highlight current page with aria-current="page" and add mobile popover menu */
    const currentPath = window.location.pathname || '/';
    const navContainer = document.querySelector('.header-nav, .nav-links, .nav-tabs');
    if (navContainer) {
      const links = Array.from(navContainer.querySelectorAll('a[href]'));
      let activeLabel = 'Menu';
      links.forEach((a) => {
        const href = a.getAttribute('href') || '';
        const isCurrent = href === currentPath || (currentPath === '/contribution' && href === '/contributors');
        if (isCurrent) {
          a.setAttribute('aria-current', 'page');
          activeLabel = (a.textContent || 'Menu').trim();
        } else {
          a.removeAttribute('aria-current');
        }
      });

      if (links.length && !document.getElementById('nsebot-mobile-menu')) {
        const trigger = document.createElement('button');
        trigger.type = 'button';
        trigger.className = 'mobile-menu-trigger';
        trigger.setAttribute('popovertarget', 'nsebot-mobile-menu');
        trigger.setAttribute('popovertargetaction', 'toggle');
        trigger.setAttribute('aria-controls', 'nsebot-mobile-menu');
        trigger.setAttribute('aria-label', 'Open page navigation menu');
        trigger.innerHTML = `<span aria-hidden="true">☰</span> <span class="mobile-menu-active">${activeLabel}</span> <span aria-hidden="true">▾</span>`;

        const pop = document.createElement('nav');
        pop.id = 'nsebot-mobile-menu';
        pop.className = 'mobile-nav-popover';
        pop.setAttribute('popover', 'auto');
        pop.setAttribute('aria-label', 'Mobile Navigation');

        const ul = document.createElement('ul');
        ul.className = 'mobile-nav-list';
        links.forEach((a) => {
          const li = document.createElement('li');
          const clone = document.createElement('a');
          clone.href = a.getAttribute('href');
          clone.textContent = (a.textContent || '').trim();
          if (a.getAttribute('aria-current') === 'page') {
            clone.setAttribute('aria-current', 'page');
          }
          li.appendChild(clone);
          ul.appendChild(li);
        });
        pop.appendChild(ul);

        navContainer.parentNode.insertBefore(trigger, navContainer);
        document.body.appendChild(pop);
        document.documentElement.classList.add('has-mobile-menu');
      }
    }

    /* Ensure semantic column header scopes & keyboard-scrollable table wrappers */
    document.querySelectorAll('thead th:not([scope])').forEach((th) => {
      th.setAttribute('scope', 'col');
    });
    document.querySelectorAll('.table-wrap, .tbl-wrap, .oi-table-wrap, .multileg-view-container').forEach((wrap) => {
      if (!wrap.hasAttribute('tabindex')) wrap.setAttribute('tabindex', '0');
      if (!wrap.hasAttribute('role')) wrap.setAttribute('role', 'region');
      if (!wrap.hasAttribute('aria-label') && !wrap.hasAttribute('aria-labelledby')) {
        wrap.setAttribute('aria-label', 'Scrollable data table');
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', enhanceShell);
  } else {
    enhanceShell();
  }

  window.themeManager = { toggleTheme: window.toggleTheme, syncColorScheme };
})();
