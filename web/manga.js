/**
 * Erumi Manga & Manhua Module
 * Connects to /api/manga/* (ported from Erumi-Android-App).
 */
class ErumiMangaManager {
  constructor() {
    this.activeSource = 'auto';
    this.activeGenre = '';
    this.activeSort = 'latest';
    this.searchQuery = '';
    this.sources = [];
    this.genres = [];
    this.currentManga = null;
    this.currentChapters = [];
    this.currentChapterIndex = 0;
    this.currentPages = [];
    this.readingMode = localStorage.getItem('erumi_manga_mode') || 'vertical'; // 'vertical' | 'single'
    this.singlePageIndex = 0;
    this.initialized = false;
    this._discoverSeq = 0;
    this._detailsSeq = 0;
    this._chapterSeq = 0;
    this._cardItems = new Map();
    this._historyItems = new Map();
    this._pendingSyncTimer = null;
    this._lastLocalSaveAt = 0;
    this._isRestoringScroll = false;
    this._restoreCleanup = null;
    this._readerScrollHandler = null;
    this._currentTotalPages = 0;
    this._lastViewBeforeReader = null;

    this._bindEvents();
  }

  _skeletonGrid(count = 12) {
    return `<div class="manga-grid" aria-busy="true" aria-label="Loading manga">` +
      Array.from({ length: count }, () => `
        <div class="skeleton-card" aria-hidden="true">
          <div class="skeleton-poster"></div>
          <div class="skeleton-body">
            <div class="skeleton-line"></div>
            <div class="skeleton-line short"></div>
          </div>
        </div>
      `).join('') +
      `</div>`;
  }

  _refreshIcons() {
    if (window.feather) feather.replace();
  }

  _updateReaderProgressBar() {
    const bar = document.getElementById('mangaReaderProgressBar');
    const scrollTopBtn = document.getElementById('mangaScrollTopBtn');
    const body = document.getElementById('mangaReaderBody');
    if (!body) return;
    if (this.readingMode === 'single') {
      const total = this.currentPages?.length || 1;
      const pct = total > 1 ? Math.round((this.singlePageIndex / (total - 1)) * 100) : 100;
      if (bar) bar.style.width = `${pct}%`;
      if (scrollTopBtn) scrollTopBtn.classList.remove('visible');
      return;
    }
    const maxScroll = Math.max(0, body.scrollHeight - body.clientHeight);
    const pct = maxScroll > 0 ? Math.max(0, Math.min(100, Math.round((body.scrollTop / maxScroll) * 100))) : 0;
    if (bar) bar.style.width = `${pct}%`;
    if (scrollTopBtn) scrollTopBtn.classList.toggle('visible', body.scrollTop > 600);
  }

  scrollReaderToTop() {
    const body = document.getElementById('mangaReaderBody');
    if (body) body.scrollTo({ top: 0, behavior: 'smooth' });
  }

  get apiUrl() {
    return (window.app && window.app.apiUrl) ? window.app.apiUrl : window.location.origin;
  }

  proxyImg(url) {
    if (!url) return 'erumi.png';
    return `${this.apiUrl}/api/manga/image?url=${encodeURIComponent(url)}`;
  }

  _syncToServer(partial) {
    if (window.app && typeof window.app._syncUserDataToServer === 'function') {
      window.app._syncUserDataToServer(partial);
    }
  }

  _getReadChaptersMap() {
    try {
      const map = JSON.parse(localStorage.getItem('erumi_manga_read_chapters') || '{}');
      return (map && typeof map === 'object' && !Array.isArray(map)) ? map : {};
    } catch {
      return {};
    }
  }

  hydrateFromServer(data) {
    if (!data || typeof data !== 'object') return;
    const toPush = {};
    let changedHistory = false;

    // 1. Merge manga reading history (dedupe by url, newest updatedAt wins, keep top 40)
    if (Array.isArray(data.manga_history)) {
      const localHistory = this.getHistory();
      const byUrl = new Map();
      const addEntry = (item) => {
        if (!item || !item.url) return;
        const prev = byUrl.get(item.url);
        if (!prev || Number(item.updatedAt || 0) >= Number(prev.updatedAt || 0)) {
          byUrl.set(item.url, item);
        }
      };
      data.manga_history.forEach(addEntry);
      const serverUrls = new Set(data.manga_history.filter(Boolean).map(i => i.url));
      let hasLocalOnly = false;
      localHistory.forEach(item => {
        if (item && item.url) {
          const prev = byUrl.get(item.url);
          if (!serverUrls.has(item.url) || !prev || Number(item.updatedAt || 0) > Number(prev.updatedAt || 0)) {
            hasLocalOnly = true;
          }
          addEntry(item);
        }
      });
      const merged = Array.from(byUrl.values())
        .sort((a, b) => Number(b.updatedAt || 0) - Number(a.updatedAt || 0))
        .slice(0, 200);
      try {
        localStorage.setItem('erumi_manga_history', JSON.stringify(merged));
      } catch {}
      changedHistory = true;
      if (hasLocalOnly) {
        toPush.manga_history = merged;
      }
    }

    // 2. Merge read chapters map (set union per manga URL)
    if (data.manga_read_chapters && typeof data.manga_read_chapters === 'object' && !Array.isArray(data.manga_read_chapters)) {
      const localMap = this._getReadChaptersMap();
      const mergedMap = {};
      let hasLocalOnly = false;
      const allUrls = new Set([...Object.keys(data.manga_read_chapters), ...Object.keys(localMap)]);
      allUrls.forEach(url => {
        const sArr = Array.isArray(data.manga_read_chapters[url]) ? data.manga_read_chapters[url] : [];
        const lArr = Array.isArray(localMap[url]) ? localMap[url] : [];
        const sSet = new Set(sArr);
        const union = new Set([...sArr, ...lArr]);
        if (lArr.some(ch => !sSet.has(ch))) hasLocalOnly = true;
        mergedMap[url] = Array.from(union);
      });
      try {
        localStorage.setItem('erumi_manga_read_chapters', JSON.stringify(mergedMap));
      } catch {}
      if (hasLocalOnly) {
        toPush.manga_read_chapters = mergedMap;
      }
    }

    // 3. Restore reading mode
    if (data.manga_mode === 'vertical' || data.manga_mode === 'single') {
      this.readingMode = data.manga_mode;
      try {
        localStorage.setItem('erumi_manga_mode', data.manga_mode);
      } catch {}
    }

    if (Object.keys(toPush).length > 0) {
      this._syncToServer(toPush);
    }

    if (changedHistory && this.initialized) {
      const mv = document.getElementById('mangaView');
      const area = document.getElementById('mangaContentArea');
      const reader = document.getElementById('mangaReaderMount');
      const inDetails = !!(area && area.querySelector('.manga-details-hero'));
      const inReader = !!(reader && reader.innerHTML.trim());
      if (mv && mv.style.display !== 'none' && !inDetails && !inReader) {
        this.loadDiscover();
      }
    }
  }

  getHistory() {
    try {
      return JSON.parse(localStorage.getItem('erumi_manga_history') || '[]');
    } catch {
      return [];
    }
  }

  _normalizeUrl(url) {
    return String(url || '').trim().split('#')[0].replace(/\/+$/, '').toLowerCase();
  }

