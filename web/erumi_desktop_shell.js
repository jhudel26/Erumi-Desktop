/**
 * Erumi Desktop Shell Controller
 * Manages left vertical sidebar rail, active tab sync, and frameless pywebview window controls.
 */
class YorumiDesktopShell {
  constructor() {
    this.expanded = localStorage.getItem('erumi_sidebar_expanded') !== 'false';
    this._isMaximized = false;
    this._applySidebarState();
    this._initWindowControls();
    this._syncBadges();
  }

  _applySidebarState() {
    document.body.classList.toggle('sidebar-expanded', this.expanded);
    const toggleBtn = document.getElementById('sidebarToggleBtn');
    if (toggleBtn) {
      toggleBtn.setAttribute('aria-expanded', String(this.expanded));
      const label = this.expanded ? 'Collapse sidebar' : 'Expand sidebar';
      toggleBtn.title = label;
      toggleBtn.setAttribute('aria-label', label);
    }
  }

  toggleSidebar() {
    this.expanded = !this.expanded;
    localStorage.setItem('erumi_sidebar_expanded', String(this.expanded));
    this._applySidebarState();
    if (window.app && typeof window.app._syncUserDataToServer === 'function') {
      window.app._syncUserDataToServer({ sidebar_expanded: this.expanded });
    }
  }

  _setActive(tab, labelText) {
    document.querySelectorAll('.yorumi-nav-item[data-ytab]').forEach(btn => {
      const isActive = btn.getAttribute('data-ytab') === tab;
      btn.classList.toggle('active', isActive);
      if (isActive) {
        btn.setAttribute('aria-current', 'page');
      } else {
        btn.removeAttribute('aria-current');
      }
    });
    const pill = document.getElementById('yorumiModePill');
    if (pill && labelText) {
      pill.textContent = labelText;
    }
  }

  _hideManga() {
    const mv = document.getElementById('mangaView');
    if (mv) mv.style.display = 'none';
  }

  goHome() {
    this._hideManga();
    this._setActive('home', 'ANIME');
    if (window.app) window.app.loadLatest();
  }

  goManga() {
    this._setActive('manga', 'MANGA & MANHUA');
    if (window.erumiManga) window.erumiManga.openView();
  }

  goSearch() {
    this._hideManga();
    this._setActive('search', 'ANIME · SEARCH');
    if (window.app) window.app.showSearchView();
  }

  goLibrary() {
    this._hideManga();
    this._setActive('library', 'LIBRARY');
    if (window.app) window.app.showLibrary();
  }

  goWatchlist() {
    this.goLibrary();
  }

  openLan() {
    if (window.app) window.app.openLanModal();
  }

  openAbout() {
    if (window.app) window.app.openAboutModal();
  }

  openSettings() {
    if (window.app) window.app.openSettingsModal();
  }

  _initWindowControls() {
    let poll = null;
    const enable = () => {
      document.body.classList.add('is-pywebview');
      if (poll) {
        clearInterval(poll);
        poll = null;
      }
    };

    const check = () => {
      try {
        if (window.pywebview && typeof window.pywebview.api !== 'undefined') {
          enable();
          return true;
        }
      } catch { /* ignore */ }
      return false;
    };

    if (check()) return;

    window.addEventListener('pywebviewready', () => { check(); });

    let attempts = 0;
    poll = setInterval(() => {
      attempts++;
      if (check() || attempts >= 50) {
        clearInterval(poll);
        poll = null;
      }
    }, 200);
  }

  setMaximizedState(isMax) {
    this._isMaximized = !!isMax;
    const btn = document.getElementById('winMaxBtn') || document.querySelector('.win-ctrl-btn[data-win-action="maximize"]');
    if (!btn) return;
    const label = this._isMaximized ? 'Restore' : 'Maximize';
    btn.title = label;
    btn.setAttribute('aria-label', label);
    btn.innerHTML = this._isMaximized
      ? '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="7" y="7" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>'
      : '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2"></rect></svg>';
  }

  minimizeWindow() {
    if (window.pywebview?.api?.minimize) {
      Promise.resolve(window.pywebview.api.minimize()).catch(() => {});
    }
  }

  toggleMaximizeWindow() {
    if (window.pywebview?.api?.toggle_maximize) {
      Promise.resolve(window.pywebview.api.toggle_maximize())
        .then((isMax) => this.setMaximizedState(isMax))
        .catch(() => {});
    }
  }

  closeWindow() {
    if (window.pywebview?.api?.close) {
      Promise.resolve(window.pywebview.api.close()).catch(() => {});
    }
  }

  syncActiveTab(tab) {
    const labelMap = {
      home: 'ANIME',
      latest: 'ANIME',
      genre: 'ANIME · GENRE',
      search: 'ANIME · SEARCH',
      watch: 'ANIME · WATCH',
      library: 'LIBRARY',
      watchlist: 'LIBRARY',
      manga: 'MANGA & MANHUA',
    };
    const ytab = (tab === 'latest' || tab === 'genre' || tab === 'watch')
      ? 'home'
      : (tab === 'watchlist' ? 'library' : tab);
    this._setActive(ytab, labelMap[tab]);
  }

  _syncBadges() {
    const sync = () => {
      const wl = document.getElementById('watchlistCount');
      const ylib = document.getElementById('yorumiLibraryBadge');
      if (wl && ylib) {
        const count = String(wl.textContent || '0').trim() || '0';
        ylib.textContent = count;
        ylib.setAttribute('data-count', count);
      }
    };
    sync();
    const wl = document.getElementById('watchlistCount');
    if (wl && typeof MutationObserver !== 'undefined') {
      const obs = new MutationObserver(sync);
      obs.observe(wl, { childList: true, characterData: true, attributes: true, subtree: true });
    }
  }
}

document.addEventListener('DOMContentLoaded', () => {
  window.yorumiShell = new YorumiDesktopShell();
});