  getHistoryEntry(mangaUrl) {
    if (!mangaUrl) return null;
    const norm = this._normalizeUrl(mangaUrl);
    return this.getHistory().find(item => item && this._normalizeUrl(item.url) === norm) || null;
  }

  _formatProgressPart(entry) {
    if (!entry) return '';
    const total = Number(entry.totalPages) || 0;
    const pageIdx = Number.isFinite(Number(entry.pageIndex)) ? Number(entry.pageIndex) : -1;
    const ratio = Number.isFinite(Number(entry.scrollRatio)) ? Math.max(0, Math.min(1, Number(entry.scrollRatio))) : 0;
    if (total > 0 && pageIdx >= 0) {
      const displayPg = Math.min(total, pageIdx + 1);
      if (displayPg > 1 || ratio > 0.02) {
        return `Pg ${displayPg}/${total}`;
      }
    }
    if (ratio > 0.02) {
      return `${Math.round(ratio * 100)}%`;
    }
    return '';
  }

  _getProgressPercent(entry) {
    if (!entry) return 0;
    const total = Number(entry.totalPages) || 0;
    const pageIdx = Number.isFinite(Number(entry.pageIndex)) ? Number(entry.pageIndex) : -1;
    const ratio = Number.isFinite(Number(entry.scrollRatio)) ? Number(entry.scrollRatio) : 0;
    if (ratio > 0) return Math.max(0, Math.min(100, Math.round(ratio * 100)));
    if (total > 1 && pageIdx >= 0) return Math.max(0, Math.min(100, Math.round((pageIdx / (total - 1)) * 100)));
    if (total === 1 && pageIdx >= 0) return 100;
    return 0;
  }

  _scheduleServerHistorySync(list, immediate = false) {
    if (this._pendingSyncTimer) {
      clearTimeout(this._pendingSyncTimer);
      this._pendingSyncTimer = null;
    }
    if (immediate) {
      this._syncToServer({ manga_history: list });
      return;
    }
    this._pendingSyncTimer = setTimeout(() => {
      this._pendingSyncTimer = null;
      this._syncToServer({ manga_history: this.getHistory() });
    }, 1500);
  }

  saveHistory(manga, chapter, progress = null, options = {}) {
    if (!manga || !manga.url || !chapter || !chapter.url) return;
    try {
      const all = this.getHistory();
      const existing = all.find(item => item && this._normalizeUrl(item.url) === this._normalizeUrl(manga.url));
      const sameChapter = existing && this._normalizeUrl(existing.chapterUrl) === this._normalizeUrl(chapter.url);

      const pageIndex = (progress && Number.isFinite(Number(progress.pageIndex)))
        ? Math.max(0, Math.floor(Number(progress.pageIndex)))
        : (sameChapter && Number.isFinite(Number(existing.pageIndex)) ? Math.max(0, Math.floor(Number(existing.pageIndex))) : 0);
      const pageOffsetRatio = (progress && Number.isFinite(Number(progress.pageOffsetRatio)))
        ? Math.max(0, Math.min(1, Number(progress.pageOffsetRatio)))
        : (sameChapter && Number.isFinite(Number(existing.pageOffsetRatio)) ? Math.max(0, Math.min(1, Number(existing.pageOffsetRatio))) : 0);
      const scrollRatio = (progress && Number.isFinite(Number(progress.scrollRatio)))
        ? Math.max(0, Math.min(1, Number(progress.scrollRatio)))
        : (sameChapter && Number.isFinite(Number(existing.scrollRatio)) ? Math.max(0, Math.min(1, Number(existing.scrollRatio))) : 0);
      const totalPages = (progress && Number.isFinite(Number(progress.totalPages)) && Number(progress.totalPages) > 0)
        ? Math.floor(Number(progress.totalPages))
        : (sameChapter && Number.isFinite(Number(existing.totalPages)) ? Math.floor(Number(existing.totalPages)) : 0);

      const list = all.filter(item => item && this._normalizeUrl(item.url) !== this._normalizeUrl(manga.url));
      list.unshift({
        id: manga.id || existing?.id,
        url: manga.url,
        title: manga.title || existing?.title,
        coverUrl: manga.coverUrl || existing?.coverUrl,
        sourceId: manga.sourceId || existing?.sourceId,
        sourceName: manga.sourceName || existing?.sourceName,
        contentType: manga.contentType || existing?.contentType,
        chapterUrl: chapter.url,
        chapterName: chapter.name,
        pageIndex,
        pageOffsetRatio,
        scrollRatio,
        totalPages,
        readingMode: this.readingMode,
        updatedAt: Date.now(),
      });
      const nextList = list.slice(0, 200);
      localStorage.setItem('erumi_manga_history', JSON.stringify(nextList));
      this._scheduleServerHistorySync(nextList, options.immediate !== false);
    } catch {}
  }

  _captureCurrentReadingProgress() {
    if (!this.currentManga || !this.currentChapters[this.currentChapterIndex]) return null;
    if (!this.currentPages || !this.currentPages.length) return null;
    const totalPages = this.currentPages.length;

    if (this.readingMode === 'single') {
      const idx = Math.max(0, Math.min(totalPages - 1, Number(this.singlePageIndex) || 0));
      const scrollRatio = totalPages > 1 ? idx / (totalPages - 1) : 1;
      return { pageIndex: idx, pageOffsetRatio: 0, scrollRatio, totalPages };
    }

    const body = document.getElementById('mangaReaderBody');
    if (!body) return null;
    const maxScroll = Math.max(0, body.scrollHeight - body.clientHeight);
    const scrollRatio = maxScroll > 0 ? Math.max(0, Math.min(1, body.scrollTop / maxScroll)) : 0;

    const bodyRect = body.getBoundingClientRect();
    const imgs = body.querySelectorAll('img[data-page-idx]');
    let pageIndex = 0;
    let pageOffsetRatio = 0;
    if (imgs.length) {
      // Pick the image currently overlapping the top reading edge (offset ~12px inside viewport)
      const anchorY = bodyRect.top + 12;
      for (let i = 0; i < imgs.length; i++) {
        const rect = imgs[i].getBoundingClientRect();
        if (rect.height <= 0) continue;
        if (rect.bottom > anchorY) {
          pageIndex = Number(imgs[i].getAttribute('data-page-idx')) || i;
          pageOffsetRatio = Math.max(0, Math.min(1, (bodyRect.top - rect.top) / rect.height));
          break;
        }
        pageIndex = Number(imgs[i].getAttribute('data-page-idx')) || i;
        pageOffsetRatio = 1;
      }
    }
    return { pageIndex, pageOffsetRatio, scrollRatio, totalPages };
  }

  _persistCurrentProgress(immediate = false) {
    if (this._isRestoringScroll) return;
    const ch = this.currentChapters[this.currentChapterIndex];
    if (!this.currentManga || !ch) return;
    const progress = this._captureCurrentReadingProgress();
    if (!progress) return;
    this._lastLocalSaveAt = Date.now();
    this.saveHistory(this.currentManga, ch, progress, { immediate });
  }

  _cancelScrollRestore() {
    this._isRestoringScroll = false;
    if (typeof this._restoreCleanup === 'function') {
      this._restoreCleanup();
      this._restoreCleanup = null;
    }
  }

  removeFromHistory(encodedUrl, event) {
    if (event) event.stopPropagation();
    try {
      const targetUrl = decodeURIComponent(encodedUrl);
      const list = this.getHistory().filter(item => item.url !== targetUrl);
      localStorage.setItem('erumi_manga_history', JSON.stringify(list));
      this._syncToServer({ manga_history: list });
      if (window.app?.showToast) {
        window.app.showToast('Removed from manga history.', 'info');
      }
      this.loadDiscover();
    } catch {}
  }

  clearAllHistory() {
    try {
      localStorage.removeItem('erumi_manga_history');
      this._syncToServer({ manga_history: [] });
      if (window.app?.showToast) {
        window.app.showToast('Manga reading history cleared.', 'success');
      }
      this.loadDiscover();
    } catch {}
  }

  getReadChapters(mangaUrl) {
    try {
      const map = this._getReadChaptersMap();
      return new Set(map[mangaUrl] || []);
    } catch {
      return new Set();
    }
  }

  markChapterRead(mangaUrl, chapterUrl) {
    try {
      const map = this._getReadChaptersMap();
      const set = new Set(map[mangaUrl] || []);
      set.add(chapterUrl);
      map[mangaUrl] = Array.from(set);
      localStorage.setItem('erumi_manga_read_chapters', JSON.stringify(map));
      this._syncToServer({ manga_read_chapters: map });
    } catch {}
  }

  async openView() {
    ['browseView', 'searchView', 'watchView'].forEach(id => {
      const el = document.getElementById(id);
      if (el) el.style.display = 'none';
    });
    if (window.app && typeof window.app.stopActiveTimers === 'function') {
      window.app.stopActiveTimers();
    }
    const mangaView = document.getElementById('mangaView');
    if (mangaView) mangaView.style.display = 'block';

    document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.nav-btn[data-tab="manga"]').forEach(b => b.classList.add('active'));
    document.querySelectorAll('.mobile-nav-item').forEach(b => b.classList.remove('active'));
    const mobManga = document.getElementById('mobNavManga');
    if (mobManga) mobManga.classList.add('active');
    if (window.yorumiShell && typeof window.yorumiShell.syncActiveTab === 'function') {
      window.yorumiShell.syncActiveTab('manga');
    }

    window.scrollTo({ top: 0, behavior: 'smooth' });
    document.title = 'Manga & Manhua — Erumi';

    if (!this.initialized) {
      this.initialized = true;
      this._renderShell();
      await this._loadMeta();
      await this.loadDiscover();
    }
  }

  async openDetailsFromLibrary(item) {
    if (!item || !item.url) return;
    ['browseView', 'searchView', 'watchView'].forEach(id => {
      const el = document.getElementById(id);
      if (el) el.style.display = 'none';
    });
    if (window.app && typeof window.app.stopActiveTimers === 'function') {
      window.app.stopActiveTimers();
    }
    const mangaView = document.getElementById('mangaView');
    if (mangaView) mangaView.style.display = 'block';
    if (window.yorumiShell && typeof window.yorumiShell.syncActiveTab === 'function') {
      window.yorumiShell.syncActiveTab('manga');
    }
    window.scrollTo({ top: 0, behavior: 'smooth' });
    if (!this.initialized) {
      this.initialized = true;
      this._renderShell();
      await this._loadMeta();
    }
    await this.openDetails(item);
  }

  toggleSaveCurrent() {
    if (!this.currentManga || !window.app || typeof window.app.toggleLibraryManga !== 'function') return;
    const saved = window.app.toggleLibraryManga(this.currentManga);
    const btn = document.getElementById('mangaSaveLibraryBtn');
    if (btn) {
      btn.innerHTML = saved
        ? '<i data-feather="check"></i><span>Saved in Library</span>'
        : '<i data-feather="bookmark"></i><span>Save to Library</span>';
      btn.classList.toggle('btn-primary', saved);
      btn.classList.toggle('btn-glass', !saved);
      this._refreshIcons();
    }
  }

  _renderShell() {
    const root = document.getElementById('mangaView');
    if (!root) return;
    root.innerHTML = `
      <div class="container manga-container">
        <div class="manga-toolbar">
          <div class="manga-title-row">
            <h2>Manga &amp; Manhua</h2>
            <span id="mangaSourceCountBadge" class="manga-pill-badge">SOURCES</span>
          </div>
          <div class="manga-controls">
            <div class="manga-search-box">
              <i data-feather="search"></i>
              <input id="mangaSearchInput" type="text" placeholder="Search manga or manhua..." aria-label="Search manga or manhua" />
            </div>
            <select id="mangaGenreSelect" class="manga-select" aria-label="Manga genre filter">
              <option value="">All Genres</option>
            </select>
            <select id="mangaSortSelect" class="manga-select" aria-label="Manga sort order">
              <option value="latest">Latest Updates</option>
              <option value="popular">Popular</option>
            </select>
          </div>
        </div>
        <div id="mangaSourcePills" class="manga-source-pills"></div>
        <div id="mangaContentArea"></div>
      </div>
      <div id="mangaReaderMount"></div>
    `;

    const searchInput = document.getElementById('mangaSearchInput');
    if (searchInput) {
      searchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          this.searchQuery = searchInput.value.trim();
          this.loadDiscover();
        }
      });
    }
    const genreSelect = document.getElementById('mangaGenreSelect');
    if (genreSelect) {
      genreSelect.addEventListener('change', () => {
        this.activeGenre = genreSelect.value;
        this.loadDiscover();
      });
    }
    const sortSelect = document.getElementById('mangaSortSelect');
    if (sortSelect) {
      sortSelect.addEventListener('change', () => {
        this.activeSort = sortSelect.value;
        this.loadDiscover();
      });
    }
    const contentArea = document.getElementById('mangaContentArea');
    if (contentArea) {
      const activateCard = (target) => {
        const histCard = target.closest('[data-history-key]');
        if (histCard) {
          const histItem = this._historyItems.get(histCard.getAttribute('data-history-key'));
          if (histItem) this.resumeFromHistory(histItem);
          return;
        }
        const card = target.closest('[data-manga-key]');
        if (card) {
          const item = this._cardItems.get(card.getAttribute('data-manga-key'));
          if (item) this.openDetails(item);
        }
      };

      contentArea.addEventListener('click', (e) => {
        const removeBtn = e.target.closest('[data-remove-url]');
        if (removeBtn) {
          e.stopPropagation();
          this.removeFromHistory(removeBtn.getAttribute('data-remove-url'), e);
          return;
        }
        activateCard(e.target);
      });

      contentArea.addEventListener('keydown', (e) => {
        if (e.target.closest('button')) return;
        const card = e.target.closest('[data-manga-key]');
        if (!card) return;
        if (e.key === 'Enter') {
          activateCard(card);
        } else if (e.key === ' ') {
          e.preventDefault();
        }
      });

      contentArea.addEventListener('keyup', (e) => {
        if (e.target.closest('button')) return;
        if (e.key === ' ') {
          const card = e.target.closest('[data-manga-key]');
          if (card) activateCard(card);
        }
      });
    }
    const sourcePills = document.getElementById('mangaSourcePills');
    if (sourcePills) {
      sourcePills.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-source-id]');
        if (btn) this.selectSource(btn.getAttribute('data-source-id'));
      });
    }
    if (window.feather) feather.replace();
  }

  async _loadGenres() {
    try {
      const gRes = await fetch(`${this.apiUrl}/api/manga/genres?source=${encodeURIComponent(this.activeSource)}`).then(r => r.json());
      if (gRes.success && Array.isArray(gRes.data)) {
        this.genres = gRes.data;
        if (this.activeGenre && !this.genres.includes(this.activeGenre)) {
          this.activeGenre = '';
        }
        this._renderGenres();
      }
    } catch (e) {
      console.warn('[ErumiManga] Failed to load genres', e);
    }
  }

  async _loadMeta() {
    try {
      const [sRes] = await Promise.all([
        fetch(`${this.apiUrl}/api/manga/sources`).then(r => r.json()),
        this._loadGenres(),
      ]);
      if (sRes.success && Array.isArray(sRes.data)) {
        this.sources = sRes.data;
        const badge = document.getElementById('mangaSourceCountBadge');
        if (badge) {
          const realCount = this.sources.filter(s => s.id !== 'auto').length;
          badge.textContent = `${realCount} SOURCE${realCount === 1 ? '' : 'S'}`;
        }
        this._renderSources();
      }
    } catch (e) {
      console.warn('[ErumiManga] Failed to load meta', e);
    }
  }

  _renderSources() {
    const el = document.getElementById('mangaSourcePills');
    if (!el) return;
    el.innerHTML = this.sources.map(s => `
      <button type="button" class="manga-source-pill ${s.id === this.activeSource ? 'active' : ''}"
              data-source-id="${this._esc(s.id)}">
        ${this._esc(s.name)}
      </button>
    `).join('');
  }

  _renderGenres() {
    const sel = document.getElementById('mangaGenreSelect');
    if (!sel) return;
    sel.innerHTML = `<option value="">All Genres</option>` +
      this.genres.map(g => `<option value="${this._esc(g)}" ${g === this.activeGenre ? 'selected' : ''}>${this._esc(g)}</option>`).join('');
  }

  async selectSource(sourceId) {
    if (!sourceId) return;
    this.activeSource = sourceId;
    this._renderSources();
    await this._loadGenres();
    await this.loadDiscover();
  }

  _abortPendingImages(container = document.getElementById('mangaContentArea')) {
    if (!container) return;
    container.querySelectorAll('img').forEach(img => {
      try {
        if (!img.complete) {
          img.onerror = null;
          img.removeAttribute('src');
        }
      } catch { /* ignore */ }
    });
  }

  async loadDiscover() {
    const area = document.getElementById('mangaContentArea');
    if (!area) return;
    const seq = ++this._discoverSeq;
    this._abortPendingImages(area);
    area.innerHTML = this._skeletonGrid(12);

    try {
      let endpoint;
      if (this.searchQuery) {
        endpoint = `${this.apiUrl}/api/manga/search?q=${encodeURIComponent(this.searchQuery)}&source=${encodeURIComponent(this.activeSource)}`;
      } else if (this.activeGenre) {
        endpoint = `${this.apiUrl}/api/manga/browse?genre=${encodeURIComponent(this.activeGenre)}&sort=${encodeURIComponent(this.activeSort)}&source=${encodeURIComponent(this.activeSource)}`;
      } else if (this.activeSort === 'popular') {
        endpoint = `${this.apiUrl}/api/manga/popular?source=${encodeURIComponent(this.activeSource)}`;
      } else {
        endpoint = `${this.apiUrl}/api/manga/latest?source=${encodeURIComponent(this.activeSource)}`;
      }

      const res = await fetch(endpoint).then(r => r.json());
      if (seq !== this._discoverSeq) return;
      const items = res?.data?.items || [];
      this._cardItems.clear();
      this._historyItems.clear();

      let html = '';
      const history = this.getHistory();
      if (!this.searchQuery && !this.activeGenre && history.length > 0) {
        html += `
          <div class="manga-section-header">
            <h3>Continue Reading</h3>
            <button type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.clearAllHistory()">Clear History</button>
          </div>
          <div class="manga-grid">
            ${history.slice(0, 6).map(h => {
              const part = this._formatProgressPart(h);
              const sub = part ? `${h.chapterName || 'Continue'} · ${part}` : (h.chapterName || 'Continue Reading');
              return this._renderCard(h, sub, { isHistory: true, progressPct: this._getProgressPercent(h) });
            }).join('')}
          </div>
        `;
      }

      const heading = this.searchQuery
        ? `Search Results for "${this._esc(this.searchQuery)}" (${items.length})`
        : (this.activeGenre ? `${this._esc(this.activeGenre)}` : (this.activeSort === 'popular' ? 'Popular Manga & Manhua' : 'Latest Updates'));

      html += `
        <div class="manga-section-header">
          <h3>${heading}</h3>
          ${this.searchQuery ? `<button type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.clearSearch()">Clear Search</button>` : ''}
        </div>
        ${items.length
          ? `<div class="manga-grid">${items.map(item => this._renderCard(item, item.latestChapter || '')).join('')}</div>`
          : `
            <div class="empty-state">
              <div class="empty-mascot-wrap"><img class="empty-state-mascot" src="erumi.png" alt="Erumi Mascot"></div>
              <h3>No titles found</h3>
              <p>Try switching source, clearing filters, or searching a different keyword.</p>
              <div class="empty-actions">
                <button type="button" class="btn btn-primary" onclick="window.erumiManga.loadDiscover()">Retry</button>
              </div>
            </div>
          `
        }
      `;
      area.innerHTML = html;
      this._refreshIcons();
    } catch (e) {
      if (seq !== this._discoverSeq) return;
      area.innerHTML = `
        <div class="empty-state">
          <div class="empty-mascot-wrap"><img class="empty-state-mascot" src="erumi.png" alt="Erumi Mascot"></div>
          <h3>Could not load manga</h3>
          <p>${this._esc(e.message)}</p>
          <div class="empty-actions">
            <button type="button" class="btn btn-primary" onclick="window.erumiManga.loadDiscover()">Retry</button>
          </div>
        </div>
      `;
    }
  }

  clearSearch() {
    this.searchQuery = '';
    const inp = document.getElementById('mangaSearchInput');
    if (inp) inp.value = '';
    this.loadDiscover();
  }

  _renderCard(item, subText, options = {}) {
    const key = `m_${this._cardItems.size}_${item.sourceId || 's'}`;
    this._cardItems.set(key, {
      url: item.url,
      sourceId: item.sourceId || '',
      title: item.title,
      coverUrl: item.coverUrl || '',
    });
    let histAttr = '';
    let progressBar = '';
    if (options.isHistory) {
      const hKey = `h_${this._historyItems.size}_${item.sourceId || 's'}`;
      this._historyItems.set(hKey, item);
      histAttr = ` data-history-key="${this._esc(hKey)}"`;
      const pct = Math.max(0, Math.min(100, Number(options.progressPct) || 0));
      if (pct > 0) {
        progressBar = `<div class="manga-card-progress-track"><div class="manga-card-progress-bar" style="width:${pct}%"></div></div>`;
      }
    }
    const removeBtn = options.isHistory
      ? `<button type="button" class="manga-history-remove-btn" title="Remove from History" aria-label="Remove ${this._esc(item.title)} from history" data-remove-url="${this._esc(encodeURIComponent(item.url || ''))}"><i data-feather="x"></i></button>`
      : '';
    return `
      <div class="manga-card" data-manga-key="${this._esc(key)}"${histAttr} role="button" tabindex="0">
        <div class="manga-card-poster">
          <img src="${this._esc(this.proxyImg(item.coverUrl))}" alt="${this._esc(item.title)}" loading="lazy" decoding="async" onerror="this.onerror=null;this.src='erumi.png'">
          <span class="manga-card-type">${this._esc(item.contentType || 'MANHUA')}</span>
          ${removeBtn}
          <span class="manga-card-source">${this._esc(item.sourceName || item.sourceId || '')}</span>
          <div class="card-overlay" aria-hidden="true">
            <div class="card-play-btn"><i data-feather="book-open"></i></div>
          </div>
          ${progressBar}
        </div>
        <div class="manga-card-body">
          <div class="manga-card-title" title="${this._esc(item.title)}">${this._esc(item.title)}</div>
          <div class="manga-card-sub">${this._esc(subText || 'Read now')}</div>
        </div>
      </div>
    `;
  }

  _findMatchingChapterIndex(chapters, entry) {
    if (!Array.isArray(chapters) || !chapters.length || !entry) return -1;
    if (entry.chapterUrl) {
      const targetNorm = this._normalizeUrl(entry.chapterUrl);
      const exactIdx = chapters.findIndex(c => c && this._normalizeUrl(c.url) === targetNorm);
      if (exactIdx !== -1) return exactIdx;
    }
    if (entry.chapterName) {
      const nameNorm = String(entry.chapterName).trim().toLowerCase();
      const nameIdx = chapters.findIndex(c => c && String(c.name || '').trim().toLowerCase() === nameNorm);
      if (nameIdx !== -1) return nameIdx;
    }
    return -1;
  }

  async resumeFromHistory(historyItem) {
    if (!historyItem || !historyItem.url) return;
    // Show reader loading overlay right away so clicking Continue Reading feels instant
    const mount = document.getElementById('mangaReaderMount');
    if (mount) {
      document.body.classList.add('modal-open');
      mount.innerHTML = `
        <div class="manga-reader-shell" role="dialog" aria-modal="true" aria-label="Manga reader">
          <div class="manga-reader-topbar">
            <div class="manga-reader-left">
              <button type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.closeReader()">
                <i data-feather="arrow-left"></i><span>Back</span>
              </button>
              <div class="manga-reader-title">${this._esc(historyItem.title || 'Loading...')} — ${this._esc(historyItem.chapterName || '')}</div>
            </div>
            <div class="manga-reader-progress"><div id="mangaReaderProgressBar" class="manga-reader-progress-bar"></div></div>
          </div>
          <div id="mangaReaderBody" class="manga-reader-body">
            <div class="loader-container">
              <div class="spinner"></div>
              <p class="loader-text">Resuming where you left off...</p>
            </div>
          </div>
        </div>
      `;
      this._refreshIcons();
    }

    const ok = await this.openDetails({
      url: historyItem.url,
      sourceId: historyItem.sourceId || '',
      title: historyItem.title || '',
      coverUrl: historyItem.coverUrl || '',
    });
    if (!ok || !this.currentChapters.length) {
      this.closeReader();
      return;
    }
    const latestEntry = this.getHistoryEntry(this.currentManga?.url || historyItem.url) || historyItem;
    const matchIdx = this._findMatchingChapterIndex(this.currentChapters, latestEntry);
    const targetIdx = matchIdx !== -1 ? matchIdx : (this.currentChapters.length - 1);
    await this.openChapter(targetIdx, matchIdx !== -1 ? latestEntry : null);
  }

  continueCurrentManga() {
    if (!this.currentManga || !this.currentChapters.length) return;
    const savedEntry = this.getHistoryEntry(this.currentManga.url);
    const savedIdx = this._findMatchingChapterIndex(this.currentChapters, savedEntry);
    if (savedIdx !== -1) {
      this.openChapter(savedIdx, savedEntry);
    } else {
      this.openChapter(this.currentChapters.length - 1);
    }
  }

  async openDetails(metaOrEncoded) {
    let meta = metaOrEncoded;
    if (typeof metaOrEncoded === 'string') {
      try {
        meta = JSON.parse(decodeURIComponent(metaOrEncoded));
      } catch {
        return false;
      }
    }
    if (!meta || !meta.url) return false;
    const area = document.getElementById('mangaContentArea');
    if (!area) return false;
    this._lastDetailMeta = meta;
    const seq = ++this._detailsSeq;
    this._abortPendingImages(area);
    area.innerHTML = `
      <div class="loader-container">
        <div class="spinner"></div>
        <p class="loader-text">Loading details &amp; chapters...</p>
      </div>
    `;

    try {
      const res = await fetch(
        `${this.apiUrl}/api/manga/details?url=${encodeURIComponent(meta.url)}&source=${encodeURIComponent(meta.sourceId || '')}`
      ).then(r => r.json());
      if (seq !== this._detailsSeq) return false;
      if (!res.success) throw new Error(res.error || 'Failed to load details');
      const d = res.data;
      this.currentManga = d;
      this.currentChapters = d.chapters || [];
      const readSet = this.getReadChapters(d.url);
      const firstToReadIdx = this.currentChapters.length > 0 ? this.currentChapters.length - 1 : 0;
      const savedEntry = this.getHistoryEntry(d.url);
      const savedIdx = this._findMatchingChapterIndex(this.currentChapters, savedEntry);
      const savedPart = savedIdx !== -1 ? this._formatProgressPart(savedEntry) : '';
      const continueLabel = savedIdx !== -1
        ? `Continue Reading (${this.currentChapters[savedIdx].name}${savedPart ? ' · ' + savedPart : ''})`
        : '';

      area.innerHTML = `
        <div class="manga-back-row">
          <button type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.loadDiscover()">
            <i data-feather="arrow-left"></i><span>Back to Browse</span>
          </button>
        </div>
        <div class="manga-details-hero">
          <img class="manga-details-cover" src="${this._esc(this.proxyImg(d.coverUrl || meta.coverUrl))}" alt="${this._esc(d.title)}" onerror="this.onerror=null;this.src='erumi.png'">
          <div class="manga-details-meta">
            <h1>${this._esc(d.title)}</h1>
            <div class="manga-details-badges">
              <span class="manga-pill-badge">${this._esc(d.contentType || 'MANHUA')}</span>
              <span class="manga-pill-badge">${this._esc(d.status || 'ONGOING')}</span>
              <span class="manga-pill-badge">${this._esc(d.sourceName || d.sourceId)}</span>
              <span class="manga-details-count">${this.currentChapters.length} Chapters</span>
            </div>
            <div class="manga-genres-row">
              ${(d.genres || []).map(g => `<span class="manga-genre-chip">${this._esc(g)}</span>`).join('')}
            </div>
            <p class="manga-desc">${this._esc(d.description || 'No description available.')}</p>
            <div class="manga-details-actions">
              ${savedIdx !== -1 ? `
                <button type="button" class="btn btn-primary" data-manga-continue-btn onclick="window.erumiManga.continueCurrentManga()">
                  ${this._esc(continueLabel)}
                </button>
              ` : ''}
              ${this.currentChapters.length && savedIdx !== firstToReadIdx ? `
                <button type="button" class="btn ${savedIdx !== -1 ? 'btn-glass' : 'btn-primary'}" onclick="window.erumiManga.openChapter(${firstToReadIdx})">
                  ${savedIdx !== -1 ? 'Start from ' : 'Start Reading ('}${this._esc(this.currentChapters[firstToReadIdx].name)}${savedIdx !== -1 ? '' : ')'}
                </button>
              ` : ''}
              ${(() => {
                const isSaved = !!(window.app && typeof window.app.isMangaSaved === 'function' && window.app.isMangaSaved(d.url));
                return `<button id="mangaSaveLibraryBtn" type="button" class="btn ${isSaved ? 'btn-primary' : 'btn-glass'}" onclick="window.erumiManga.toggleSaveCurrent()"><i data-feather="${isSaved ? 'check' : 'bookmark'}"></i><span>${isSaved ? 'Saved in Library' : 'Save to Library'}</span></button>`;
              })()}
            </div>
          </div>
        </div>
        <div class="manga-section-header">
          <h3>Chapters (${this.currentChapters.length})</h3>
        </div>
        <div class="manga-chapters-list">
          ${this.currentChapters.map((ch, idx) => {
            const isLastRead = idx === savedIdx;
            const statusText = isLastRead
              ? (savedPart ? `Last · ${savedPart}` : 'Last read')
              : (readSet.has(ch.url) ? 'Read' : 'Read');
            const arrowIcon = (!isLastRead && !readSet.has(ch.url)) ? '<i data-feather="chevron-right"></i>' : '';
            return `
              <button type="button" class="manga-chapter-btn ${readSet.has(ch.url) ? 'read' : ''} ${isLastRead ? 'last-read' : ''}" onclick="window.erumiManga.openChapter(${idx}, ${isLastRead ? 'window.erumiManga.getHistoryEntry(window.erumiManga.currentManga?.url)' : 'null'})">
                <span>${this._esc(ch.name)}</span>
                <span class="manga-chapter-status">${this._esc(statusText)}${arrowIcon}</span>
              </button>
            `;
          }).join('')}
        </div>
      `;
      document.title = `${d.title} — Erumi`;
      this._refreshIcons();
      return true;
    } catch (e) {
      if (seq !== this._detailsSeq) return false;
      area.innerHTML = `
        <div class="manga-back-row">
          <button type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.loadDiscover()">
            <i data-feather="arrow-left"></i><span>Back</span>
          </button>
        </div>
        <div class="empty-state">
          <div class="empty-mascot-wrap"><img class="empty-state-mascot" src="erumi.png" alt="Erumi Mascot"></div>
          <h3>Could not load details</h3>
          <p>${this._esc(e.message)}</p>
          <div class="empty-actions">
            <button type="button" class="btn btn-primary" onclick="window.erumiManga.openDetails(window.erumiManga._lastDetailMeta)">Retry</button>
          </div>
        </div>
      `;
      this._refreshIcons();
      return false;
    }
  }

  async openChapter(index, resumeState = null) {
    if (!this.currentChapters[index]) return;
    // Flush progress of the chapter we are leaving before switching
    if (this.currentPages && this.currentPages.length && document.getElementById('mangaReaderBody')?.querySelector('img[data-page-idx]')) {
      this._persistCurrentProgress(true);
    }
    this._cancelScrollRestore();
    this._detachReaderScrollTracking();
    this._abortPendingImages(document.getElementById('mangaContentArea'));

    const seq = ++this._chapterSeq;
    this.currentChapterIndex = index;
    const ch = this.currentChapters[index];
    const hasResume = !!(
      resumeState &&
      (!resumeState.chapterUrl || this._normalizeUrl(resumeState.chapterUrl) === this._normalizeUrl(ch.url))
    );
    const savedPageIdx = hasResume && Number.isFinite(Number(resumeState.pageIndex))
      ? Math.max(0, Math.floor(Number(resumeState.pageIndex)))
      : 0;
    this.singlePageIndex = savedPageIdx;

    this.markChapterRead(this.currentManga.url, ch.url);
    this.saveHistory(
      this.currentManga,
      ch,
      hasResume ? {
        pageIndex: savedPageIdx,
        pageOffsetRatio: Number(resumeState.pageOffsetRatio) || 0,
        scrollRatio: Number(resumeState.scrollRatio) || 0,
        totalPages: Number(resumeState.totalPages) || 0,
      } : { pageIndex: 0, pageOffsetRatio: 0, scrollRatio: 0, totalPages: 0 },
      { immediate: true }
    );

    const mount = document.getElementById('mangaReaderMount');
    if (!mount) return;
    document.body.classList.add('modal-open');
    mount.innerHTML = `
      <div class="manga-reader-shell" role="dialog" aria-modal="true" aria-label="${this._esc(this.currentManga.title)} reader">
        <div class="manga-reader-topbar">
          <div class="manga-reader-left">
            <button type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.closeReader()">
              <i data-feather="arrow-left"></i><span>Back</span>
            </button>
            <div class="manga-reader-title">${this._esc(this.currentManga.title)} — ${this._esc(ch.name)}</div>
          </div>
          <div class="manga-reader-actions">
            <select class="manga-select" onchange="window.erumiManga.openChapter(Number(this.value))" aria-label="Select chapter">
              ${this.currentChapters.map((c, i) => `<option value="${i}" ${i === index ? 'selected' : ''}>${this._esc(c.name)}</option>`).join('')}
            </select>
            <button id="mangaModeToggleBtn" type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.toggleReadingMode()">
              ${this.readingMode === 'vertical' ? 'Vertical Strip' : 'Single Page'}
            </button>
            <button type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.prevChapter()" ${index >= this.currentChapters.length - 1 ? 'disabled' : ''}>Prev Ch</button>
            <button type="button" class="btn btn-sm btn-primary" onclick="window.erumiManga.nextChapter()" ${index <= 0 ? 'disabled' : ''}>Next Ch</button>
          </div>
          <div class="manga-reader-progress"><div id="mangaReaderProgressBar" class="manga-reader-progress-bar"></div></div>
        </div>
        <div id="mangaReaderBody" class="manga-reader-body">
          <div class="loader-container">
            <div class="spinner"></div>
            <p class="loader-text">Loading chapter pages...</p>
          </div>
        </div>
        <button type="button" id="mangaScrollTopBtn" class="manga-reader-scrolltop" onclick="window.erumiManga.scrollReaderToTop()" title="Scroll to top" aria-label="Scroll to top">
          <i data-feather="arrow-up"></i>
        </button>
      </div>
    `;
    document.title = `${this.currentManga.title} · ${ch.name} — Erumi`;
    this._refreshIcons();

    try {
      const res = await fetch(
        `${this.apiUrl}/api/manga/pages?url=${encodeURIComponent(ch.url)}&source=${encodeURIComponent(this.currentManga.sourceId || '')}`
      ).then(r => r.json());
      if (seq !== this._chapterSeq) return;
      if (!res.success) throw new Error(res.error || 'Failed to load pages');
      this.currentPages = res.data || [];
      this._currentTotalPages = this.currentPages.length;
      if (this.currentPages.length && this.singlePageIndex >= this.currentPages.length) {
        this.singlePageIndex = this.currentPages.length - 1;
      }
      this._renderReaderPages(hasResume ? resumeState : null);
      if (hasResume && this.currentPages.length) {
        const part = this._formatProgressPart({ ...resumeState, totalPages: this.currentPages.length });
        if (part && window.app?.showToast) {
          window.app.showToast(`Resumed ${ch.name} (${part})`, 'info');
        }
      } else if (this.currentPages.length) {
        this.saveHistory(this.currentManga, ch, {
          pageIndex: 0,
          pageOffsetRatio: 0,
          scrollRatio: 0,
          totalPages: this.currentPages.length,
        }, { immediate: true });
      }
    } catch (e) {
      if (seq !== this._chapterSeq) return;
      const body = document.getElementById('mangaReaderBody');
      if (body) {
        body.innerHTML = `
          <div class="empty-state">
            <div class="empty-mascot-wrap"><img class="empty-state-mascot" src="erumi.png" alt="Erumi Mascot"></div>
            <h3>Failed to load pages</h3>
            <p>${this._esc(e.message)}</p>
            <div class="empty-actions">
              <button type="button" class="btn btn-primary" onclick="window.erumiManga.openChapter(${index})">Retry</button>
            </div>
          </div>
        `;
      }
    }
  }

  _renderReaderPages(resumeState = null) {
    const body = document.getElementById('mangaReaderBody');
    if (!body) return;
    this._cancelScrollRestore();
    this._detachReaderScrollTracking();

    if (!this.currentPages.length) {
      body.innerHTML = `
        <div class="empty-state">
          <div class="empty-mascot-wrap"><img class="empty-state-mascot" src="erumi.png" alt="Erumi Mascot"></div>
          <h3>No pages found</h3>
          <p>This chapter returned no readable images from the source.</p>
        </div>
      `;
      return;
    }

    const total = this.currentPages.length;
    const targetPageIdx = (resumeState && Number.isFinite(Number(resumeState.pageIndex)))
      ? Math.max(0, Math.min(total - 1, Math.floor(Number(resumeState.pageIndex))))
      : 0;
    const hasVerticalResume = !!(
      resumeState && (
        targetPageIdx > 0 ||
        (Number(resumeState.pageOffsetRatio) || 0) > 0.01 ||
        (Number(resumeState.scrollRatio) || 0) > 0.01
      )
    );

    if (this.readingMode === 'single') {
      if (resumeState) {
        this.singlePageIndex = targetPageIdx;
      } else if (this.singlePageIndex >= total) {
        this.singlePageIndex = total - 1;
      }
      const page = this.currentPages[this.singlePageIndex] || this.currentPages[0];
      body.innerHTML = `
        <div class="manga-reader-pages single-mode" onclick="window.erumiManga.nextPage()">
          <img class="manga-page-img" data-page-idx="${this.singlePageIndex}" src="${this._esc(this.proxyImg(page.imageUrl))}" alt="Page ${this.singlePageIndex + 1}">
        </div>
        <div class="manga-reader-footer">
          <button type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.prevPage()" ${this.singlePageIndex <= 0 ? 'disabled' : ''}>
            <i data-feather="chevron-left"></i><span>Prev Page</span>
          </button>
          <span class="manga-reader-page-counter">Page ${this.singlePageIndex + 1} / ${total}</span>
          <button type="button" class="btn btn-sm btn-primary" onclick="window.erumiManga.nextPage()">
            <span>${this.singlePageIndex >= total - 1 ? 'Next Chapter' : 'Next Page'}</span><i data-feather="chevron-right"></i>
          </button>
        </div>
      `;
      body.querySelectorAll('img.manga-page-img').forEach(img => this._bindPageErrorFallback(img));
      body.scrollTop = 0;
      this._updateReaderProgressBar();
      this._refreshIcons();
      this._persistCurrentProgress(true);
      return;
    }

    const eagerThrough = hasVerticalResume ? Math.min(total - 1, targetPageIdx + 1) : 2;
    body.innerHTML = `
      <div class="manga-reader-pages">
        ${this.currentPages.map((p, i) => `
          <img class="manga-page-img" data-page-idx="${i}" src="${this._esc(this.proxyImg(p.imageUrl))}" alt="Page ${i + 1}" loading="${i <= eagerThrough ? 'eager' : 'lazy'}">
        `).join('')}
      </div>
      <div class="manga-reader-footer">
        <button type="button" class="btn btn-sm btn-glass" onclick="window.erumiManga.prevChapter()" ${this.currentChapterIndex >= this.currentChapters.length - 1 ? 'disabled' : ''}>
          <i data-feather="chevron-left"></i><span>Previous Chapter</span>
        </button>
        <button type="button" class="btn btn-sm btn-primary" onclick="window.erumiManga.nextChapter()" ${this.currentChapterIndex <= 0 ? 'disabled' : ''}>
          <span>Next Chapter</span><i data-feather="chevron-right"></i>
        </button>
      </div>
    `;
    body.querySelectorAll('img.manga-page-img').forEach(img => this._bindPageErrorFallback(img));
    this._refreshIcons();

    this._attachReaderScrollTracking(body);

    if (hasVerticalResume) {
      this._restoreVerticalPosition(body, {
        pageIndex: targetPageIdx,
        pageOffsetRatio: Math.max(0, Math.min(1, Number(resumeState.pageOffsetRatio) || 0)),
        scrollRatio: Math.max(0, Math.min(1, Number(resumeState.scrollRatio) || 0)),
      });
    } else {
      body.scrollTop = 0;
    }
    this._updateReaderProgressBar();
  }

  _bindPageErrorFallback(img) {
    if (!img) return;
    img.addEventListener('error', () => {
      const idx = Number(img.getAttribute('data-page-idx')) || 0;
      const originalSrc = img.getAttribute('src') || '';
      const placeholder = document.createElement('div');
      placeholder.className = 'manga-page-error';
      placeholder.innerHTML = `
        <span>Page ${idx + 1} failed to load</span>
        <button type="button" class="btn btn-sm btn-glass">
          <i data-feather="refresh-cw"></i><span>Retry Page</span>
        </button>
      `;
      placeholder.querySelector('button')?.addEventListener('click', (e) => {
        e.stopPropagation();
        const retryImg = document.createElement('img');
        retryImg.className = 'manga-page-img';
        retryImg.setAttribute('data-page-idx', String(idx));
        retryImg.alt = `Page ${idx + 1}`;
        const sep = originalSrc.includes('?') ? '&' : '?';
        retryImg.src = `${originalSrc}${sep}_r=${Date.now()}`;
        this._bindPageErrorFallback(retryImg);
        placeholder.replaceWith(retryImg);
      });
      img.replaceWith(placeholder);
      this._refreshIcons();
    }, { once: true });
  }

  _restoreVerticalPosition(body, target) {
    this._cancelScrollRestore();
    if (!body || !target) return;

    this._isRestoringScroll = true;
    const imgs = Array.from(body.querySelectorAll('img[data-page-idx]'));
    const maxTargetIdx = Math.min(imgs.length - 1, Math.max(0, target.pageIndex));

    const applyTarget = () => {
      if (!this._isRestoringScroll || !document.body.contains(body)) return;
      const targetImg = imgs[maxTargetIdx];
      let nextTop = null;
      if (targetImg && targetImg.getBoundingClientRect().height > 0) {
        const bodyRect = body.getBoundingClientRect();
        const imgRect = targetImg.getBoundingClientRect();
        nextTop = (imgRect.top - bodyRect.top) + body.scrollTop + (imgRect.height * target.pageOffsetRatio);
      } else if (target.scrollRatio > 0) {
        const maxScroll = Math.max(0, body.scrollHeight - body.clientHeight);
        if (maxScroll > 0) nextTop = target.scrollRatio * maxScroll;
      }
      if (nextTop !== null && Number.isFinite(nextTop)) {
        body.scrollTop = Math.max(0, nextTop);
      }
    };

    const userCancel = () => {
      this._cancelScrollRestore();
    };

    const stopEvents = ['wheel', 'touchstart', 'pointerdown'];
    const keyCancel = (e) => {
      if (['ArrowDown', 'ArrowUp', 'PageDown', 'PageUp', 'Home', 'End', ' '].includes(e.key)) {
        userCancel();
      }
    };

    const onImgSettled = () => {
      if (!this._isRestoringScroll) return;
      applyTarget();
      const allReady = imgs.slice(0, maxTargetIdx + 1).every(img => img.complete);
      if (allReady) {
        requestAnimationFrame(() => {
          applyTarget();
          this._cancelScrollRestore();
        });
      }
    };

    stopEvents.forEach(ev => body.addEventListener(ev, userCancel, { passive: true }));
    window.addEventListener('keydown', keyCancel, { passive: true });
    imgs.slice(0, maxTargetIdx + 1).forEach(img => {
      if (!img.complete) {
        img.addEventListener('load', onImgSettled);
        img.addEventListener('error', onImgSettled);
      }
    });

    const safetyTimer = setTimeout(() => {
      applyTarget();
      this._cancelScrollRestore();
    }, 12000);

    this._restoreCleanup = () => {
      clearTimeout(safetyTimer);
      stopEvents.forEach(ev => body.removeEventListener(ev, userCancel));
      window.removeEventListener('keydown', keyCancel);
      imgs.slice(0, maxTargetIdx + 1).forEach(img => {
        img.removeEventListener('load', onImgSettled);
        img.removeEventListener('error', onImgSettled);
      });
    };

    requestAnimationFrame(() => {
      applyTarget();
      if (imgs.slice(0, maxTargetIdx + 1).every(img => img.complete)) {
        this._cancelScrollRestore();
      }
    });
  }

  _attachReaderScrollTracking(body) {
    this._detachReaderScrollTracking();
    if (!body) return;
    this._readerScrollHandler = () => {
      this._updateReaderProgressBar();
      if (this._isRestoringScroll || this.readingMode !== 'vertical') return;
      const now = Date.now();
      if (now - this._lastLocalSaveAt < 350) return;
      this._persistCurrentProgress(false);
    };
    body.addEventListener('scroll', this._readerScrollHandler, { passive: true });
  }

  _detachReaderScrollTracking() {
    if (!this._readerScrollHandler) return;
    const body = document.getElementById('mangaReaderBody');
    if (body) body.removeEventListener('scroll', this._readerScrollHandler);
    this._readerScrollHandler = null;
  }

  toggleReadingMode() {
    const progressBefore = this._captureCurrentReadingProgress();
    this.readingMode = this.readingMode === 'vertical' ? 'single' : 'vertical';
    localStorage.setItem('erumi_manga_mode', this.readingMode);
    this._syncToServer({ manga_mode: this.readingMode });
    const btn = document.getElementById('mangaModeToggleBtn');
    if (btn) btn.textContent = this.readingMode === 'vertical' ? 'Vertical Strip' : 'Single Page';
    this._renderReaderPages(progressBefore);
  }

  nextPage() {
    if (this.singlePageIndex < this.currentPages.length - 1) {
      this.singlePageIndex++;
      this._renderReaderPages();
    } else {
      this.nextChapter();
    }
  }

  prevPage() {
    if (this.singlePageIndex > 0) {
      this.singlePageIndex--;
      this._renderReaderPages();
    }
  }

  nextChapter() {
    if (this.currentChapterIndex > 0) {
      this.openChapter(this.currentChapterIndex - 1);
    }
  }

  prevChapter() {
    if (this.currentChapterIndex < this.currentChapters.length - 1) {
      this.openChapter(this.currentChapterIndex + 1);
    }
  }

  closeReader() {
    if (this.currentPages && this.currentPages.length && document.getElementById('mangaReaderBody')?.querySelector('img[data-page-idx]')) {
      this._persistCurrentProgress(true);
    }
    this._cancelScrollRestore();
    this._detachReaderScrollTracking();
    const mount = document.getElementById('mangaReaderMount');
    this._abortPendingImages(mount);
    if (mount) mount.innerHTML = '';
    document.body.classList.remove('modal-open');
    document.title = this.currentManga?.title ? `${this.currentManga.title} — Erumi` : 'Manga & Manhua — Erumi';

    // Refresh details view or discover view so the saved progress label/bar updates immediately
    const area = document.getElementById('mangaContentArea');
    if (area && this.currentManga && area.querySelector('.manga-details-hero')) {
      const savedEntry = this.getHistoryEntry(this.currentManga.url);
      const savedIdx = this._findMatchingChapterIndex(this.currentChapters, savedEntry);
      const savedPart = savedIdx !== -1 ? this._formatProgressPart(savedEntry) : '';
      const continueBtn = area.querySelector('[data-manga-continue-btn]');
      if (continueBtn && savedIdx !== -1) {
        continueBtn.textContent = `Continue Reading (${this.currentChapters[savedIdx].name}${savedPart ? ' · ' + savedPart : ''})`;
      }
      const chBtns = area.querySelectorAll('.manga-chapter-btn');
      const readSet = this.getReadChapters(this.currentManga.url);
      chBtns.forEach((b, i) => {
        const ch = this.currentChapters[i];
        const isLast = i === savedIdx;
        const isRead = ch && readSet.has(ch.url);
        if (isRead) b.classList.add('read');
        b.classList.toggle('last-read', isLast);
        const spans = b.querySelectorAll('span');
        if (spans.length >= 2) {
          const text = isLast
            ? (savedPart ? `Last · ${savedPart}` : 'Last read')
            : 'Read';
          spans[1].innerHTML = (!isLast && !isRead)
            ? `${text}<i data-feather="chevron-right"></i>`
            : text;
        }
      });
      this._refreshIcons();
    } else if (area && !this.searchQuery && !this.activeGenre) {
      this.loadDiscover();
    }
  }

  _bindEvents() {
    document.addEventListener('keydown', (e) => {
      const mv = document.getElementById('mangaView');
      if (!mv || mv.style.display === 'none') return;
      const mount = document.getElementById('mangaReaderMount');
      if (!mount || !mount.innerHTML) return;
      const tag = (document.activeElement && document.activeElement.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
      if (e.key === 'Escape') this.closeReader();
      if (this.readingMode === 'single') {
        if (e.key === 'ArrowRight') this.nextPage();
        if (e.key === 'ArrowLeft') this.prevPage();
      }
    });

    const flush = () => {
      if (document.getElementById('mangaReaderBody')?.querySelector('img[data-page-idx]')) {
        this._persistCurrentProgress(true);
      }
    };
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) flush();
    });
    window.addEventListener('pagehide', flush);
    window.addEventListener('beforeunload', flush);

    document.addEventListener('click', (e) => {
      const btn = e.target.closest('.nav-btn, .mobile-nav-item, .brand');
      if (!btn) return;
      if (btn.getAttribute('data-tab') === 'manga' || btn.id === 'mobNavManga') return;
      const mv = document.getElementById('mangaView');
      if (mv && mv.style.display !== 'none') mv.style.display = 'none';
    });
  }

  _esc(str) {
    return String(str ?? '').replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }
}

window.erumiManga = new ErumiMangaManager();
