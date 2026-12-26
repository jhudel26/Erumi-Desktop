/**
 * Erumi Web Application Frontend Core - Teal Cinema Edition v2.9.0
 * Capacitor/APK Server Connect + Dual Subtitle Engine (Unified Window & Fullscreen)
 */
console.log('[Erumi] app.js v2.9.0 loaded — Fullscreen subtitle engine active');

function escapeHtml(str) {
  return String(str ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[c]));
}
window.escapeHtml = escapeHtml;

/**
 * Universal timeout signal supporting older Android WebViews without AbortSignal.timeout
 */
function timeoutSignal(ms) {
  if (typeof AbortSignal !== 'undefined' && typeof AbortSignal['timeout'] === 'function') {
    return AbortSignal['timeout'](ms);
  }
  const controller = new AbortController();
  const tid = setTimeout(() => controller.abort(), ms);
  controller.signal.addEventListener('abort', () => clearTimeout(tid), { once: true });
  return controller.signal;
}

class ErumiApp {
  constructor() {
    window.app = this;
    window.onSubtitleChange = (val) => this.onSubtitleChange(val);

    // Detect Capacitor (Android/iOS APK) - strictly native container
    const isCapacitor = !!(
      window.Capacitor ||
      window.location.protocol === 'capacitor:'
    );
    const savedServerUrl = localStorage.getItem('erumi_server_url');

    if (isCapacitor && !savedServerUrl) {
      // Show the server connect onboarding screen on mobile APK if not connected
      this._showServerConnectScreen();
      return;
    }

    // In native Capacitor APK with saved URL, use savedServerUrl.
    // In any desktop or mobile browser accessing the server, use window.location.origin.
    if (isCapacitor && savedServerUrl) {
      this.apiUrl = savedServerUrl.replace(/\/$/, '');
    } else {
      this.apiUrl = window.location.origin;
    }

    this._initApp();
  }

  _showServerConnectScreen() {
    const screen = document.getElementById('serverConnectScreen');
    if (screen) screen.style.display = 'flex';
    // Global handler for the connect button
    window._erumiConnectServer = async () => {
      const input = document.getElementById('serverIpInput');
      const errEl = document.getElementById('serverConnectError');
      const btn = document.getElementById('serverConnectBtn');
      let url = (input?.value || '').trim().replace(/\/$/, '');
      if (!url) url = 'http://192.168.0.10:3000';
      if (!url.startsWith('http')) url = 'http://' + url;
      errEl.style.display = 'none';
      btn.textContent = 'Connecting...';
      btn.disabled = true;
      try {
        const res = await fetch(`${url}/api/status`, { signal: timeoutSignal(5000) });
        const data = await res.json();
        if (data.status === 'ok') {
          localStorage.setItem('erumi_server_url', url);
          if (screen) screen.style.display = 'none';
          this.apiUrl = url;
          this._initApp();
        } else {
          throw new Error('Server did not respond correctly.');
        }
      } catch (e) {
        errEl.textContent = `Cannot connect to ${url}. Make sure Erumi Desktop is running and both devices are on the same Wi-Fi.`;
        errEl.style.display = 'block';
        btn.innerHTML = '<span>Connect</span><i data-feather="arrow-right"></i>';
        btn.disabled = false;
        if (window.feather) feather.replace();
      }
    };
  }

  _initApp() {
    this.currentMode = 'latest';
    this.currentQuery = '';
    this.currentAnimeList = [];
    this.currentAnime = null;
    this.currentEpisodes = [];
    this.currentEpIndex = 0;
    this.hls = null;
    this.searchTimeout = null;

    // 3D 3-Card Carousel state
    this.heroAnimeList = [];
    this.currentHeroIndex = 0;
    this.carouselAutoTimer = null;
    this._carouselPausedByUser = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches || false;
    this._playbackRate = 1;
    this._lastViewBeforeWatch = null;
    this._activeModalTrigger = null;
    this.touchStartX = 0;
    this.touchEndX = 0;

    this.watchlist = this.loadStorage('erumi_watchlist', []);
    this.history = this.loadStorage('erumi_history', {});
    this.metaCache = this.loadStorage('erumi_meta_cache_v2', {});

    this.initElements();
    this.initEvents();
    this.initTouchSwipe();
    this.initKeyboardShortcuts();
    this.initSettings();
    this.hydrateUserDataFromServer();
    this.checkStatus();
    this.loadLatest();
    this.updateWatchlistBadge();
    this.updateHistoryBadge();

    this.initFullscreenOrientation();
  }

  _syncUserDataToServer(partial) {
    try {
      fetch(`${this.apiUrl}/api/user-data`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(partial),
        keepalive: true,
      }).catch(() => {});
    } catch {}
  }

  async hydrateUserDataFromServer() {
    try {
      const res = await fetch(`${this.apiUrl}/api/user-data`, { cache: 'no-store' });
      const json = await res.json();
      if (!json.success || !json.data) return;
      const d = json.data;
      let shouldPushLocal = false;

      // Library (watchlist): merge server + local (dedupe by kind + url/title)
      const serverWL = Array.isArray(d.watchlist) ? d.watchlist : [];
      const localWL = Array.isArray(this.watchlist) ? this.watchlist : [];
      if (serverWL.length > 0 || localWL.length > 0) {
        const keyOf = (it) => (it && it.kind === 'manga') ? `m:${it.url}` : `a:${it?.title || ''}`;
        const map = new Map();
        serverWL.forEach(it => { if (it && keyOf(it)) map.set(keyOf(it), it); });
        localWL.forEach(it => {
          if (!it || !keyOf(it)) return;
          if (!map.has(keyOf(it))) {
            map.set(keyOf(it), it);
            shouldPushLocal = true;
          }
        });
        this.watchlist = Array.from(map.values());
        this.saveStorage('erumi_watchlist', this.watchlist, false);
        this.updateWatchlistBadge();
        this.updateSaveButtonState();
        if (this.currentMode === 'library') this.showLibrary(this._libraryFilter || 'all');
      }

      // Anime watch history: merge server + local (newest updatedAt wins)
      const serverHist = (d.history && typeof d.history === 'object') ? d.history : {};
      const localHist = (this.history && typeof this.history === 'object') ? this.history : {};
      if (Object.keys(serverHist).length > 0 || Object.keys(localHist).length > 0) {
        const merged = { ...serverHist };
        for (const [k, v] of Object.entries(localHist)) {
          if (!merged[k] || (v?.updatedAt || 0) > (merged[k]?.updatedAt || 0)) {
            merged[k] = v;
            shouldPushLocal = true;
          }
        }
        this.history = merged;
        this.saveStorage('erumi_history', this.history, false);
        this.updateHistoryBadge();
        this.renderContinueWatchingShelf();
      }

      // Hydrate Manga history / read chapters / reading mode
      if (window.erumiManga && typeof window.erumiManga.hydrateFromServer === 'function') {
        window.erumiManga.hydrateFromServer(d);
      }

      // Hydrate sidebar state
      if (typeof d.sidebar_expanded === 'boolean' && window.yorumiShell) {
        localStorage.setItem('erumi_sidebar_expanded', String(d.sidebar_expanded));
        window.yorumiShell.expanded = d.sidebar_expanded;
        window.yorumiShell._applySidebarState();
      }

      if (shouldPushLocal) {
        this._syncUserDataToServer({
          watchlist: this.watchlist,
          history: this.history,
        });
      }
      this._lastSyncAt = Number(d.last_sync_at) || 0;
      this._lastSyncDevice = d.last_sync_device || '';
      if (!this._syncFocusBound) {
        this._syncFocusBound = true;
        this._lastSyncCheckMs = 0;
        window.addEventListener('focus', () => {
          const now = Date.now();
          if (now - this._lastSyncCheckMs < 4000) return;
          this._lastSyncCheckMs = now;
          this.checkForRemoteSyncUpdate();
        });
      }
    } catch (e) {
      console.warn('[Erumi] Could not hydrate user data from server:', e);
    }
  }

  /* ── Fullscreen + landscape orientation (Android APK + mobile browsers) ── */

  shouldAutoRotateFullscreen() {
    return this._settingsConfig?.playback?.auto_rotate_fullscreen !== false;
  }

  syncAutoRotateToNative() {
    if (window.ErumiAndroid && window.ErumiAndroid.setAutoRotateFullscreen) {
      window.ErumiAndroid.setAutoRotateFullscreen(this.shouldAutoRotateFullscreen());
    }
  }

  lockLandscapeForVideo() {
    if (!this.shouldAutoRotateFullscreen()) return;
    if (window.ErumiAndroid && window.ErumiAndroid.lockLandscape) {
      window.ErumiAndroid.lockLandscape();
    } else if (screen.orientation && screen.orientation.lock) {
      screen.orientation.lock('landscape').catch(() => {});
    }
  }

  unlockLandscapeForVideo() {
    if (window.ErumiAndroid && window.ErumiAndroid.unlockOrientation) {
      window.ErumiAndroid.unlockOrientation();
    } else if (screen.orientation && screen.orientation.unlock) {
      screen.orientation.unlock();
    }
  }

  isVideoFullscreenActive() {
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    if (!fsEl) return false;
    const container = document.getElementById('videoContainer');
    const video = this.videoPlayer;
    return fsEl === video || fsEl === container || fsEl.contains(video) || container?.contains(fsEl);
  }

  handleFullscreenOrientationChange() {
    if (this.isVideoFullscreenActive()) {
      this.lockLandscapeForVideo();
    } else {
      this.unlockLandscapeForVideo();
    }
  }

  initFullscreenOrientation() {
    ['fullscreenchange', 'webkitfullscreenchange'].forEach((event) => {
      document.addEventListener(event, () => {
        this.handleFullscreenOrientationChange();
        this.syncSubtitleDisplayMode();
      });
    });

    if (this.videoPlayer) {
      // Intercept video.requestFullscreen so clicking native player controls puts the entire container
      // (including the subtitles overlay) into fullscreen mode!
      const container = document.getElementById('videoContainer');
      const origVideoFs = this.videoPlayer.requestFullscreen || this.videoPlayer.webkitRequestFullscreen;
      this.videoPlayer.requestFullscreen = function(options) {
        if (container && container.requestFullscreen) {
          return container.requestFullscreen(options);
        } else if (container && container.webkitRequestFullscreen) {
          return container.webkitRequestFullscreen(options);
        }
        return origVideoFs ? origVideoFs.call(this, options) : Promise.reject();
      };
      if (this.videoPlayer.webkitRequestFullscreen) {
        this.videoPlayer.webkitRequestFullscreen = this.videoPlayer.requestFullscreen;
      }

      this.videoPlayer.addEventListener('webkitbeginfullscreen', () => {
        this.lockLandscapeForVideo();
        this.syncSubtitleDisplayMode();
      });
      this.videoPlayer.addEventListener('webkitendfullscreen', () => {
        this.unlockLandscapeForVideo();
        this.syncSubtitleDisplayMode();
      });
    }
  }

  syncSubtitleDisplayMode() {
    if (!this.videoPlayer) return;
    const isDirectVideoFs = (document.fullscreenElement === this.videoPlayer) ||
                            (document.webkitFullscreenElement === this.videoPlayer) ||
                            (this.videoPlayer && this.videoPlayer.webkitDisplayingFullscreen);

    const textTracks = this.videoPlayer.textTracks;
    const activeIdx = this.activeSubtitleTrackIndex;

    if (isDirectVideoFs && activeIdx >= 0) {
      // 1. In direct <video> fullscreen: browser only shows native cues
      if (this.videoSubtitlesOverlay) {
        this.videoSubtitlesOverlay.style.display = 'none';
      }
      if (textTracks) {
        for (let i = 0; i < textTracks.length; i++) {
          textTracks[i].mode = (i === activeIdx) ? 'showing' : 'disabled';
        }
      }
    } else {
      // 2. In windowed mode OR container fullscreen:
      // Custom overlay (#videoSubtitlesOverlay) handles rendering.
      // Set native text tracks to 'hidden' (cues accessible to JS, but NOT rendered natively)
      if (textTracks) {
        for (let i = 0; i < textTracks.length; i++) {
          textTracks[i].mode = 'hidden';
        }
      }
      this.updateSubtitleOverlay();
    }
  }

  loadStorage(key, defaultVal) {
    try {
      const data = localStorage.getItem(key);
      return data ? JSON.parse(data) : defaultVal;
    } catch {
      return defaultVal;
    }
  }

  saveStorage(key, val, syncServer = true) {
    try {
      localStorage.setItem(key, JSON.stringify(val));
    } catch (e) {
      console.warn('Storage error:', e);
    }
    if (syncServer) {
      if (key === 'erumi_watchlist') {
        this._syncUserDataToServer({ watchlist: val });
      } else if (key === 'erumi_history') {
        this._syncUserDataToServer({ history: val });
      }
    }
  }

  initElements() {
    // Views
    this.browseView = document.getElementById('browseView');
    this.searchView = document.getElementById('searchView');
    this.watchView = document.getElementById('watchView');

    // Header & Desktop Search
    this.searchInput = document.getElementById('searchInput');
    this.searchClearBtn = document.getElementById('searchClearBtn');

    // Dedicated Search Page Elements
    this.searchPageInput = document.getElementById('searchPageInput');
    this.searchPageClearBtn = document.getElementById('searchPageClearBtn');
    this.searchResultsHeader = document.getElementById('searchResultsHeader');
    this.searchResultsTitle = document.getElementById('searchResultsTitle');
    this.searchResultsCount = document.getElementById('searchResultsCount');
    this.searchResultsGrid = document.getElementById('searchResultsGrid');
    this.searchLoader = document.getElementById('searchLoader');
    this.searchLoaderText = document.getElementById('searchLoaderText');
    this.searchEmptyState = document.getElementById('searchEmptyState');
    this.searchEmptyTitle = document.getElementById('searchEmptyTitle');
    this.searchEmptyMessage = document.getElementById('searchEmptyMessage');

    // Browse Elements
    this.animeGrid = document.getElementById('animeGrid');
    this.loader = document.getElementById('loader');
    this.loaderText = document.getElementById('loaderText');
    this.errorState = document.getElementById('errorState');
    this.errorMessage = document.getElementById('errorMessage');
    this.sectionTitle = document.getElementById('sectionTitle');
    this.sectionSubtitle = document.getElementById('sectionSubtitle');
    this.emptyActions = document.getElementById('emptyActions');

    // Continue Watching Shelf
    this.continueWatchingSection = document.getElementById('continueWatchingSection');
    this.continueCardsShelf = document.getElementById('continueCardsShelf');
    this.libraryFilterBar = document.getElementById('libraryFilterBar');
    this.errorTitle = document.getElementById('errorTitle');

    // Hero 3D Carousel & Spotlight Elements
    this.heroSection = document.getElementById('heroSection');
    this.heroTitle = document.getElementById('heroTitle');
    this.heroDesc = document.getElementById('heroDesc');
    this.heroYear = document.getElementById('heroYear');
    this.heroScore = document.getElementById('heroScore');
    this.heroScoreText = document.getElementById('heroScoreText');
    this.heroEps = document.getElementById('heroEps');
    this.heroSaveBtn = document.getElementById('heroSaveBtn');
    this.heroSaveText = document.getElementById('heroSaveText');
    this.heroAutoPlayBtn = document.getElementById('heroAutoPlayBtn');
    this.heroBg = document.getElementById('heroBg');
    this.heroStatusText = document.getElementById('heroStatusText');
    this.heroTypeBadge = document.getElementById('heroTypeBadge');
    this.heroDotsIndicator = document.getElementById('heroDotsIndicator');
    this.hero3DCarousel = document.getElementById('hero3DCarousel');

    // 3 Cards
    this.cardPrev = document.getElementById('cardPrev');
    this.cardActive = document.getElementById('cardActive');
    this.cardNext = document.getElementById('cardNext');
    this.imgCardPrev = document.getElementById('imgCardPrev');
    this.imgCardActive = document.getElementById('imgCardActive');
    this.imgCardNext = document.getElementById('imgCardNext');

    // Watch Page Elements
    this.videoPlayer = document.getElementById('videoPlayer');
    this.videoLoader = document.getElementById('videoLoader');
    this.videoStatusText = document.getElementById('videoStatusText');
    this.watchBreadcrumbAnime = document.getElementById('watchBreadcrumbAnime');
    this.watchBreadcrumbEp = document.getElementById('watchBreadcrumbEp');
    this.watchAnimeTitle = document.getElementById('watchAnimeTitle');
    this.watchAnimeSub = document.getElementById('watchAnimeSub');
    this.watchAnimeDesc = document.getElementById('watchAnimeDesc');
    this.watchEpBadge = document.getElementById('watchEpBadge');
    this.watchYearBadge = document.getElementById('watchYearBadge');
    this.watchScoreBadge = document.getElementById('watchScoreBadge');
    this.watchScoreText = document.getElementById('watchScoreText');
    this.watchQualityBadge = document.getElementById('watchQualityBadge');
    this.watchSaveText = document.getElementById('watchSaveText');
    this.autoNextCheck = document.getElementById('autoNextCheck');
    this.subtitleSelect = document.getElementById('subtitleSelect');
    this.subtitleSelectWrap = document.getElementById('subtitleSelectWrap');
    this.videoSubtitlesOverlay = document.getElementById('videoSubtitlesOverlay');
    this.subtitleCues = [];
    this.currentSubtitles = [];
    this.activeSubtitleTrackIndex = -1;

    // Watch Sidebar
    this.sidebarEpCount = document.getElementById('sidebarEpCount');
    this.sidebarEpisodesList = document.getElementById('sidebarEpisodesList');
    this.epRangeTabs = document.getElementById('epRangeTabs');
    this.epJumpInput = document.getElementById('epJumpInput');

    // Modals
    this.aboutModal = document.getElementById('aboutModal');
    this.lanModal = document.getElementById('lanModal');
    this.lanQrImage = document.getElementById('lanQrImage');
    this.lanUrlInput = document.getElementById('lanUrlInput');
  }

  initEvents() {
    // Desktop Header Search (single source of truth on desktop)
    if (this.searchInput) {
      this.searchInput.addEventListener('input', (e) => {
        const q = e.target.value.trim();
        this.searchClearBtn.style.display = q ? 'flex' : 'none';
        if (this.searchPageInput && this.searchPageInput.value !== e.target.value) {
          this.searchPageInput.value = e.target.value;
          if (this.searchPageClearBtn) this.searchPageClearBtn.style.display = q ? 'flex' : 'none';
        }
        clearTimeout(this.searchTimeout);
        if (q.length > 1) {
          this.searchTimeout = setTimeout(() => {
            this.showSearchView(q, { fromHeader: true });
          }, 350);
        } else if (q.length === 0 && this.currentMode === 'search') {
          this.clearSearchPage();
        }
      });

      this.searchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          const q = this.searchInput.value.trim();
          clearTimeout(this.searchTimeout);
          if (q) this.showSearchView(q, { fromHeader: true });
        }
      });

      this.searchClearBtn.addEventListener('click', () => {
        this.searchInput.value = '';
        this.searchClearBtn.style.display = 'none';
        if (this.currentMode === 'search') {
          this.clearSearchPage();
        }
        this.searchInput.focus();
      });
    }

    // Dedicated Search Page Input (mobile)
    if (this.searchPageInput) {
      this.searchPageInput.addEventListener('input', (e) => {
        const q = e.target.value.trim();
        this.searchPageClearBtn.style.display = q ? 'flex' : 'none';
        if (this.searchInput && this.searchInput.value !== e.target.value) {
          this.searchInput.value = e.target.value;
          if (this.searchClearBtn) this.searchClearBtn.style.display = q ? 'flex' : 'none';
        }
        clearTimeout(this.searchTimeout);
        if (q.length > 1) {
          this.searchTimeout = setTimeout(() => {
            this.performSearch(q);
          }, 350);
        } else if (q.length === 0) {
          this.clearSearchPage();
        }
      });
    }

    // Record last active timestamp for offline.html
    try { localStorage.setItem('erumi_last_active', String(Date.now())); } catch {}

    // Save playback progress (throttled) on timeupdate & synchronize WebVTT subtitle overlay
    this._lastProgressSaveTs = 0;
    if (this.videoPlayer) {
      this.videoPlayer.addEventListener('timeupdate', () => {
        const now = Date.now();
        if (now - this._lastProgressSaveTs >= 2000) {
          this._lastProgressSaveTs = now;
          this.saveCurrentPlaybackProgress();
        }
        this.updateSubtitleOverlay();
      });
      this.videoPlayer.addEventListener('pause', () => this.saveCurrentPlaybackProgress());
      document.addEventListener('visibilitychange', () => {
        if (document.hidden) this.saveCurrentPlaybackProgress();
      });
      window.addEventListener('beforeunload', () => this.saveCurrentPlaybackProgress());
    }

    // Subtitle dropdown change event listener
    if (this.subtitleSelect) {
      this.subtitleSelect.addEventListener('change', (e) => {
        this.onSubtitleChange(e.target.value);
      });
    }

    // Auto next on video end
    if (this.videoPlayer) {
      this.videoPlayer.addEventListener('ended', () => {
        this.stopSkipIntroWatcher();
        this.saveCurrentPlaybackProgress();
        if (this.autoNextCheck && this.autoNextCheck.checked) {
          this.showToast('Episode finished. Auto-playing next episode...', 'info');
          setTimeout(() => this.playNextEpisode(), 1200);
        }
      });
    }

    // Pause carousel on mouse enter, resume on leave (only if not paused by user)
    if (this.heroSection) {
      this.heroSection.addEventListener('mouseenter', () => this.stopCarouselAutoPlay());
      this.heroSection.addEventListener('mouseleave', () => {
        if (!this._carouselPausedByUser) this.startCarouselAutoPlay();
      });
    }

    this.initRecoShelfScroll();
  }

  initRecoShelfScroll() {
    const shelf = document.getElementById('recommendationsGrid');
    if (!shelf || shelf.dataset.scrollReady === '1') return;
    shelf.dataset.scrollReady = '1';

    shelf.addEventListener('scroll', () => this.updateRecoScrollButtons(), { passive: true });
    window.addEventListener('resize', () => this.updateRecoScrollButtons());

    let isDragging = false;
    let startX = 0;
    let scrollLeft = 0;

    shelf.addEventListener('mousedown', (e) => {
      isDragging = true;
      startX = e.pageX - shelf.offsetLeft;
      scrollLeft = shelf.scrollLeft;
      shelf.classList.add('is-dragging');
    });

    shelf.addEventListener('mouseleave', () => {
      isDragging = false;
      shelf.classList.remove('is-dragging');
    });

    shelf.addEventListener('mouseup', () => {
      isDragging = false;
      shelf.classList.remove('is-dragging');
    });

    shelf.addEventListener('mousemove', (e) => {
      if (!isDragging) return;
      e.preventDefault();
      const x = e.pageX - shelf.offsetLeft;
      shelf.scrollLeft = scrollLeft - (x - startX);
    });
  }

  scrollRecoShelf(direction = 1) {
    const shelf = document.getElementById('recommendationsGrid');
    if (!shelf) return;
    const amount = Math.max(320, Math.floor(shelf.clientWidth * 0.72));
    shelf.scrollBy({ left: direction * amount, behavior: 'smooth' });
  }

  updateRecoScrollButtons() {
    const shelf = document.getElementById('recommendationsGrid');
    const prev = document.getElementById('recoScrollPrev');
    const next = document.getElementById('recoScrollNext');
    if (!shelf || !prev || !next) return;

    const maxScroll = Math.max(0, shelf.scrollWidth - shelf.clientWidth);
    prev.disabled = shelf.scrollLeft <= 4;
    next.disabled = shelf.scrollLeft >= maxScroll - 4;
  }

  buildAnimeApiParams(anime, extra = {}) {
    const params = new URLSearchParams({ ...extra });
    const q = (anime.title || anime.name || anime.englishName || anime.searchQuery || '').trim();
    const idx = String(anime.mode === 'search' && !anime.title ? (anime.index || 1) : 1);
    const audio = document.getElementById('settingAudio')?.value || this._settingsConfig?.playback?.default_mode || 'sub';

    params.set('query', q);
    params.set('index', idx);
    params.set('mode', 'direct');
    if (!params.has('audio')) {
      params.set('audio', audio);
    }
    return params;
  }

  stopSkipIntroWatcher() {
    if (this._skipIntroTimerId) {
      clearInterval(this._skipIntroTimerId);
      this._skipIntroTimerId = null;
    }
    const btn = document.getElementById('skipIntroBtn');
    if (btn) btn.classList.remove('visible');
  }

  stopActiveTimers() {
    this.stopCarouselAutoPlay();
    this.stopSkipIntroWatcher();
  }

  hideAllMainViews() {
    if (this.browseView) this.browseView.style.display = 'none';
    if (this.searchView) this.searchView.style.display = 'none';
    if (this.watchView) this.watchView.style.display = 'none';
    const mangaView = document.getElementById('mangaView');
    if (mangaView) mangaView.style.display = 'none';
    this.stopActiveTimers();
  }

  initTouchSwipe() {
    if (!this.hero3DCarousel) return;
    this.hero3DCarousel.addEventListener('touchstart', (e) => {
      this.touchStartX = e.changedTouches[0].screenX;
      this.stopCarouselAutoPlay();
    }, { passive: true });

    this.hero3DCarousel.addEventListener('touchend', (e) => {
      this.touchEndX = e.changedTouches[0].screenX;
      const diff = this.touchEndX - this.touchStartX;
      if (Math.abs(diff) > 40) {
        if (diff > 0) {
          this.slide3DCarousel(-1); // Swipe Right -> Prev
        } else {
          this.slide3DCarousel(1);  // Swipe Left -> Next
        }
      }
      this.startCarouselAutoPlay();
    }, { passive: true });
  }

  _bindCardKeyboard(el, handler) {
    if (!el || typeof handler !== 'function') return;
    el.setAttribute('role', 'button');
    el.setAttribute('tabindex', '0');
    el.addEventListener('keydown', (e) => {
      if (e.target.closest('button')) return;
      if (e.key === 'Enter') handler(e);
      if (e.key === ' ') e.preventDefault();
    });
    el.addEventListener('keyup', (e) => {
      if (e.target.closest('button')) return;
      if (e.key === ' ') handler(e);
    });
  }

  _isMangaReaderOpen() {
    return !!document.querySelector('#mangaReaderMount .manga-reader-shell');
  }

  initKeyboardShortcuts() {
    window.addEventListener('keydown', (e) => {
      const tag = (e.target?.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select' || e.target?.isContentEditable) {
        if (e.key === 'Escape') e.target.blur();
        return;
      }

      const hasModalOpen = !!(
        this.settingsModal?.classList.contains('active') ||
        this.aboutModal?.classList.contains('active') ||
        this.lanModal?.classList.contains('active')
      );

      if (e.key === '/') {
        if (hasModalOpen || this._isMangaReaderOpen()) return;
        e.preventDefault();
        this.showSearchView();
      } else if (e.key === 'Escape') {
        if (this.settingsModal?.classList.contains('active')) {
          this.closeSettingsModal();
        } else if (this.aboutModal?.classList.contains('active')) {
          this.closeAboutModal();
        } else if (this.lanModal?.classList.contains('active')) {
          this.closeLanModal();
        } else if (this._isMangaReaderOpen()) {
          return; // handled by ErumiMangaManager
        } else if (this.watchView && this.watchView.style.display !== 'none') {
          this.goBackFromWatch();
        }
      } else if (!hasModalOpen && !this._isMangaReaderOpen() && this.watchView && this.watchView.style.display !== 'none' && this.videoPlayer) {
        if (e.key === ' ' || e.key.toLowerCase() === 'k') {
          e.preventDefault();
          this.videoPlayer.paused ? this.videoPlayer.play() : this.videoPlayer.pause();
        } else if (e.key.toLowerCase() === 'f') {
          e.preventDefault();
          this.toggleFullscreen();
        } else if (e.key.toLowerCase() === 'm') {
          e.preventDefault();
          this.videoPlayer.muted = !this.videoPlayer.muted;
        } else if (e.key === 'ArrowRight') {
          this.videoPlayer.currentTime = Math.min(this.videoPlayer.duration || Infinity, this.videoPlayer.currentTime + 5);
        } else if (e.key === 'ArrowLeft') {
          this.videoPlayer.currentTime = Math.max(0, this.videoPlayer.currentTime - 5);
        }
      }
    });
  }

  toggleFullscreen() {
    const container = document.getElementById('videoContainer');

    if (!document.fullscreenElement && !document.webkitFullscreenElement) {
      const requestFs = container.requestFullscreen || container.webkitRequestFullscreen;
      if (!requestFs) return;

      Promise.resolve(requestFs.call(container))
        .then(() => this.lockLandscapeForVideo())
        .catch(() => this.lockLandscapeForVideo());
    } else {
      const exitFs = document.exitFullscreen || document.webkitExitFullscreen;
      if (exitFs) exitFs.call(document).catch(() => {});
      this.unlockLandscapeForVideo();
    }
  }

  async checkStatus() {
    try {
      const res = await fetch(`${this.apiUrl}/api/status`);
      await res.json();
    } catch {
      // Offline check stays quiet unless user triggers a fetch
    }
  }

  /* ── Metadata & Poster Resolver (AniList API + Cache + Airing Validation) ── */

  cleanTitleForSearch(title) {
    if (!title) return '';
    return title
      .replace(/\((TV|Dub|Sub|Dubbed|Subbed|Uncensored|Batch|Raw|1080p|720p)\)/gi, '')
      .replace(/\[(TV|Dub|Sub|Dubbed|Subbed|Uncensored|Batch|Raw|1080p|720p)\]/gi, '')
      .replace(/ - \d+$/g, '')
      .replace(/\s+/g, ' ')
      .trim();
  }

  setCardPoster(imgEl, src) {
    if (!imgEl || !src) return;
    imgEl.onload = () => imgEl.classList.add('loaded');
    imgEl.src = src;
    if (imgEl.complete) {
      imgEl.classList.add('loaded');
    }
  }

  applyPosterToElement(imgEl, fallbackEl, src) {
    if (!imgEl || !src) return;
    imgEl.onload = () => {
      imgEl.style.display = 'block';
      if (fallbackEl) fallbackEl.style.display = 'none';
    };
    imgEl.onerror = () => {
      imgEl.style.display = 'none';
      if (fallbackEl) fallbackEl.style.display = 'flex';
    };
    imgEl.src = src;
    if (imgEl.complete && imgEl.naturalWidth > 0) {
      imgEl.style.display = 'block';
      if (fallbackEl) fallbackEl.style.display = 'none';
    }
  }

  async resolveItemArt(item) {
    if (item?.poster || item?.banner) {
      return { poster: item.poster || null, banner: item.banner || null };
    }

    const showId = String(item?.session || '').replace(/^allanime:/, '');
    const title = item?.title || item?.name || '';

    // If no showId and no title, can't fetch anything
    if (!showId && !title) return { poster: null, banner: null };

    try {
      const url = new URL(`${this.apiUrl}/api/poster`);
      if (showId) url.searchParams.set('showId', showId);
      if (title) url.searchParams.set('title', title);
      
      const res = await fetch(url.toString());
      const json = await res.json();
      if (json.success && json.data) {
        if (json.data.poster) item.poster = json.data.poster;
        if (json.data.banner) item.banner = json.data.banner;
        return {
          poster: json.data.poster || null,
          banner: json.data.banner || null,
          source: json.data.source || 'unknown',
        };
      }
    } catch (e) {
      console.warn('[Erumi] Failed to resolve item art:', e);
    }

    return { poster: null, banner: null };
  }

  async resolveItemPoster(item) {
    const art = await this.resolveItemArt(item);
    return art.poster;
  }

  getSeasonAndPart(title) {
    if (!title) return { season: 1, part: null };
    const t = title.toLowerCase();
    let season = null;
    let part = null;

    const mSeason = t.match(/\b(?:season|s)\s*([0-9]{1,2})\b/);
    if (mSeason) {
      season = parseInt(mSeason[1], 10);
    } else {
      const mNth = t.match(/\b([0-9]{1,2})(?:st|nd|rd|th)\s+season\b/);
      if (mNth) {
        season = parseInt(mNth[1], 10);
      } else {
        const mRoman = t.match(/\bseason\s+(i|ii|iii|iv|v|vi|vii|viii|ix|x)\b/);
        if (mRoman) {
          const romanMap = { i: 1, ii: 2, iii: 3, iv: 4, v: 5, vi: 6, vii: 7, viii: 8, ix: 9, x: 10 };
          season = romanMap[mRoman[1]] || null;
        }
      }
    }

    if (season === null) {
      if (t.includes('stone wars')) season = 2;
      else if (t.includes('new world')) season = 3;
      else if (t.includes('science future')) season = 4;
      else if (t.includes('shibuya incident') || t.includes('entertainment district')) season = 2;
      else if (t.includes('swordsmith village')) season = 3;
      else if (t.includes('hashira training')) season = 4;
      else if (t.includes('thousand-year blood war')) season = 2;
      else if (t.includes('final season')) season = 4;
    }

    const mPart = t.match(/\b(?:part|cour)\s*([0-9]{1,2})\b/);
    if (mPart) {
      part = parseInt(mPart[1], 10);
    } else {
      const mPartRoman = t.match(/\b(?:part|cour)\s+(i|ii|iii|iv|v|vi|vii|viii|ix|x)\b/);
      if (mPartRoman) {
        const romanMap = { i: 1, ii: 2, iii: 3, iv: 4, v: 5, vi: 6, vii: 7, viii: 8, ix: 9, x: 10 };
        part = romanMap[mPartRoman[1]] || null;
      }
    }

    return { season: season || 1, part: part };
  }

  getSeasonNumber(title) {
    return this.getSeasonAndPart(title).season;
  }

  pickBestMediaCandidate(title, year, mediaList) {
    if (!mediaList || mediaList.length === 0) return null;
    if (mediaList.length === 1) return mediaList[0];

    const targetInfo = this.getSeasonAndPart(title);
    const targetSeason = targetInfo.season;
    let best = mediaList[0];
    let bestScore = -999;

    mediaList.forEach(m => {
      let score = 0;
      const tEng = (m.title?.english || '').toLowerCase();
      const tRom = (m.title?.romaji || '').toLowerCase();
      const mInfoEng = this.getSeasonAndPart(tEng);
      const mInfoRom = this.getSeasonAndPart(tRom);
      const mSeason = mInfoEng.season !== 1 ? mInfoEng.season : mInfoRom.season;
      const mPart = mInfoEng.part || mInfoRom.part;

      if (targetSeason === mSeason) {
        score += 50;
      } else if (targetSeason > 1 && mSeason === 1) {
        score -= 40;
      } else if (targetSeason === 1 && mSeason > 1) {
        score -= 40;
      } else if (targetSeason !== mSeason) {
        score -= 60;
      }

      if (targetInfo.part && mPart) {
        if (targetInfo.part === mPart) score += 40;
        else score -= 60;
      }

      const mYear = m.seasonYear;
      if (year && mYear) {
        const numYear = parseInt(year, 10);
        if (numYear === mYear) score += 30;
        else if (Math.abs(numYear - mYear) <= 1) score += 15;
      }

      if (m.status === 'RELEASING' && targetSeason > 1) score += 15;
      if (tRom.includes('movie') && !title.toLowerCase().includes('movie')) score -= 30;

      if (score > bestScore) {
        bestScore = score;
        best = m;
      }
    });

    return best;
  }

  async fetchAnimeMetadata(title, year = null) {
    if (!title) return null;
    const cleanTitle = this.cleanTitleForSearch(title);
    const cacheKey = year ? `${cleanTitle}_${year}` : cleanTitle;
    if (this.metaCache[cacheKey]) {
      return this.metaCache[cacheKey];
    }

    const parseMedia = (media) => {
      if (!media) return null;
      let maxAiredEpisode = null;
      if (media.nextAiringEpisode && typeof media.nextAiringEpisode.episode === 'number') {
        maxAiredEpisode = media.nextAiringEpisode.episode - 1;
      } else if (media.status === 'NOT_YET_RELEASED') {
        maxAiredEpisode = 0;
      } else if (typeof media.episodes === 'number' && media.episodes > 0) {
        maxAiredEpisode = media.episodes;
      }

      return {
        poster: media.coverImage?.extraLarge || media.coverImage?.large || media.coverImage?.medium || null,
        banner: media.bannerImage || null,
        score: media.averageScore ? (media.averageScore / 10).toFixed(1) : null,
        status: media.status ? media.status.replace(/_/g, ' ') : 'RELEASING',
        format: media.format || 'TV',
        desc: media.description ? media.description.replace(/<[^>]*>?/gm, '') : null,
        genres: media.genres || [],
        totalEpisodes: media.episodes || null,
        nextAiringEpisode: media.nextAiringEpisode || null,
        maxAiredEpisode: maxAiredEpisode
      };
    };

    // 1. Try local server API
    try {
      const url = new URL(`${this.apiUrl}/api/metadata`);
      url.searchParams.set('q', cleanTitle);
      if (year) url.searchParams.set('year', String(year));
      const res = await fetch(url.toString(), {
        signal: timeoutSignal(8000) // Fix 7: Cap metadata fetch — AniList rate-limiting can cause hangs
      });
      const json = await res.json();
      if (json.success && json.data) {
        const meta = parseMedia(json.data);
        if (meta) {
          this.metaCache[cacheKey] = meta;
          const keys = Object.keys(this.metaCache);
          if (keys.length > 200) {
            keys.slice(0, keys.length - 200).forEach(k => delete this.metaCache[k]);
          }
          this.saveStorage('erumi_meta_cache_v2', this.metaCache);
          return meta;
        }
      }
    } catch {
      // Fall through to direct query
    }

    // 2. Direct browser AniList fuzzy query fallback with Season matching
    try {
      const query = `
        query ($s: String) {
          Page(page: 1, perPage: 5) {
            media(search: $s, type: ANIME, sort: SEARCH_MATCH) {
              id
              title { romaji english userPreferred }
              status
              format
              episodes
              seasonYear
              nextAiringEpisode { episode timeUntilAiring }
              coverImage { extraLarge large medium }
              bannerImage
              averageScore
              description(asHtml: false)
              genres
            }
          }
        }
      `;
      const res = await fetch('https://graphql.anilist.co', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query, variables: { s: cleanTitle } }),
        signal: timeoutSignal(8000) // Fix 7b: Cap AniList direct fetch — rate-limit (429) can hang
      });
      const data = await res.json();
      const mediaList = data?.data?.Page?.media || [];
      if (mediaList.length > 0) {
        const bestCandidate = this.pickBestMediaCandidate(cleanTitle, year, mediaList);
        const meta = parseMedia(bestCandidate);
        if (meta) {
          this.metaCache[cacheKey] = meta;
          const keys = Object.keys(this.metaCache);
          if (keys.length > 200) {
            keys.slice(0, keys.length - 200).forEach(k => delete this.metaCache[k]);
          }
          this.saveStorage('erumi_meta_cache_v2', this.metaCache);
          return meta;
        }
      }
    } catch {
      // Ignore
    }

    return null;
  }

  /* ── Continue Watching & Playback History Core ──────────── */

  recordAnimeHistoryStart(anime, ep, epIndex) {
    if (!anime || !anime.title || !ep) return;
    const epNum = ep.episodeNumber;
    const key = `${anime.title}_ep_${epNum}`;
    const existing = this.history[key];
    this.history[key] = {
      key: key,
      anime: {
        title: anime.title,
        name: anime.name || anime.title,
        year: anime.year,
        index: anime.index || 1,
        mode: anime.mode || 'direct',
        searchQuery: anime.searchQuery,
      },
      episodeNumber: epNum,
      episodeIndex: epIndex,
      currentTime: existing?.currentTime || 0,
      duration: existing?.duration || 0,
      percent: existing?.percent || 0,
      updatedAt: Date.now(),
    };
    this.saveStorage('erumi_history', this.history);
    this.updateHistoryBadge();
    this.renderContinueWatchingShelf();
  }

  saveCurrentPlaybackProgress() {
    if (this._isSwitchingEpisode) return;
    if (!this.currentAnime || !this.currentEpisodes[this.currentEpIndex]) return;
    const curTime = this.videoPlayer.currentTime;
    const dur = this.videoPlayer.duration || 0;
    if (isNaN(curTime) || curTime < 0) return;

    const ep = this.currentEpisodes[this.currentEpIndex];
    const epNum = ep.episodeNumber;
    const key = `${this.currentAnime.title}_ep_${epNum}`;
    const existing = this.history[key];

    // If duration isn't known yet and we already recorded an entry, keep existing progress
    if (dur <= 0 && existing) return;

    this.history[key] = {
      key: key,
      anime: {
        title: this.currentAnime.title,
        name: this.currentAnime.name || this.currentAnime.title,
        year: this.currentAnime.year,
        index: this.currentAnime.index || 1,
        mode: this.currentAnime.mode || 'direct',
        searchQuery: this.currentAnime.searchQuery
      },
      episodeNumber: epNum,
      episodeIndex: this.currentEpIndex,
      currentTime: Math.floor(curTime),
      duration: Math.floor(dur),
      percent: dur > 0 ? Math.min(100, Math.round((curTime / dur) * 100)) : 0,
      updatedAt: Date.now()
    };

    this.saveStorage('erumi_history', this.history);
    this.updateHistoryBadge();
  }

  renderContinueWatchingShelf() {
    if (!this.continueWatchingSection || !this.continueCardsShelf) return;

    const items = Object.values(this.history)
      .filter(item => item && item.anime && item.anime.title)
      .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
      .slice(0, 12);

    if (items.length === 0) {
      this.continueWatchingSection.style.display = 'none';
      return;
    }

    this.continueWatchingSection.style.display = 'block';
    this.continueCardsShelf.innerHTML = '';

    items.forEach(item => {
      const card = document.createElement('div');
      card.className = 'continue-card';

      const dur = Number(item.duration) || 0;
      const cur = Number(item.currentTime) || 0;
      const pct = Math.max(0, Math.min(100, Number(item.percent) || 0));
      const remainSec = Math.max(0, dur - cur);
      const remainText = remainSec > 0
        ? `${Math.ceil(remainSec / 60)}m left`
        : (pct >= 95 ? 'Watched' : (pct > 0 ? `${pct}%` : 'Resume'));
      const itemKey = item.key || `${item.anime.title}_ep_${item.episodeNumber}`;
      const imgId = `continueImg_${String(itemKey).replace(/[^a-zA-Z0-9]/g, '_')}`;

      const safeTitle = escapeHtml(item.anime.title);
      const safeEp = escapeHtml(item.episodeNumber);
      const safeRemain = escapeHtml(remainText);
      const initials = escapeHtml((item.anime.title || 'E').slice(0, 2).toUpperCase());

      card.innerHTML = `
        <div class="continue-card-thumb">
          <div class="continue-thumb-fallback" aria-hidden="true">${initials}</div>
          <img id="${imgId}" alt="${safeTitle}" loading="lazy">
          <span class="continue-ep-tag">EP ${safeEp}</span>
          <button type="button" class="continue-remove-btn" title="Remove from history" aria-label="Remove ${safeTitle} from history">
            <i data-feather="x"></i>
          </button>
          <div class="continue-play-overlay" aria-hidden="true">
            <div class="continue-play-circle">
              <i data-feather="play"></i>
            </div>
          </div>
          <div class="continue-progress-track">
            <div class="continue-progress-bar" style="width: ${pct}%"></div>
          </div>
        </div>
        <div class="continue-card-info">
          <h4 class="continue-card-title" title="${safeTitle}">${safeTitle}</h4>
          <div class="continue-card-meta">
            <span>Episode ${safeEp}</span>
            <span class="continue-card-time">${safeRemain}</span>
          </div>
        </div>
      `;

      card.querySelector('.continue-remove-btn')?.addEventListener('click', (e) => {
        this.removeFromHistory(itemKey, e);
      });

      const openResume = (e) => {
        if (e.target?.closest?.('.continue-remove-btn')) return;
        this.resumeWatching(item);
      };
      card.addEventListener('click', openResume);
      this._bindCardKeyboard(card, openResume);

      this.continueCardsShelf.appendChild(card);

      this.resolveItemArt(item.anime).then((art) => {
        const imgEl = document.getElementById(imgId);
        if (imgEl && (art.banner || art.poster)) {
          this.setCardPoster(imgEl, art.banner || art.poster);
        }
      });
    });

    if (window.feather) feather.replace();
  }

  resumeWatching(item) {
    // Use the stored mode from history to ensure correct anime loading
    const animeObj = {
      title: item.anime.title,
      name: item.anime.name || item.anime.title,
      year: item.anime.year,
      index: 1,
      mode: item.anime.mode || 'direct',
      searchQuery: item.anime.searchQuery
    };
    this.openWatchView(animeObj, item.episodeNumber, item.currentTime);
  }

  removeFromHistory(key, event) {
    if (event) event.stopPropagation();
    delete this.history[key];
    this.saveStorage('erumi_history', this.history);
    this.updateHistoryBadge();
    this.renderContinueWatchingShelf();
    this.showToast('Removed from history.', 'info');
  }

  clearAllHistory() {
    this.history = {};
    this.saveStorage('erumi_history', this.history);
    this.updateHistoryBadge();
    this.renderContinueWatchingShelf();
    this.showToast('Watch history cleared.', 'success');
  }

  showHistoryView() {
    // Separate Watch History page removed; history lives in the Continue Watching shelf on Home (matching Manga).
    this.loadLatest();
    if (this.continueWatchingSection && this.continueWatchingSection.style.display !== 'none') {
      this.continueWatchingSection.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }

  updateHistoryBadge() {
    const count = Object.keys(this.history).length;
    if (this.historyCount) {
      this.historyCount.textContent = count;
      this.historyCount.style.display = count > 0 ? 'inline-flex' : 'none';
    }
  }

  /* ── Dedicated Search Page Controller ──────────────────── */

  _getActiveSearchInput() {
    const isDesktop = window.innerWidth >= 769 && this.searchInput;
    return isDesktop ? this.searchInput : this.searchPageInput;
  }

  showSearchView(initialQuery = '', options = {}) {
    this.hideAllMainViews();
    this.searchView.style.display = 'block';
    this.videoPlayer.pause();
    window.scrollTo({ top: 0, behavior: 'smooth' });

    this.currentMode = 'search';
    this.setActiveNav('search');
    document.title = 'Search Anime — Erumi';

    if (initialQuery) {
      if (this.searchInput && !options.fromHeader) {
        this.searchInput.value = initialQuery;
        if (this.searchClearBtn) this.searchClearBtn.style.display = 'flex';
      }
      if (this.searchPageInput) {
        this.searchPageInput.value = initialQuery;
        if (this.searchPageClearBtn) this.searchPageClearBtn.style.display = 'flex';
      }
      this.performSearch(initialQuery);
    } else {
      const targetInput = this._getActiveSearchInput();
      if (targetInput) {
        setTimeout(() => targetInput.focus(), 100);
      }
    }
  }

  searchByTag(query) {
    this.showSearchView(query);
  }

  clearSearchPage() {
    if (this.searchInput) {
      this.searchInput.value = '';
      if (this.searchClearBtn) this.searchClearBtn.style.display = 'none';
    }
    if (this.searchPageInput) {
      this.searchPageInput.value = '';
      if (this.searchPageClearBtn) this.searchPageClearBtn.style.display = 'none';
    }
    this.currentQuery = '';
    this.searchView?.classList.remove('has-results');
    this.searchResultsHeader.style.display = 'none';
    this.searchResultsGrid.innerHTML = '';
    this.searchEmptyState.style.display = 'none';
  }

  async performSearch(query) {
    if (!query) return;
    this.currentQuery = query;
    const seq = (this._searchSeq = (this._searchSeq || 0) + 1);

    this.searchView?.classList.add('has-results');
    this.searchLoader.style.display = 'flex';
    this.searchLoaderText.textContent = `Searching for "${query}"...`;
    this.searchEmptyState.style.display = 'none';
    this.searchResultsHeader.style.display = 'none';
    this.searchResultsGrid.innerHTML = '';

    try {
      const res = await fetch(`${this.apiUrl}/api/search?q=${encodeURIComponent(query)}`);
      const json = await res.json();
      if (seq !== this._searchSeq) return;
      this.searchLoader.style.display = 'none';

      if (json.success && json.data && json.data.results) {
        const list = json.data.results;
        this.searchResultsHeader.style.display = 'flex';
        this.searchResultsTitle.textContent = `Results for "${query}"`;
        this.searchResultsCount.textContent = `${list.length} titles found`;

        if (list.length === 0) {
          this.searchEmptyState.style.display = 'flex';
          this.searchEmptyTitle.textContent = `No anime found for "${query}"`;
        } else {
          this.renderSearchResultsGrid(list);
        }
      } else {
        this.searchEmptyState.style.display = 'flex';
        this.searchEmptyTitle.textContent = 'Search returned no results';
      }
    } catch (e) {
      if (seq !== this._searchSeq) return;
      this.searchLoader.style.display = 'none';
      this.searchEmptyState.style.display = 'flex';
      this.searchEmptyTitle.textContent = 'Search Error';
      this.searchEmptyMessage.textContent = e.message;
    }
  }

  renderSearchResultsGrid(list) {
    this.searchResultsGrid.innerHTML = '';
    list.forEach((item, index) => {
      const card = document.createElement('div');
      card.className = 'anime-card';

      const epText = item.episodes ? `${item.episodes} EPS` : 'HD';
      const yearText = item.year ? `${item.year}` : '';
      const initials = (item.title || 'A').slice(0, 2).toUpperCase();
      const safeTitle = escapeHtml(item.title);

      card.innerHTML = `
        <div class="card-poster">
          <div class="card-placeholder-fallback">
            <div class="fallback-initials">${escapeHtml(initials)}</div>
            <div class="fallback-sub">Erumi</div>
          </div>
          <img id="srchPoster_${index}" alt="${safeTitle}" loading="lazy">
          <span class="card-badge">${escapeHtml(epText)}</span>
          <div class="card-overlay">
            <div class="card-play-btn">
              <i data-feather="play"></i>
            </div>
          </div>
        </div>
        <div class="card-info">
          <h4 class="card-title" title="${safeTitle}">${safeTitle}</h4>
          <div class="card-meta">
            <span>${escapeHtml(yearText)}</span>
            <span>#${escapeHtml(item.index || index + 1)}</span>
          </div>
        </div>
      `;

      const openSearchItem = () => {
        const animeObj = {
          ...item,
          mode: 'search',
          index: item.index || (index + 1),
          searchQuery: this.currentQuery
        };
        this.openWatchView(animeObj, 0);
      };
      card.addEventListener('click', openSearchItem);
      this._bindCardKeyboard(card, openSearchItem);

      this.searchResultsGrid.appendChild(card);

      // Posters from Yorumi / AllAnime catalog
      this.resolveItemPoster(item).then((poster) => {
        if (poster) {
          const imgEl = document.getElementById(`srchPoster_${index}`);
          this.setCardPoster(imgEl, poster);
        }
      });
    });

    if (window.feather) feather.replace();
  }

  /* ── View Navigation ──────────────────────────────────── */

  showBrowseView() {
    this.hideAllMainViews();
    this.browseView.style.display = 'block';
    this.videoPlayer.pause();
    window.scrollTo({ top: 0, behavior: 'smooth' });
    this.updateMobileNav('home');
    if (this.currentMode === 'latest') {
      this.renderContinueWatchingShelf();
    }
  }

  goBackFromWatch() {
    if (this.videoPlayer) this.videoPlayer.pause();
    this.stopActiveTimers();
    const prev = this._lastViewBeforeWatch;
    this._lastViewBeforeWatch = null;

    if (prev && prev.mode === 'search') {
      this.hideAllMainViews();
      this.searchView.style.display = 'block';
      this.currentMode = 'search';
      this.setActiveNav('search');
      document.title = 'Search Anime — Erumi';
      window.scrollTo({ top: prev.scrollY || 0, behavior: 'auto' });
      return;
    }
    if (prev && prev.mode === 'library') {
      this.showLibrary(prev.libraryFilter || this._libraryFilter || 'all');
      window.scrollTo({ top: prev.scrollY || 0, behavior: 'auto' });
      return;
    }
    if (prev && prev.mode === 'genre' && prev.genre) {
      this.showBrowseView();
      this.currentMode = 'genre';
      this.setActiveNav('latest');
      document.title = `${prev.genre} Anime — Erumi`;
      window.scrollTo({ top: prev.scrollY || 0, behavior: 'auto' });
      return;
    }
    this.showBrowseView();
    this.setActiveNav(this.currentMode || 'latest');
    document.title = 'Erumi — Anime & Manga';
    if (prev && typeof prev.scrollY === 'number') {
      window.scrollTo({ top: prev.scrollY, behavior: 'auto' });
    }
  }

  async openWatchView(anime, targetEpIdentifier = 0, resumeTime = null) {
    // Capture caller view so Back returns where the user came from
    if (this.watchView?.style.display === 'none') {
      this._lastViewBeforeWatch = {
        mode: this.currentMode,
        genre: this._currentGenre || null,
        libraryFilter: this._libraryFilter || 'all',
        scrollY: window.scrollY || 0,
      };
    }

    // Increment session token — any in-flight fetch from a previous openWatchView
    // call that resolves later will see a mismatched token and discard its result.
    const sessionId = (this._watchSessionId = (this._watchSessionId || 0) + 1);

    this.currentAnime = anime;

    this.hideAllMainViews();
    this.watchView.style.display = 'block';
    this.setActiveNav('watch');
    document.title = `${anime.title} — Erumi`;
    window.scrollTo({ top: 0, behavior: 'smooth' });

    // Update Details
    this.watchBreadcrumbAnime.textContent = anime.title;
    this.watchAnimeTitle.textContent = anime.title;
    this.watchAnimeSub.textContent = anime.name || anime.englishName || 'Anime Streaming';
    this.watchYearBadge.textContent = anime.year ? `${anime.year}` : 'Latest';
    this.watchQualityBadge.textContent = 'HD 1080p';
    this.watchScoreBadge.style.display = 'none';
    this.watchAnimeDesc.textContent = anime.name ? `Original title: ${anime.name}. High quality stream with sub/dub options.` : 'Instant high-definition streaming on Erumi.';

    this.updateSaveButtonState();
    this.syncSubDubButton();
    this.loadFranchiseSwitcher(anime);

    // Fix 6: Start episode fetch immediately — don't block on metadata (AniList can be slow/rate-limited)
    // Both run in parallel; meta is applied to the episode filter once both settle.
    const metaPromise = this.fetchAnimeMetadata(anime.title, anime.year);
    metaPromise.then(meta => {
      if (this._watchSessionId !== sessionId) return; // stale — user opened a different anime
      if (meta) {
        if (meta.score) {
          if (this.watchScoreText) this.watchScoreText.textContent = meta.score;
          this.watchScoreBadge.style.display = 'inline-flex';
        }
        if (meta.desc) {
          this.watchAnimeDesc.textContent = meta.desc;
        }
      }
    });

    // Fetch and render verified available episode list — passes null for meta initially;
    // the meta filter inside fetchEpisodesForWatchView will be skipped and episodes render immediately.
    await this.fetchEpisodesForWatchView(anime, targetEpIdentifier, resumeTime, null, sessionId);
  }

  async fetchEpisodesForWatchView(anime, targetEpIdentifier = 0, resumeTime = null, meta = null, sessionId = null) {
    this.sidebarEpisodesList.innerHTML = '<div class="spinner" style="margin: 40px auto;"></div>';
    this.sidebarEpCount.textContent = 'Checking available aired episodes...';

    const params = this.buildAnimeApiParams(anime);

    try {
      const res = await fetch(`${this.apiUrl}/api/episodes?${params.toString()}`, {
        signal: timeoutSignal(30000) // Fix 3: 30s cap so sidebar spinner can't hang forever
      });
      const json = await res.json();
      
      if (json.success && json.data && json.data.episodes && json.data.episodes.length > 0) {
        const rawEps = json.data.episodes;
        
        let validEps = rawEps
          .filter(ep => ep && ep.episodeNumber !== undefined && ep.episodeNumber !== null && String(ep.episodeNumber).trim() !== '')
          .map(ep => ({
            ...ep,
            episodeNumber: String(ep.episodeNumber).trim(),
            numVal: parseFloat(ep.episodeNumber) || 0
          }));

        // Sort ascending numerically
        validEps.sort((a, b) => a.numVal - b.numVal);

        // Deduplicate
        const seen = new Set();
        validEps = validEps.filter(ep => {
          if (seen.has(ep.episodeNumber)) return false;
          seen.add(ep.episodeNumber);
          return true;
        });

        // Strict Airing Verification: Filter out un-aired / future / placeholder episodes
        let maxAired = null;
        if (meta && typeof meta.maxAiredEpisode === 'number' && meta.maxAiredEpisode > 0) {
          maxAired = meta.maxAiredEpisode;
        } else if (meta && meta.nextAiringEpisode && typeof meta.nextAiringEpisode.episode === 'number') {
          maxAired = meta.nextAiringEpisode.episode - 1;
        } else if (meta && meta.status === 'NOT_YET_RELEASED') {
          maxAired = 0;
        }

        if (maxAired !== null && maxAired >= 0) {
          const filtered = validEps.filter(ep => ep.numVal <= (maxAired + 0.5));
          if (filtered.length > 0 || (meta && meta.status === 'NOT_YET_RELEASED')) {
            validEps = filtered;
          }
        }

        // Guard: if user navigated to a different anime while this fetch was in-flight, discard
        if (sessionId !== null && this._watchSessionId !== sessionId) return;

        this.currentEpisodes = validEps;

        if (this.currentEpisodes.length === 0) {
          this.showUpcomingState(anime.title, meta ? meta.nextAiringEpisode : null);
          return;
        }

        const firstEp = this.currentEpisodes[0].episodeNumber;
        const lastEp = this.currentEpisodes[this.currentEpisodes.length - 1].episodeNumber;
        this.sidebarEpCount.textContent = `${this.currentEpisodes.length} Aired Episodes (Ep ${firstEp} – ${lastEp})`;

        // Find which episode index to start
        let epIdx = 0;
        if (targetEpIdentifier !== undefined && targetEpIdentifier !== null) {
          const match = this.currentEpisodes.findIndex(e => String(e.episodeNumber) === String(targetEpIdentifier));
          if (match >= 0) {
            epIdx = match;
          } else if (typeof targetEpIdentifier === 'number' && targetEpIdentifier < this.currentEpisodes.length) {
            epIdx = targetEpIdentifier;
          }
        }

        this.renderSidebarEpisodeList(this.currentEpisodes);
        this.playEpisode(epIdx, resumeTime);
      } else {
        if (sessionId !== null && this._watchSessionId !== sessionId) return;
        this.showUpcomingState(anime.title, meta ? meta.nextAiringEpisode : null);
      }
    } catch (e) {
      if (sessionId !== null && this._watchSessionId !== sessionId) return;
      this.sidebarEpisodesList.innerHTML = `<p style="color: var(--danger); padding: 16px;">Episode fetch error: ${escapeHtml(e.message)}</p>`;
      this.sidebarEpCount.textContent = 'Error';
    }
  }

  renderSidebarEpisodeList(episodes, activeChunkIndex = (this._currentEpChunk || 0), chunkSize = 50) {
    if (!episodes || episodes.length === 0) {
      this.sidebarEpisodesList.innerHTML = '<p style="color: var(--warning); padding: 16px;">No episodes available.</p>';
      this.epRangeTabs.innerHTML = '';
      return;
    }

    this._currentEpChunk = activeChunkIndex;
    const total = episodes.length;
    this.renderRangeTabs(episodes, activeChunkIndex, chunkSize);

    let displayEps = episodes;
    if (total > chunkSize) {
      const startIdx = activeChunkIndex * chunkSize;
      const endIdx = Math.min(startIdx + chunkSize, total);
      displayEps = episodes.slice(startIdx, endIdx);
    }

    this.sidebarEpisodesList.innerHTML = '';
    displayEps.forEach((ep) => {
      const num = ep.episodeNumber;
      const key = `${this.currentAnime.title}_ep_${num}`;
      const isWatched = !!this.history[key];
      const isCurrent = (this.currentEpisodes[this.currentEpIndex]?.episodeNumber === num);
      const isUnavailable = ep.unavailable === true;

      const card = document.createElement('div');
      card.className = `sidebar-ep-card ${isCurrent ? 'active' : ''} ${isUnavailable ? 'unavailable' : ''}`;
      card.id = `epCard_${num}`;

      let statusTag = 'Available';
      if (isUnavailable) statusTag = 'Stream Error';
      else if (isCurrent) statusTag = 'Now Playing';
      else if (isWatched) statusTag = 'Watched';

            // Progress bar from watch history
      const histEntry = this.history[key];
      let progressBarHtml = '';
      if (histEntry && histEntry.duration > 0) {
        const pct = Math.min(100, Math.round((histEntry.currentTime / histEntry.duration) * 100));
        progressBarHtml = `<div class="ep-progress-bar-track"><div class="ep-progress-bar-fill" style="width:${pct}%"></div></div>`;
      }

      card.innerHTML = `
        <div class="sidebar-ep-left">
          <div class="ep-index-badge">${escapeHtml(num)}</div>
          <div class="ep-meta-wrap">
            <span class="ep-name">Episode ${escapeHtml(num)}</span>
            <span class="ep-status-tag">${escapeHtml(statusTag)}</span>
          </div>
        </div>
        <div class="sidebar-ep-right">
          ${isCurrent ? `
            <div class="sound-wave">
              <span></span><span></span><span></span>
            </div>
          ` : `<i data-feather="${isUnavailable ? 'alert-circle' : 'play'}" style="width: 16px; height: 16px; color: ${isUnavailable ? 'var(--danger)' : 'var(--text-dim)'}"></i>`}
        </div>
        ${progressBarHtml}
      `;

      card.addEventListener('click', () => {
        const epIdx = this.currentEpisodes.findIndex(e => String(e.episodeNumber) === String(num));
        if (epIdx >= 0) this.playEpisode(epIdx);
      });

      this.sidebarEpisodesList.appendChild(card);
    });

    if (window.feather) feather.replace();
  }

  renderRangeTabs(episodes, activeChunkIndex, size) {
    this.epRangeTabs.innerHTML = '';
    const total = Array.isArray(episodes) ? episodes.length : (typeof episodes === 'number' ? episodes : 0);
    if (total <= size) return;

    const numChunks = Math.ceil(total / size);
    for (let c = 0; c < numChunks; c++) {
      const startIdx = c * size;
      const endIdx = Math.min(startIdx + size - 1, total - 1);
      const startEp = Array.isArray(episodes) ? episodes[startIdx]?.episodeNumber || (startIdx + 1) : (startIdx + 1);
      const endEp = Array.isArray(episodes) ? episodes[endIdx]?.episodeNumber || (endIdx + 1) : (endIdx + 1);

      const tab = document.createElement('button');
      tab.className = `range-tab ${c === activeChunkIndex ? 'active' : ''}`;
      tab.textContent = `${startEp} - ${endEp}`;
      tab.addEventListener('click', () => {
        this.renderSidebarEpisodeList(this.currentEpisodes, c, size);
      });
      this.epRangeTabs.appendChild(tab);
    }
  }

  jumpToEpisode() {
    const rawVal = this.epJumpInput.value.trim();
    if (!rawVal || !this.currentEpisodes || this.currentEpisodes.length === 0) return;
    const matchIdx = this.currentEpisodes.findIndex(e => 
      String(e.episodeNumber).toLowerCase() === rawVal.toLowerCase() ||
      parseFloat(e.episodeNumber) === parseFloat(rawVal)
    );
    if (matchIdx >= 0) {
      const chunkSize = 50;
      const chunkIdx = Math.floor(matchIdx / chunkSize);
      this.renderSidebarEpisodeList(this.currentEpisodes, chunkIdx, chunkSize);
      this.playEpisode(matchIdx);
    } else {
      const firstEp = this.currentEpisodes[0].episodeNumber;
      const lastEp = this.currentEpisodes[this.currentEpisodes.length - 1].episodeNumber;
      this.showToast(`Episode ${rawVal} is not available yet. (Available: ${firstEp} – ${lastEp})`, 'error');
    }
  }

  /* ── Video Streaming Core ──────────────────────────────── */

  async playEpisode(epIndex, explicitResumeTime = null) {
    if (!this.currentAnime || !this.currentEpisodes[epIndex]) return;

    // Immediately stop and detach the old video to prevent any timeupdate events
    // from saving old timestamps under the new episode's key
    this._isSwitchingEpisode = true;
    if (this.videoPlayer) {
      this.videoPlayer.pause();
      this.videoPlayer.currentTime = 0;
    }
    if (this.hls) {
      this.hls.destroy();
      this.hls = null;
    }

    this.currentEpIndex = epIndex;
    const ep = this.currentEpisodes[epIndex];
    const epNum = ep.episodeNumber;

    // Immediately record episode in Continue Watching history (copying Manga's instant history save)
    this.recordAnimeHistoryStart(this.currentAnime, ep, epIndex);

    // Capture a play-request token. If the user clicks another episode before this
    // fetch resolves, _playRequestId will have changed and we discard the stale response.
    const playId = (this._playRequestId = (this._playRequestId || 0) + 1);

    // Update UI headers
    this.watchBreadcrumbEp.textContent = `Episode ${epNum}`;
    this.watchEpBadge.textContent = `Episode ${epNum}`;
    this.videoLoader.style.display = 'flex';
    this.videoStatusText.textContent = `Resolving Episode ${epNum}...`;

    // Re-render sidebar to highlight active playing episode in the appropriate chunk tab
    const targetChunk = Math.floor(epIndex / 50);
    this._currentEpChunk = targetChunk;
    this.renderSidebarEpisodeList(this.currentEpisodes, targetChunk);

    // Scroll active episode into view
    setTimeout(() => {
      const activeEl = document.getElementById(`epCard_${epNum}`);
      if (activeEl) {
        activeEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    }, 100);

    const params = this.buildAnimeApiParams(this.currentAnime, { episode: epNum });

    try {
      const res = await fetch(`${this.apiUrl}/api/stream?${params.toString()}`, {
        signal: timeoutSignal(45000) // Fix 2: 45s hard cap — server waterfall can run up to 90s without this
      });
      const json = await res.json();

      // Discard if a newer episode click happened while this was fetching
      if (this._playRequestId !== playId) return;

      if (json.success && json.data && json.data.episodes && json.data.episodes[0] && json.data.episodes[0].url) {
        const rawStreamUrl = json.data.episodes[0].url;
        const streamMeta = json.data.episodes[0].stream || {};
        const referer = streamMeta.referer || '';
        const subtitles = streamMeta.subtitles || json.data.episodes[0].subtitles || [];

        ep.unavailable = false;
        this.hideInPlayerError();
        this._startSkipIntroWatcher();
        const proxiedUrl = `${this.apiUrl}/api/proxy?url=${encodeURIComponent(rawStreamUrl)}&referer=${encodeURIComponent(referer)}`;
        this.initVideoPlayer(proxiedUrl, explicitResumeTime, subtitles, referer);
        this.showToast(`Now Streaming: Episode ${epNum}`, 'success');
      } else {
        // Fix 1: Always hide loader on failure so spinner never gets permanently stuck
        this.videoLoader.style.display = 'none';
        // Fix 5: Reset switching flag so episode clicks work correctly after a failure
        this._isSwitchingEpisode = false;
        ep.unavailable = true;
        this.renderSidebarEpisodeList(this.currentEpisodes);
        const err = (json && json.error) ? json.error : `Episode ${epNum} stream could not be loaded. Please try again or select another server.`;
        this.videoStatusText.textContent = err;
        this.showInPlayerError(err);
        this.showToast(err, 'error');
      }
    } catch (e) {
      if (this._playRequestId !== playId) return; // stale error from a superseded request
      this.videoLoader.style.display = 'none';
      this._isSwitchingEpisode = false;
      ep.unavailable = true;
      this.renderSidebarEpisodeList(this.currentEpisodes);
      this.videoStatusText.textContent = `Stream Error: ${e.message}`;
      this.showInPlayerError(`Stream Error: ${e.message}`);
      this.showToast(`Stream load error: ${e.message}`, 'error');
    }
  }

  initVideoPlayer(streamUrl, explicitResumeTime = null, subtitles = [], referer = '') {
    this.videoLoader.style.display = 'none';
    this._hlsNetworkRetries = 0; // Fix 4b: Reset retry counter for each new episode
    if (this.hls) {
      this.hls.destroy();
      this.hls = null;
    }

    // Reset timestamp to 0 before loading new source.
    this.videoPlayer.currentTime = 0;

    // Enable cross-origin for subtitle tracks
    this.videoPlayer.crossOrigin = 'anonymous';

    // Setup and attach subtitles
    this.setupSubtitles(subtitles, referer);

    if (Hls.isSupported()) {
      this.hls = new Hls({
        enableWorker: true,
        lowLatencyMode: false,
        enableWebVTT: false,
        subtitleDisplay: false,
        maxBufferLength: 30,
        maxMaxBufferLength: 60,
        maxBufferSize: 60 * 1000 * 1000,
        maxBufferHole: 0.5,
        highBufferWatchdogPeriod: 2,
        nudgeOffset: 0.1,
        nudgeMaxRetry: 5,
        // Fix 13e: Match fragLoadingTimeOut to the proxy's upstream timeout (60 s).
        // AniDB segments are ~440 KB routed through a localhost proxy, so 25 s was
        // too short — HLS.js was timing out before the proxy could finish streaming.
        fragLoadingTimeOut: 60000,
        manifestLoadingTimeOut: 20000,
        levelLoadingTimeOut: 20000,
        // Fix 13f: Let HLS.js retry fragment loads internally with exponential back-off
        // before escalating to a fatal NETWORK_ERROR. Previously 0 built-in retries meant
        // every transient timeout immediately became fatal and hit our manual startLoad() loop.
        fragLoadingMaxRetry: 4,
        fragLoadingRetryDelay: 1000,
        fragLoadingMaxRetryTimeout: 8000,
        manifestLoadingMaxRetry: 2,
        levelLoadingMaxRetry: 4,
      });
      this.hls.loadSource(streamUrl);
      this.hls.attachMedia(this.videoPlayer);
      this.hls.on(Hls.Events.MANIFEST_PARSED, () => {
        this.resumePlayback(explicitResumeTime);
      });
      this.hls.on(Hls.Events.ERROR, (event, data) => {
        if (data.fatal) {
          switch (data.type) {
            case Hls.ErrorTypes.NETWORK_ERROR:
              this._hlsNetworkRetries = (this._hlsNetworkRetries || 0) + 1;
              if (this._hlsNetworkRetries === 1) {
                console.warn(`[Erumi] HLS Network error (attempt 1/3), reloading source...`, data);
                this.hls.stopLoad();
                this.hls.loadSource(streamUrl);
                this.hls.startLoad();
              } else if (this._hlsNetworkRetries === 2) {
                console.warn('[Erumi] HLS Network error (attempt 2/3), re-resolving fresh stream URL...', data);
                const resumeAt = this.videoPlayer?.currentTime || explicitResumeTime || null;
                this.playEpisode(this.currentEpIndex, resumeAt);
              } else {
                console.error('[Erumi] HLS Network error: max retries (3) exceeded. Giving up.', data);
                this._hlsNetworkRetries = 0;
                this.hls.destroy();
                this.hls = null;
                this.videoStatusText.textContent = 'Stream unavailable. Please re-select the episode or try again.';
                this.videoLoader.style.display = 'none';
                this.showInPlayerError('Stream connection lost after 3 retries.');
                this.showToast('Stream failed after 3 retries. Please re-select the episode.', 'error');
              }
              break;
            case Hls.ErrorTypes.MEDIA_ERROR:
              console.warn('[Erumi] HLS Media error, attempting recovery...', data);
              this.hls.recoverMediaError();
              break;
            default:
              console.error('[Erumi] Fatal unrecoverable HLS error:', data);
              this.hls.destroy();
              this.hls = null;
              this.showToast('Playback stream error. Please re-select episode.', 'warning');
              break;
          }
        } else if (data.details === 'bufferStalledError') {
          if (this.videoPlayer && !this.videoPlayer.paused) {
            this.videoPlayer.currentTime += 0.1;
          }
        }
      });
    } else {
      this.videoPlayer.src = streamUrl;
      this.videoPlayer.addEventListener('loadedmetadata', () => {
        this.resumePlayback(explicitResumeTime);
      }, { once: true });
    }
  }

  resumePlayback(explicitResumeTime = null) {
    if (explicitResumeTime !== null && explicitResumeTime > 3) {
      this.videoPlayer.currentTime = explicitResumeTime;
    } else if (this.currentAnime && this.currentEpisodes[this.currentEpIndex]) {
      const epNum = this.currentEpisodes[this.currentEpIndex].episodeNumber;
      const key = `${this.currentAnime.title}_ep_${epNum}`;
      const saved = this.history[key];
      if (saved && saved.currentTime > 5 && saved.currentTime < (saved.duration - 20)) {
        this.videoPlayer.currentTime = saved.currentTime;
      }
    }
    // Done switching, re-apply chosen playback speed and allow normal timeupdate progress saving
    this._isSwitchingEpisode = false;
    if (this.videoPlayer && this._playbackRate) {
      this.videoPlayer.playbackRate = this._playbackRate;
    }
    const playPromise = this.videoPlayer.play();
    if (playPromise !== undefined) {
      playPromise.catch(() => {
        this.videoLoader.style.display = 'none';
      });
    }
  }

  parseWebVTT(vttText) {
    const cues = [];
    if (!vttText || typeof vttText !== 'string') return cues;

    const parseTime = (timeStr) => {
      if (!timeStr) return null;
      const clean = timeStr.trim().split(/\s+/)[0];
      const parts = clean.split(':');
      let hours = 0, minutes = 0, seconds = 0;
      if (parts.length === 3) {
        hours = parseFloat(parts[0]) || 0;
        minutes = parseFloat(parts[1]) || 0;
        seconds = parseFloat(parts[2].replace(',', '.')) || 0;
      } else if (parts.length === 2) {
        minutes = parseFloat(parts[0]) || 0;
        seconds = parseFloat(parts[1].replace(',', '.')) || 0;
      } else {
        return null;
      }
      return (hours * 3600) + (minutes * 60) + seconds;
    };

    const lines = vttText.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
    let i = 0;

    while (i < lines.length) {
      const line = lines[i].trim();
      if (line.includes('-->')) {
        const arrowParts = line.split('-->');
        const start = parseTime(arrowParts[0]);
        const end = parseTime(arrowParts[1]);

        i++;
        const textLines = [];
        while (i < lines.length && lines[i].trim() !== '') {
          textLines.push(lines[i].trim());
          i++;
        }

        if (start !== null && end !== null && textLines.length > 0) {
          const cleanText = textLines.join('\n')
            .replace(/<[^>]+>/g, '')
            .trim();
          if (cleanText) {
            cues.push({ start, end, text: cleanText });
          }
        }
      } else {
        i++;
      }
    }

    return cues;
  }

  async loadSubtitleCues(srcUrl) {
    const seq = (this._subSeq = (this._subSeq || 0) + 1);
    this.subtitleCues = [];
    if (!srcUrl) return;
    try {
      const res = await fetch(srcUrl);
      if (seq !== this._subSeq) return;
      if (!res.ok) {
        console.warn('[Erumi] Failed to fetch subtitle track:', res.status);
        return;
      }
      const vttText = await res.text();
      if (seq !== this._subSeq) return;
      this.subtitleCues = this.parseWebVTT(vttText);
      console.log(`[Erumi] Successfully parsed ${this.subtitleCues.length} subtitle cues`);
    } catch (err) {
      if (seq !== this._subSeq) return;
      console.warn('[Erumi] Error loading subtitle track:', err);
    }
  }

  updateSubtitleOverlay() {
    if (!this.videoPlayer || !this.videoSubtitlesOverlay) return;

    const isDirectVideoFs = (document.fullscreenElement === this.videoPlayer) ||
                            (document.webkitFullscreenElement === this.videoPlayer) ||
                            (this.videoPlayer && this.videoPlayer.webkitDisplayingFullscreen);

    if (isDirectVideoFs) {
      this.videoSubtitlesOverlay.style.display = 'none';
      return;
    }

    if (!this.subtitleCues || this.subtitleCues.length === 0 || this.activeSubtitleTrackIndex === -1) {
      this.videoSubtitlesOverlay.style.display = 'none';
      this.videoSubtitlesOverlay.innerHTML = '';
      return;
    }

    const t = this.videoPlayer.currentTime;
    const activeCues = this.subtitleCues.filter(c => t >= c.start && t <= c.end && c.text);

    if (activeCues.length > 0) {
      const formatted = activeCues.map(c =>
        c.text
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/\n/g, '<br>')
      ).join('<br>');

      this.videoSubtitlesOverlay.innerHTML = `<span class="video-subtitles-text">${formatted}</span>`;
      this.videoSubtitlesOverlay.style.display = 'flex';
    } else {
      this.videoSubtitlesOverlay.style.display = 'none';
      this.videoSubtitlesOverlay.innerHTML = '';
    }
  }

  setupSubtitles(subtitles, referer) {
    if (!this.videoPlayer) return;

    // Reset overlay & state
    this.subtitleCues = [];
    this.activeSubtitleTrackIndex = -1;
    if (this.videoSubtitlesOverlay) {
      this.videoSubtitlesOverlay.style.display = 'none';
      this.videoSubtitlesOverlay.innerHTML = '';
    }

    // Remove existing HTML5 track elements
    const oldTracks = this.videoPlayer.querySelectorAll('track');
    oldTracks.forEach(t => t.remove());

    if (!Array.isArray(subtitles) || subtitles.length === 0) {
      if (this.subtitleSelectWrap) this.subtitleSelectWrap.style.display = 'none';
      return;
    }

    // Filter valid subtitle objects with src, file, or url
    const validSubs = subtitles.filter(s => !!(s && (s.src || s.file || s.url)));
    if (validSubs.length === 0) {
      if (this.subtitleSelectWrap) this.subtitleSelectWrap.style.display = 'none';
      return;
    }

    if (this.subtitleSelectWrap) this.subtitleSelectWrap.style.display = 'inline-flex';

    // Prioritize English / default tracks first (word-boundary safe so "french"/"armenian" don't match)
    const isEnglishSub = (sub) => {
      const lbl = String(sub.label || '').toLowerCase();
      const lng = String(sub.lang || '').toLowerCase();
      return /\b(en|eng|english)\b/.test(lbl) || /^en([-_]|$)/.test(lng) || lng === 'eng';
    };
    const sortedSubs = [...validSubs].sort((a, b) => {
      if (a.default && !b.default) return -1;
      if (!a.default && b.default) return 1;
      const aIsEn = isEnglishSub(a);
      const bIsEn = isEnglishSub(b);
      if (aIsEn && !bIsEn) return -1;
      if (!aIsEn && bIsEn) return 1;
      return 0;
    });

    this.currentSubtitles = sortedSubs;

    if (this.subtitleSelect) {
      this.subtitleSelect.innerHTML = '<option value="off">Subs: Off</option>';
    }

    // Choose default track index ONCE before building <track>/<option> elements
    let defaultTrackIndex = sortedSubs.findIndex(s => s.default);
    if (defaultTrackIndex < 0) defaultTrackIndex = sortedSubs.findIndex(isEnglishSub);
    if (defaultTrackIndex < 0) defaultTrackIndex = 0;

    sortedSubs.forEach((sub, idx) => {
      const label = sub.label || sub.lang || `Track ${idx + 1}`;
      const lang = (sub.lang || 'en').toLowerCase();
      const rawSrc = sub.src || sub.file || sub.url;
      const proxiedSrc = `${this.apiUrl}/api/proxy?url=${encodeURIComponent(rawSrc)}&referer=${encodeURIComponent(referer)}`;
      sub._proxiedSrc = proxiedSrc;

      const track = document.createElement('track');
      track.kind = 'subtitles';
      track.label = label;
      track.srclang = lang;
      track.src = proxiedSrc;
      if (idx === defaultTrackIndex) track.default = true;
      this.videoPlayer.appendChild(track);

      if (this.subtitleSelect) {
        const opt = document.createElement('option');
        opt.value = String(idx);
        opt.textContent = `Subs: ${label}`;
        if (idx === defaultTrackIndex) opt.selected = true;
        this.subtitleSelect.appendChild(opt);
      }
    });

    if (this.subtitleSelect) {
      this.subtitleSelect.value = String(defaultTrackIndex);
    }

    // Immediately load active track cues into the custom overlay engine
    this.activeSubtitleTrackIndex = defaultTrackIndex;
    if (sortedSubs[defaultTrackIndex]) {
      this.loadSubtitleCues(sortedSubs[defaultTrackIndex]._proxiedSrc);
    }

    if (window.feather) feather.replace();

    // Synchronize subtitle display mode: hide native tracks in windowed / container fullscreen,
    // only show them if browser enters direct <video> fullscreen.
    this.syncSubtitleDisplayMode();
    this.videoPlayer.addEventListener('loadedmetadata', () => this.syncSubtitleDisplayMode(), { once: true });
    this.videoPlayer.addEventListener('play', () => this.syncSubtitleDisplayMode(), { once: true });
  }

  onSubtitleChange(val) {
    if (!this.videoPlayer) return;

    if (val === 'off') {
      this.activeSubtitleTrackIndex = -1;
      this.subtitleCues = [];
      if (this.videoSubtitlesOverlay) {
        this.videoSubtitlesOverlay.style.display = 'none';
        this.videoSubtitlesOverlay.innerHTML = '';
      }
      const textTracks = this.videoPlayer.textTracks;
      if (textTracks) {
        for (let i = 0; i < textTracks.length; i++) {
          textTracks[i].mode = 'disabled';
        }
      }
      this.showToast('Subtitles disabled', 'info');
      return;
    }

    const idx = parseInt(val, 10);
    if (isNaN(idx) || idx < 0 || !this.currentSubtitles || !this.currentSubtitles[idx]) return;

    this.activeSubtitleTrackIndex = idx;
    const targetSub = this.currentSubtitles[idx];
    if (targetSub && targetSub._proxiedSrc) {
      this.loadSubtitleCues(targetSub._proxiedSrc);
    }

    this.syncSubtitleDisplayMode();

    const activeLabel = targetSub.label || targetSub.lang || `Track ${idx + 1}`;
    this.showToast(`Subtitles: ${activeLabel}`, 'success');
  }

  playPrevEpisode() {
    if (this.currentEpIndex > 0) {
      this.playEpisode(this.currentEpIndex - 1);
    } else {
      this.showToast('This is the first available episode.', 'info');
    }
  }

  playNextEpisode() {
    if (this.currentEpIndex < this.currentEpisodes.length - 1) {
      this.playEpisode(this.currentEpIndex + 1);
    } else {
      this.showToast('Reached the latest available episode.', 'info');
    }
  }

  async launchInMpv() {
    if (!this.currentAnime || !this.currentEpisodes[this.currentEpIndex]) return;
    const epNum = this.currentEpisodes[this.currentEpIndex].episodeNumber;
    
    this.showToast(`Launching Episode ${epNum} in native MPV...`, 'info');
    const params = this.buildAnimeApiParams(this.currentAnime, { episode: epNum });

    try {
      const res = await fetch(`${this.apiUrl}/api/play-mpv?${params.toString()}`);
      const json = await res.json();
      if (json.success) {
        this.showToast(`Playing Episode ${epNum} in MPV!`, 'success');
      } else {
        this.showToast(`MPV launch failed: ${json.error}`, 'error');
      }
    } catch (e) {
      this.showToast(`Error: ${e.message}`, 'error');
    }
  }

  /* ── Feed & Browse Core with Real Posters ──────────────── */

  showLoader(text = 'Loading anime...') {
    if (this.loaderText) this.loaderText.textContent = text;
    if (this.loader) this.loader.style.display = 'none';
    if (this.errorState) this.errorState.style.display = 'none';
    if (this.animeGrid) {
      this.animeGrid.style.display = 'grid';
      this.animeGrid.setAttribute('aria-busy', 'true');
      this.animeGrid.innerHTML = Array.from({ length: 12 }, () => `
        <div class="skeleton-card" aria-hidden="true">
          <div class="skeleton-poster"></div>
          <div class="skeleton-body">
            <div class="skeleton-line"></div>
            <div class="skeleton-line short"></div>
          </div>
        </div>
      `).join('');
    }
  }

  hideLoader() {
    if (this.loader) this.loader.style.display = 'none';
    if (this.animeGrid) this.animeGrid.removeAttribute('aria-busy');
  }

  showEmptyState(title, msg, actionsHtml = '') {
    this.hideLoader();
    if (this.animeGrid) this.animeGrid.style.display = 'none';
    if (this.errorState) {
      this.errorState.style.display = 'flex';
      if (this.errorTitle) this.errorTitle.textContent = title;
      if (this.errorMessage) this.errorMessage.textContent = msg;
      if (this.emptyActions) this.emptyActions.innerHTML = actionsHtml;
    }
  }

  showError(msg) {
    this.showEmptyState(
      'Something went wrong',
      msg,
      `<button type="button" class="btn btn-primary" onclick="app.retryLastAction()">Retry</button>`
    );
  }

  setActiveNav(tab) {
    const normTab = (tab === 'watchlist' || tab === 'saved') ? 'library' : tab;
    document.querySelectorAll('.nav-btn').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.tab === normTab);
    });
    const pillIdMap = { latest: 'pillLatest', home: 'pillLatest', library: 'pillLibrary' };
    const targetPill = pillIdMap[normTab] || `pill${normTab.charAt(0).toUpperCase() + normTab.slice(1)}`;
    document.querySelectorAll('.pill').forEach(pill => {
      pill.classList.toggle('active', pill.id === targetPill);
    });
    this.updateMobileNav(normTab);
    if (window.yorumiShell && typeof window.yorumiShell.syncActiveTab === 'function') {
      window.yorumiShell.syncActiveTab(normTab);
    }
  }

  updateMobileNav(tab) {
    const map = {
      latest: 'mobNavHome',
      home: 'mobNavHome',
      genre: 'mobNavHome',
      watch: 'mobNavHome',
      search: 'mobNavSearch',
      manga: 'mobNavManga',
      library: 'mobNavLibrary',
      watchlist: 'mobNavLibrary',
      saved: 'mobNavLibrary',
    };
    const activeId = map[tab] || null;
    document.querySelectorAll('.mobile-nav-item').forEach(btn => {
      const isActive = btn.id === activeId;
      btn.classList.toggle('active', isActive);
      if (isActive) btn.setAttribute('aria-current', 'page');
      else btn.removeAttribute('aria-current');
    });
  }

  /* ── 3D 3-Card Overlapping Carousel System ──────────────── */

  render3DCarousel(list) {
    if (!list || list.length === 0) return;
    this.heroAnimeList = list.slice(0, 8);
    this.currentHeroIndex = 0;
    this._carouselGen = (this._carouselGen || 0) + 1; // monotonic token — never reset to 0

    // Reset card images to blank transparent placeholder
    const blank = 'data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=';
    [this.imgCardPrev, this.imgCardActive, this.imgCardNext].forEach(img => {
      if (img) {
        img.classList.remove('loaded');
        img.src = blank;
      }
    });

    // Render pagination dots as accessible buttons
    this.heroDotsIndicator.innerHTML = '';
    this.heroAnimeList.forEach((_, idx) => {
      const dot = document.createElement('button');
      dot.type = 'button';
      dot.className = `hero-dot ${idx === 0 ? 'active' : ''}`;
      dot.id = `heroDot_${idx}`;
      dot.setAttribute('role', 'tab');
      dot.setAttribute('aria-label', `Featured slide ${idx + 1}`);
      dot.setAttribute('aria-selected', idx === 0 ? 'true' : 'false');
      dot.addEventListener('click', () => {
        this.currentHeroIndex = idx;
        this.update3DCarouselView();
      });
      this.heroDotsIndicator.appendChild(dot);
    });

    this.update3DCarouselView();
    this._syncCarouselAutoPlayBtn();
    if (!this._carouselPausedByUser) {
      this.startCarouselAutoPlay();
    }
  }

  update3DCarouselView() {
    const len = this.heroAnimeList.length;
    if (len === 0) return;

    // Generation token — prevents stale async callbacks from overwriting newer slides
    const gen = (this._carouselGen = (this._carouselGen || 0) + 1);

    const currIdx = this.currentHeroIndex;
    const prevIdx = (currIdx - 1 + len) % len;
    const nextIdx = (currIdx + 1) % len;

    const currentAnime = this.heroAnimeList[currIdx];
    const prevAnime    = this.heroAnimeList[prevIdx];
    const nextAnime    = this.heroAnimeList[nextIdx];

    // 1. Update hero text info
    this.heroTitle.textContent = currentAnime.title || 'Discover Anime';
    this.heroYear.textContent  = currentAnime.year  ? `${currentAnime.year}` : '2026';
    this.heroEps.textContent   = currentAnime.episodes ? `${currentAnime.episodes} EPS` : 'HD · Sub/Dub';
    this.heroDesc.textContent  = currentAnime.name  || 'Stream episodes in high definition with instant HLS streaming.';
    this.heroScore.style.display = 'none';

    // 2. Update pagination dots & Save button state
    document.querySelectorAll('.hero-dot').forEach((d, idx) => {
      const isActive = idx === currIdx;
      d.classList.toggle('active', isActive);
      d.setAttribute('aria-selected', isActive ? 'true' : 'false');
    });
    this.syncHeroSaveButton();

    // Helper — set image with fade-in and error safety
    const setCarouselImg = (imgEl, src) => {
      if (!imgEl || !src) return;
      imgEl.classList.remove('loaded');
      imgEl.onerror = () => { imgEl.onerror = null; imgEl.classList.remove('loaded'); };
      imgEl.onload  = () => { imgEl.onload  = null; imgEl.classList.add('loaded'); };
      imgEl.src = src;
      if (imgEl.complete && imgEl.naturalWidth > 0) imgEl.classList.add('loaded');
    };

    // ── TWO-STAGE IMAGE LOADING ──────────────────────────────────────────────
    // Stage 1: resolveItemArt  →  uses session/showId (AllAnime thumbnail) — instant
    // Stage 2: fetchAnimeMetadata  →  upgrades to AniList/TMDB higher-quality art
    // Cards are NEVER blank: stage 1 fires first, stage 2 upgrades silently after.
    // ────────────────────────────────────────────────────────────────────────

    // ── Active (center) card ──────────────────────────────────────────────────
    this.resolveItemArt(currentAnime).then(art => {
      if (this._carouselGen !== gen) return;
      if (art.poster) setCarouselImg(this.imgCardActive, art.poster);
      if (art.banner) this.heroBg.style.backgroundImage = `url("${art.banner}")`;
      else if (art.poster) this.heroBg.style.backgroundImage = `url("${art.poster}")`;
      // Stage 2 — higher quality upgrade
      this.fetchAnimeMetadata(currentAnime.title).then(meta => {
        if (this._carouselGen !== gen) return;
        if (!meta) return;
        if (meta.banner) this.heroBg.style.backgroundImage = `url("${meta.banner}")`;
        else if (meta.poster) this.heroBg.style.backgroundImage = `url("${meta.poster}")`;
        if (meta.score)  {
          if (this.heroScoreText) this.heroScoreText.textContent = meta.score;
          this.heroScore.style.display = 'inline-flex';
        }
        if (meta.status) this.heroStatusText.textContent = meta.status.toUpperCase();
        if (meta.format) this.heroTypeBadge.textContent = meta.format;
        if (meta.desc)   this.heroDesc.textContent = meta.desc.length > 220 ? meta.desc.slice(0, 220) + '...' : meta.desc;
        if (meta.poster) setCarouselImg(this.imgCardActive, meta.poster);
      }).catch(() => {});
    }).catch(err => console.debug('[Erumi] Active card art failed:', err.message));

    // ── Prev (left) card ─────────────────────────────────────────────────────
    this.resolveItemArt(prevAnime).then(art => {
      if (this._carouselGen !== gen) return;
      if (art.poster) setCarouselImg(this.imgCardPrev, art.poster);
      this.fetchAnimeMetadata(prevAnime.title).then(meta => {
        if (this._carouselGen !== gen) return;
        if (meta && meta.poster) setCarouselImg(this.imgCardPrev, meta.poster);
      }).catch(() => {});
    }).catch(err => console.debug('[Erumi] Prev card art failed:', err.message));

    // ── Next (right) card ────────────────────────────────────────────────────
    this.resolveItemArt(nextAnime).then(art => {
      if (this._carouselGen !== gen) return;
      if (art.poster) setCarouselImg(this.imgCardNext, art.poster);
      this.fetchAnimeMetadata(nextAnime.title).then(meta => {
        if (this._carouselGen !== gen) return;
        if (meta && meta.poster) setCarouselImg(this.imgCardNext, meta.poster);
      }).catch(() => {});
    }).catch(err => console.debug('[Erumi] Next card art failed:', err.message));
  }



  slide3DCarousel(direction) {
    const len = this.heroAnimeList.length;
    if (len <= 1) return;
    this.currentHeroIndex = (this.currentHeroIndex + direction + len) % len;
    this.update3DCarouselView();
  }

  startCarouselAutoPlay() {
    this.stopCarouselAutoPlay();
    if (this._carouselPausedByUser) return;
    this.carouselAutoTimer = setInterval(() => {
      this.slide3DCarousel(1);
    }, 5500);
  }

  stopCarouselAutoPlay() {
    if (this.carouselAutoTimer) {
      clearInterval(this.carouselAutoTimer);
      this.carouselAutoTimer = null;
    }
  }

  _syncCarouselAutoPlayBtn() {
    const btn = this.heroAutoPlayBtn || document.getElementById('heroAutoPlayBtn');
    if (!btn) return;
    const paused = !!this._carouselPausedByUser;
    const label = paused ? 'Resume carousel' : 'Pause carousel';
    btn.setAttribute('aria-label', label);
    btn.title = label;
    btn.innerHTML = `<i data-feather="${paused ? 'play' : 'pause'}"></i>`;
    if (window.feather) feather.replace();
  }

  toggleCarouselAutoPlay() {
    this._carouselPausedByUser = !this._carouselPausedByUser;
    if (this._carouselPausedByUser) {
      this.stopCarouselAutoPlay();
    } else {
      this.startCarouselAutoPlay();
    }
    this._syncCarouselAutoPlayBtn();
  }

  async loadLatest() {
    // Show genre chips row and highlight 'All' chip
    const genreRow = document.getElementById('genreChipsRow');
    if (genreRow) genreRow.style.display = 'flex';
    if (this.libraryFilterBar) this.libraryFilterBar.style.display = 'none';
    this._currentGenre = null;
    document.title = 'Erumi — Anime & Manga';
    document.querySelectorAll('.genre-chip-btn').forEach(btn => {
      const g = btn.dataset.genre || btn.textContent.trim();
      btn.classList.toggle('active', g.toLowerCase() === 'all');
    });

    // Re-activate Latest pill
    document.querySelectorAll('.filter-pills .pill').forEach(p => p.classList.remove('active'));
    const pillLatest = document.getElementById('pillLatest');
    if (pillLatest) pillLatest.classList.add('active');
    this.showBrowseView();
    this.currentMode = 'latest';
    this.currentQuery = '';
    this.heroSection.style.display = 'block';
    this.continueWatchingSection.style.display = 'block';
    this.setActiveNav('latest');
    this.sectionTitle.textContent = 'Latest Releases';
    this.sectionSubtitle.textContent = 'Top 18 recently updated anime';
    this.showLoader('Fetching latest anime releases...');
    this.renderContinueWatchingShelf();
    this.hideError();

    // Fetch recommendations in parallel with latest releases for instant loading
    this.loadRecommendations();

    const loadSeq = (this._latestSeq = (this._latestSeq || 0) + 1);
    try {
      const res = await fetch(`${this.apiUrl}/api/latest?limit=18`);
      const json = await res.json();
      if (loadSeq !== this._latestSeq || this.currentMode !== 'latest') return;
      if (json.success && json.data && json.data.results && json.data.results.length > 0) {
        this.currentAnimeList = json.data.results.slice(0, 18);
        this.renderAnimeGrid(this.currentAnimeList, { mode: 'latest' });
        this.render3DCarousel(this.currentAnimeList);
        this.animeGrid.style.display = 'grid';
      } else {
        this.showError(json.error || 'Failed to load latest anime. Please check your network connection.');
      }
    } catch (e) {
      if (loadSeq !== this._latestSeq || this.currentMode !== 'latest') return;
      this.showError(`Connection error: ${e.message}`);
    } finally {
      if (loadSeq === this._latestSeq) this.hideLoader();
    }
  }

  getRecommendationSeeds() {
    const fromHistory = Object.values(this.history || {})
      .map((h) => h.anime?.title)
      .filter(Boolean);
    const fromLibrary = (this.watchlist || [])
      .filter((w) => (w.kind || 'anime') === 'anime')
      .map((w) => w.title)
      .filter(Boolean);
    const combined = [...new Set([...fromHistory, ...fromLibrary])];
    return combined.slice(0, 3);
  }

  async loadRecommendations() {
    const section = document.getElementById('recommendationsSection');
    const grid = document.getElementById('recommendationsGrid');
    const subtitle = document.getElementById('recommendationsSubtitle');
    if (!section || !grid) return;

    const seeds = this.getRecommendationSeeds();
    const titlesParam = encodeURIComponent(seeds.join('|'));
    if (subtitle) {
      subtitle.textContent = seeds.length
        ? `Playable picks based on ${seeds.slice(0, 2).join(', ')}`
        : 'Playable trending anime picks';
    }

    const recSeq = (this._recSeq = (this._recSeq || 0) + 1);
    try {
      const res = await fetch(`${this.apiUrl}/api/recommendations?titles=${titlesParam}&limit=14`);
      const json = await res.json();
      if (recSeq !== this._recSeq || this.currentMode !== 'latest') return;
      const results = json.success ? (json.data?.results || []) : [];

      if (results.length) {
        section.style.display = 'block';
        this.renderRecommendationShelf(results);
        if (window.feather) feather.replace();
        requestAnimationFrame(() => this.updateRecoScrollButtons());
      } else {
        section.style.display = 'none';
      }
    } catch {
      if (recSeq === this._recSeq) section.style.display = 'none';
    }
  }

  async openAnimeByTitle(title) {
    if (!title) return;
    this.showLoader(`Finding "${title}"...`);
    try {
      const res = await fetch(`${this.apiUrl}/api/search?q=${encodeURIComponent(title)}`);
      const json = await res.json();
      if (json.success && json.data?.results?.length) {
        const match = json.data.results[0];
        this.openWatchView({ ...match, mode: 'direct', index: match.index || 1 }, 0);
      } else {
        this.showToast('Could not find that anime in the catalog.', 'error');
      }
    } catch (e) {
      this.showToast(`Search failed: ${e.message}`, 'error');
    } finally {
      this.hideLoader();
    }
  }

  renderRecommendationShelf(list) {
    const shelf = document.getElementById('recommendationsGrid');
    if (!shelf) return;
    shelf.innerHTML = '';

    list.forEach((item, index) => {
      const card = document.createElement('div');
      card.className = 'reco-card';
      const initials = (item.title || 'A').slice(0, 2).toUpperCase();
      const epText = item.episodes ? `${item.episodes} eps` : '';
      const meta = [item.year, epText, item.status].filter(Boolean).join(' · ');
      const cardId = `recoPoster_${index}_${Math.random().toString(36).slice(2, 6)}`;

      const safeTitle = escapeHtml(item.title);
      card.innerHTML = `
        <div class="reco-card-poster">
          <div class="card-placeholder-fallback">
            <div class="fallback-initials">${escapeHtml(initials)}</div>
            <div class="fallback-sub">Erumi</div>
          </div>
          <img id="${cardId}" alt="${safeTitle}" loading="lazy">
        </div>
        <div class="reco-card-title" title="${safeTitle}">${safeTitle}</div>
        <div class="reco-card-meta">${escapeHtml(meta || 'Playable on Erumi')}</div>
      `;

      const openReco = () => {
        if (item.session && String(item.session).startsWith('allanime:')) {
          this.openWatchView({ ...item, mode: 'direct', index: 1 }, 0);
        } else {
          this.openAnimeByTitle(item.title);
        }
      };
      card.addEventListener('click', openReco);
      this._bindCardKeyboard(card, openReco);
      shelf.appendChild(card);

      const imgEl = card.querySelector('img');
      this.resolveItemPoster(item).then((poster) => {
        if (poster) {
          this.setCardPoster(imgEl, poster);
        }
      });
    });
    if (window.feather) feather.replace();
    requestAnimationFrame(() => this.updateRecoScrollButtons());
  }

  hideError() {
    if (this.errorState) this.errorState.style.display = 'none';
    if (this.animeGrid) this.animeGrid.style.display = 'grid';
  }

  renderAnimeGrid(list, options = {}) {
    const grid = options.gridEl || this.animeGrid;
    if (!grid) return;
    if (!options.gridEl && this.errorState) {
      this.errorState.style.display = 'none';
    }
    grid.style.display = 'grid';
    grid.innerHTML = '';
    const cardMode = options.mode || this.currentMode;

    if (options.clearAction) {
      const clearBar = document.createElement('div');
      clearBar.style.gridColumn = '1 / -1';
      clearBar.style.display = 'flex';
      clearBar.style.justifyContent = 'flex-end';
      clearBar.style.marginBottom = '10px';
      const clearBtn = document.createElement('button');
      clearBtn.className = 'btn btn-sm btn-glass';
      clearBtn.innerHTML = `<i data-feather="trash-2"></i><span>${options.clearLabel || 'Clear All'}</span>`;
      clearBtn.addEventListener('click', options.clearAction);
      clearBar.appendChild(clearBtn);
      grid.appendChild(clearBar);
    }

    list.forEach((item, index) => {
      const card = document.createElement('div');
      card.className = 'anime-card';
      
      const epText = item.episodes ? `${item.episodes} EPS` : (item.status || item.format || 'HD');
      const yearText = item.year ? `${item.year}` : '';
      const initials = (item.title || 'A').slice(0, 2).toUpperCase();
      const cardId = `poster_${cardMode}_${index}_${Math.random().toString(36).slice(2, 7)}`;

      const safeTitle = escapeHtml(item.title);
      card.innerHTML = `
        <div class="card-poster">
          <div class="card-placeholder-fallback">
            <div class="fallback-initials">${escapeHtml(initials)}</div>
            <div class="fallback-sub">Erumi</div>
          </div>
          <img id="${cardId}" alt="${safeTitle}" loading="lazy">
          <span class="card-badge">${escapeHtml(epText)}</span>
          ${options.onRemove ? `<button type="button" class="continue-remove-btn" title="Remove" aria-label="Remove"><i data-feather="x"></i></button>` : ''}
          <div class="card-overlay">
            <div class="card-play-btn">
              <i data-feather="play"></i>
            </div>
          </div>
        </div>
        <div class="card-info">
          <h4 class="card-title" title="${safeTitle}">${safeTitle}</h4>
          <div class="card-meta">
            <span>${escapeHtml(yearText)}</span>
            <span>#${escapeHtml(item.index || index + 1)}</span>
          </div>
        </div>
      `;

      if (options.onRemove) {
        card.querySelector('.continue-remove-btn')?.addEventListener('click', (e) => {
          e.stopPropagation();
          options.onRemove(item, e);
        });
      }

      const openCard = () => {
        if (options.onClick) {
          options.onClick(item, index);
          return;
        }
        const payload = {
          ...item,
          mode: item.mode || (cardMode === 'search' ? 'search' : 'direct'),
          index: cardMode === 'search' ? (item.index || index + 1) : 1,
          searchQuery: cardMode === 'search' ? this.currentQuery : undefined,
        };
        this.openWatchView(payload, 0);
      };
      card.addEventListener('click', openCard);
      this._bindCardKeyboard(card, openCard);

      grid.appendChild(card);

      this.resolveItemPoster(item).then((poster) => {
        if (!poster) return;
        const imgEl = document.getElementById(cardId);
        this.setCardPoster(imgEl, poster);
      });
    });

    if (window.feather) feather.replace();
  }

  heroAction() {
    const target = this.heroAnimeList[this.currentHeroIndex] || this.currentAnimeList[0];
    if (target) {
      this.openWatchView({ ...target, mode: 'direct', index: 1 }, 0);
    }
  }

  heroDetails() {
    this.toggleHeroWatchlist();
  }

  syncHeroSaveButton() {
    const target = this.heroAnimeList[this.currentHeroIndex] || this.currentAnimeList[0];
    const btn = this.heroSaveBtn || document.getElementById('heroSaveBtn');
    const txt = this.heroSaveText || document.getElementById('heroSaveText');
    if (!btn || !txt || !target) return;
    const isSaved = this.watchlist.some(a => this._isSameAnimeEntry(a, target));
    txt.textContent = isSaved ? 'Saved in Library' : 'Save to Library';
    btn.classList.toggle('is-saved', isSaved);
    btn.innerHTML = `<i data-feather="${isSaved ? 'check' : 'bookmark'}"></i><span id="heroSaveText">${isSaved ? 'Saved in Library' : 'Save to Library'}</span>`;
    this.heroSaveText = document.getElementById('heroSaveText');
    if (window.feather) feather.replace();
  }

  toggleHeroWatchlist() {
    const target = this.heroAnimeList[this.currentHeroIndex] || this.currentAnimeList[0];
    if (!target) return;
    const exists = this.watchlist.some(a => this._isSameAnimeEntry(a, target));
    if (exists) {
      this.watchlist = this.watchlist.filter(a => !this._isSameAnimeEntry(a, target));
      this.showToast('Removed from Library.', 'info');
    } else {
      this.watchlist.unshift({
        ...target,
        kind: 'anime',
        savedAt: Date.now(),
      });
      this.showToast('Added anime to Library!', 'success');
    }
    this.saveStorage('erumi_watchlist', this.watchlist);
    this.updateWatchlistBadge();
    this.updateSaveButtonState();
    this.syncHeroSaveButton();
  }

  /* ── Unified Library Management (Anime + Manga/Manhua) ─── */

  _isSameAnimeEntry(entry, anime) {
    return (entry.kind || 'anime') === 'anime' && entry.title === anime.title;
  }

  isMangaSaved(url) {
    if (!url) return false;
    return this.watchlist.some(item => item.kind === 'manga' && item.url === url);
  }

  toggleCurrentWatchlist() {
    if (!this.currentAnime) return;
    const exists = this.watchlist.some(a => this._isSameAnimeEntry(a, this.currentAnime));
    if (exists) {
      this.watchlist = this.watchlist.filter(a => !this._isSameAnimeEntry(a, this.currentAnime));
      this.showToast('Removed from Library.', 'info');
    } else {
      this.watchlist.unshift({
        ...this.currentAnime,
        kind: 'anime',
        savedAt: Date.now(),
      });
      this.showToast('Added anime to Library!', 'success');
    }
    this.saveStorage('erumi_watchlist', this.watchlist);
    this.updateWatchlistBadge();
    this.updateSaveButtonState();
  }

  toggleLibraryManga(manga) {
    if (!manga || !manga.url) return false;
    const exists = this.isMangaSaved(manga.url);
    let saved = false;
    if (exists) {
      this.watchlist = this.watchlist.filter(item => !(item.kind === 'manga' && item.url === manga.url));
      this.showToast('Removed from Library.', 'info');
    } else {
      this.watchlist.unshift({
        kind: 'manga',
        id: manga.id || manga.url,
        url: manga.url,
        title: manga.title || 'Untitled',
        coverUrl: manga.coverUrl || '',
        sourceId: manga.sourceId || '',
        sourceName: manga.sourceName || manga.sourceId || '',
        contentType: manga.contentType || 'MANHUA',
        latestChapter: manga.latestChapter || '',
        savedAt: Date.now(),
      });
      saved = true;
      this.showToast('Added to Library!', 'success');
    }
    this.saveStorage('erumi_watchlist', this.watchlist);
    this.updateWatchlistBadge();
    return saved;
  }

  updateSaveButtonState() {
    if (!this.currentAnime || !this.watchSaveText) return;
    const isSaved = this.watchlist.some(a => this._isSameAnimeEntry(a, this.currentAnime));
    this.watchSaveText.textContent = isSaved ? 'Saved' : 'Save';
  }

  showWatchlist() {
    this.showLibrary(this._libraryFilter || 'all');
  }

  showLibrary(filter = 'all') {
    this._libraryFilter = filter;
    this.hideAllMainViews();
    this.browseView.style.display = 'block';
    if (this.videoPlayer) this.videoPlayer.pause();
    window.scrollTo({ top: 0, behavior: 'smooth' });

    const genreRow = document.getElementById('genreChipsRow');
    if (genreRow) genreRow.style.display = 'none';

    this.currentMode = 'library';
    this.setActiveNav('library');
    document.title = 'My Library — Erumi';
    this.heroSection.style.display = 'none';
    this.continueWatchingSection.style.display = 'none';
    const recoSection = document.getElementById('recommendationsSection');
    if (recoSection) recoSection.style.display = 'none';

    const animeItems = this.watchlist.filter(i => (i.kind || 'anime') === 'anime');
    const mangaItems = this.watchlist.filter(i => i.kind === 'manga');
    const filtered = filter === 'anime' ? animeItems : (filter === 'manga' ? mangaItems : this.watchlist);

    this.sectionTitle.textContent = 'My Library';
    this.sectionSubtitle.textContent = `${animeItems.length} anime · ${mangaItems.length} manga & manhua saved`;
    this.hideLoader();

    if (this.watchlist.length === 0) {
      if (this.libraryFilterBar) this.libraryFilterBar.style.display = 'none';
      this.showEmptyState(
        'Your library is empty',
        'Save anime, manga, or manhua to quickly pick them up here.',
        `<button type="button" class="btn btn-primary" onclick="app.loadLatest()">Explore Anime</button>
         <button type="button" class="btn btn-glass" onclick="window.erumiManga.openView()">Explore Manga</button>`
      );
      return;
    }

    if (this.errorState) this.errorState.style.display = 'none';
    this.animeGrid.style.display = 'grid';
    this.animeGrid.innerHTML = '';

    // Filter tabs + Clear Library bar placed OUTSIDE the grid
    const bar = this.libraryFilterBar;
    if (bar) {
      bar.style.display = 'flex';
      bar.innerHTML = `
        <div class="library-filter-pills">
          <button type="button" class="library-filter-btn ${filter === 'all' ? 'active' : ''}" data-lfilter="all">All (${this.watchlist.length})</button>
          <button type="button" class="library-filter-btn ${filter === 'anime' ? 'active' : ''}" data-lfilter="anime">Anime (${animeItems.length})</button>
          <button type="button" class="library-filter-btn ${filter === 'manga' ? 'active' : ''}" data-lfilter="manga">Manga &amp; Manhua (${mangaItems.length})</button>
        </div>
        <button type="button" class="btn btn-sm btn-glass" id="clearLibraryBtn">
          <i data-feather="trash-2"></i>
          <span>Clear Library</span>
        </button>
      `;
      bar.querySelectorAll('.library-filter-btn').forEach(btn => {
        btn.addEventListener('click', () => this.showLibrary(btn.getAttribute('data-lfilter')));
      });
      bar.querySelector('#clearLibraryBtn')?.addEventListener('click', () => this.clearWatchlist());
    }

    if (filtered.length === 0) {
      const emptyNote = document.createElement('div');
      emptyNote.className = 'lib-empty-note';
      emptyNote.textContent = filter === 'manga'
        ? 'No saved manga or manhua yet. Open any title and click "Save to Library".'
        : 'No saved anime yet. Open any anime and click "Save".';
      this.animeGrid.appendChild(emptyNote);
      if (window.feather) feather.replace();
      return;
    }

    filtered.forEach((item, index) => {
      const isManga = item.kind === 'manga';
      const card = document.createElement('div');
      card.className = 'anime-card';
      const safeTitle = escapeHtml(item.title || 'Untitled');
      const initials = escapeHtml((item.title || 'E').slice(0, 2).toUpperCase());
      const cardId = `libPoster_${index}_${Math.random().toString(36).slice(2, 7)}`;

      if (isManga) {
        const typeLabel = escapeHtml(item.contentType || 'MANHUA');
        const subText = escapeHtml(item.sourceName || item.sourceId || 'Manga');
        const latestText = escapeHtml(item.latestChapter || 'Tap to read');
        const coverSrc = window.erumiManga ? window.erumiManga.proxyImg(item.coverUrl) : 'erumi.png';
        card.innerHTML = `
          <div class="card-poster">
            <div class="card-placeholder-fallback">
              <div class="fallback-initials">${initials}</div>
              <div class="fallback-sub">Erumi</div>
            </div>
            <img id="${cardId}" class="loaded" src="${escapeHtml(coverSrc)}" alt="${safeTitle}" loading="lazy" onerror="this.onerror=null;this.src='erumi.png'">
            <span class="card-badge">${typeLabel}</span>
            <span class="card-kind-badge">MANGA</span>
            <button type="button" class="continue-remove-btn" title="Remove from Library" aria-label="Remove from Library">
              <i data-feather="x"></i>
            </button>
            <div class="card-overlay">
              <div class="card-play-btn"><i data-feather="book-open"></i></div>
            </div>
          </div>
          <div class="card-info">
            <h4 class="card-title" title="${safeTitle}">${safeTitle}</h4>
            <div class="card-meta">
              <span>${subText}</span>
              <span>${latestText}</span>
            </div>
          </div>
        `;
        card.querySelector('.continue-remove-btn')?.addEventListener('click', (e) => {
          e.stopPropagation();
          this.removeLibraryItem(item);
        });
        const openLibManga = () => {
          if (window.erumiManga) window.erumiManga.openDetailsFromLibrary(item);
        };
        card.addEventListener('click', openLibManga);
        this._bindCardKeyboard(card, openLibManga);
      } else {
        const epText = escapeHtml(item.episodes ? `${item.episodes} EPS` : (item.status || item.format || 'HD'));
        const yearText = escapeHtml(item.year ? `${item.year}` : '');
        card.innerHTML = `
          <div class="card-poster">
            <div class="card-placeholder-fallback">
              <div class="fallback-initials">${initials}</div>
              <div class="fallback-sub">Erumi</div>
            </div>
            <img id="${cardId}" alt="${safeTitle}" loading="lazy">
            <span class="card-badge">${epText}</span>
            <span class="card-kind-badge">ANIME</span>
            <button type="button" class="continue-remove-btn" title="Remove from Library" aria-label="Remove from Library">
              <i data-feather="x"></i>
            </button>
            <div class="card-overlay">
              <div class="card-play-btn"><i data-feather="play"></i></div>
            </div>
          </div>
          <div class="card-info">
            <h4 class="card-title" title="${safeTitle}">${safeTitle}</h4>
            <div class="card-meta">
              <span>${yearText}</span>
              <span>Anime</span>
            </div>
          </div>
        `;
        card.querySelector('.continue-remove-btn')?.addEventListener('click', (e) => {
          e.stopPropagation();
          this.removeLibraryItem(item);
        });
        const openLibAnime = () => {
          this.openWatchView({ ...item, mode: 'direct', index: 1 }, 0);
        };
        card.addEventListener('click', openLibAnime);
        this._bindCardKeyboard(card, openLibAnime);
        this.resolveItemPoster(item).then((poster) => {
          if (!poster) return;
          const imgEl = document.getElementById(cardId);
          this.setCardPoster(imgEl, poster);
        });
      }
      this.animeGrid.appendChild(card);
    });

    if (window.feather) feather.replace();
  }

  removeLibraryItem(item) {
    if (!item) return;
    if (item.kind === 'manga') {
      this.watchlist = this.watchlist.filter(i => !(i.kind === 'manga' && i.url === item.url));
    } else {
      this.watchlist = this.watchlist.filter(i => !this._isSameAnimeEntry(i, item));
    }
    this.saveStorage('erumi_watchlist', this.watchlist);
    this.updateWatchlistBadge();
    this.updateSaveButtonState();
    if (this.currentMode === 'library') {
      this.showLibrary(this._libraryFilter || 'all');
    }
    this.showToast('Removed from Library.', 'info');
  }

  removeFromWatchlist(title) {
    this.removeLibraryItem({ kind: 'anime', title });
  }

  clearWatchlist() {
    this.watchlist = [];
    this.saveStorage('erumi_watchlist', this.watchlist);
    this.updateWatchlistBadge();
    this.updateSaveButtonState();
    this.showLibrary('all');
    this.showToast('Library cleared.', 'success');
  }

  updateWatchlistBadge() {
    const badge = document.getElementById('watchlistCount');
    if (badge) badge.textContent = this.watchlist.length;
  }

  /* ── Shared Modal Focus & Inert Helpers ─────────────────── */

  _setBackgroundInert(isInert) {
    document.querySelectorAll('header.header, aside.yorumi-sidebar, main.main-content, nav.mobile-bottom-nav').forEach(el => {
      if (isInert) el.setAttribute('inert', '');
      else el.removeAttribute('inert');
    });
  }

  _openModalEl(modalEl) {
    if (!modalEl) return;
    this._activeModalTrigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    modalEl.classList.add('active');
    document.body.classList.add('modal-open');
    this._setBackgroundInert(true);
    const focusTarget = modalEl.querySelector('.modal-close-btn, button, input, select');
    if (focusTarget) {
      requestAnimationFrame(() => focusTarget.focus());
    }
  }

  _closeModalEl(modalEl) {
    if (!modalEl) return;
    modalEl.classList.remove('active');
    this._setBackgroundInert(false);
    if (!this._isMangaReaderOpen()) {
      document.body.classList.remove('modal-open');
    }
    const trigger = this._activeModalTrigger;
    this._activeModalTrigger = null;
    if (trigger && document.body.contains(trigger)) {
      trigger.focus();
    }
  }

  /* ── About Us Modal ────────────────────────────────────── */

  openAboutModal() {
    this._openModalEl(this.aboutModal);
  }

  closeAboutModal() {
    this._closeModalEl(this.aboutModal);
    this.updateMobileNav(this.currentMode);
  }

  /* ── Mobile / LAN Modal (Desktop Only Feature) ─────────── */

  async openLanModal() {
    this._openModalEl(this.lanModal);
    const qrFallback = document.getElementById('lanQrFallback');
    if (qrFallback) qrFallback.style.display = 'none';

    try {
      const res = await fetch(`${this.apiUrl}/api/network-info`);
      const data = await res.json();
      if (data.url && this.lanUrlInput) {
        this.lanUrlInput.value = data.url;
      }
      if (this.lanQrImage) {
        if (data.qr_code_url) {
          this.lanQrImage.src = data.qr_code_url;
          this.lanQrImage.style.display = '';
        } else {
          this.lanQrImage.removeAttribute('src');
          this.lanQrImage.style.display = 'none';
        }
      }
    } catch {
      if (this.lanUrlInput) {
        this.lanUrlInput.value = `${window.location.protocol}//${window.location.hostname}:${window.location.port}`;
      }
      if (this.lanQrImage) {
        this.lanQrImage.removeAttribute('src');
        this.lanQrImage.style.display = 'none';
      }
    }

    const syncBox = document.getElementById('lanSyncCodeBox');
    const codeInp = document.getElementById('lanSyncCodeInput');
    const statusEl = document.getElementById('lanSyncStatusText');
    try {
      const sRes = await fetch(`${this.apiUrl}/api/sync/config`, { cache: 'no-store' });
      if (!sRes.ok) {
        if (syncBox) syncBox.style.display = 'none';
        if (qrFallback && this.lanQrImage?.style.display === 'none') qrFallback.style.display = 'block';
        return;
      }
      const sData = await sRes.json();
      if (syncBox) syncBox.style.display = '';
      if (codeInp && sData.pairingCode) codeInp.value = sData.pairingCode;
      if (this.lanUrlInput && this.lanUrlInput.value && sData.pairingCode) {
        this._renderSyncQr(this.lanUrlInput.value, sData.pairingCode);
      } else if (qrFallback && this.lanQrImage?.style.display === 'none') {
        qrFallback.style.display = 'block';
      }
      if (statusEl) {
        if (sData.lastSyncAt > 0) {
          const dt = new Date(sData.lastSyncAt).toLocaleString();
          statusEl.textContent = `Last synced: ${sData.lastSyncDevice || 'Android'} (${dt})`;
        } else {
          statusEl.textContent = 'Not synced yet';
        }
      }
      if (window.feather) feather.replace();
    } catch {
      if (syncBox) syncBox.style.display = 'none';
      if (qrFallback && this.lanQrImage?.style.display === 'none') qrFallback.style.display = 'block';
    }
  }

  _renderSyncQr(url, code) {
    if (!this.lanQrImage || typeof window.qrcode !== 'function' || !url || !code) return;
    try {
      const payload = JSON.stringify({ app: 'erumi-sync', v: 1, url: String(url).trim(), code: String(code).trim().toUpperCase() });
      const qr = window.qrcode(0, 'M');
      qr.addData(payload);
      qr.make();
      const svg = qr.createSvgTag({ cellSize: 5, margin: 2, scalable: true });
      this.lanQrImage.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
      this.lanQrImage.style.display = '';
    } catch (e) {
      console.warn('[Erumi] Failed to generate sync QR:', e);
    }
  }

  copySyncCode() {
    const inp = document.getElementById('lanSyncCodeInput');
    if (!inp || !inp.value || inp.value === '------') return;
    inp.select();
    inp.setSelectionRange(0, 99);
    const fallback = () => {
      try {
        const ok = document.execCommand && document.execCommand('copy');
        this.showToast(ok ? 'Pairing code copied!' : 'Copy the pairing code manually.', ok ? 'success' : 'error');
      } catch {
        this.showToast('Copy the pairing code manually.', 'error');
      }
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(inp.value).then(() => this.showToast('Pairing code copied!', 'success')).catch(fallback);
    } else {
      fallback();
    }
  }

  async regenerateSyncCode() {
    try {
      const res = await fetch(`${this.apiUrl}/api/sync/regenerate-code`, { method: 'POST' });
      const data = await res.json();
      if (data.success && data.pairingCode) {
        const inp = document.getElementById('lanSyncCodeInput');
        if (inp) inp.value = data.pairingCode;
        if (this.lanUrlInput && this.lanUrlInput.value) {
          this._renderSyncQr(this.lanUrlInput.value, data.pairingCode);
        }
        this.showToast('New sync pairing code generated.', 'success');
      } else {
        this.showToast(data.error || 'Could not regenerate pairing code.', 'error');
      }
    } catch {
      this.showToast('Could not regenerate pairing code.', 'error');
    }
  }

  async checkForRemoteSyncUpdate() {
    try {
      const res = await fetch(`${this.apiUrl}/api/sync/info`, { cache: 'no-store' });
      const info = await res.json();
      if (!info.success) return;
      const remoteAt = Number(info.lastSyncAt) || 0;
      if (remoteAt > (this._lastSyncAt || 0)) {
        await this.refreshSyncedData(false);
        this.showToast(`Synced updates from ${info.lastSyncDevice || 'Android'}!`, 'info');
      }
    } catch { /* ignore */ }
  }

  async refreshSyncedData(showToast = false) {
    await this.hydrateUserDataFromServer();
    const statusEl = document.getElementById('lanSyncStatusText');
    if (statusEl) {
      if (this._lastSyncAt > 0) {
        statusEl.textContent = `Last synced: ${this._lastSyncDevice || 'Android'} (${new Date(this._lastSyncAt).toLocaleString()})`;
      } else {
        statusEl.textContent = 'Not synced yet';
      }
    }
    if (showToast) {
      this.showToast('Library & watch history refreshed.', 'success');
    }
  }

  closeLanModal() {
    this._closeModalEl(this.lanModal);
  }

  copyLanUrl() {
    const input = this.lanUrlInput;
    if (!input) return;
    input.select();
    input.setSelectionRange(0, 99999);
    const fallbackCopy = () => {
      try {
        const ok = document.execCommand && document.execCommand('copy');
        this.showToast(ok ? 'Network address copied to clipboard!' : 'Could not copy automatically. Please copy the address manually.', ok ? 'success' : 'error');
      } catch {
        this.showToast('Could not copy automatically. Please copy the address manually.', 'error');
      }
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(input.value).then(() => {
        this.showToast('Network address copied to clipboard!', 'success');
      }).catch(fallbackCopy);
    } else {
      fallbackCopy();
    }
  }

  retryLastAction() {
    if (this.currentMode === 'search') this.performSearch(this.currentQuery);
    else if (this.currentMode === 'library' || this.currentMode === 'watchlist') this.showLibrary(this._libraryFilter || 'all');
    else this.loadLatest();
  }

  showToast(msg, type = 'info') {
    const container = document.getElementById('toastContainer');
    if (!container) return;
    const toast = document.createElement('div');
    toast.className = `toast toast-${type}`;
    toast.textContent = msg;
    container.appendChild(toast);
    setTimeout(() => {
      toast.classList.add('toast-exit');
      setTimeout(() => toast.remove(), 280);
    }, 3400);
  }

  /* ── Jellyfin Settings Dashboard ─────────────────────── */

  initSettings() {
    this.settingsModal = document.getElementById('settingsModal');
    this._settingsConfig = null;
    this._bindSettingsDirtyWatchers();
    this.prefetchSettings();
  }

  _bindSettingsDirtyWatchers() {
    const ids = ['settingQuality', 'settingAudio', 'settingAutoNext', 'settingAutoRotate', 'settingPort', 'settingAutoLaunch', 'settingBindAll'];
    const updateDirty = () => {
      const cfg = this._settingsConfig || {};
      const pb = cfg.playback || {};
      const sv = cfg.server || {};
      const curPort = parseInt(document.getElementById('settingPort')?.value, 10) || 3000;
      const curBind = document.getElementById('settingBindAll')?.checked ?? true;
      const dirty = (
        (document.getElementById('settingQuality')?.value || '1080p') !== (pb.preferred_quality || '1080p') ||
        (document.getElementById('settingAudio')?.value || 'sub') !== (pb.default_mode || 'sub') ||
        (document.getElementById('settingAutoNext')?.checked ?? true) !== (pb.auto_next_episode !== false) ||
        (document.getElementById('settingAutoRotate')?.checked ?? true) !== (pb.auto_rotate_fullscreen !== false) ||
        curPort !== Number(sv.port || 3000) ||
        (document.getElementById('settingAutoLaunch')?.checked ?? true) !== (sv.auto_launch_browser !== false) ||
        curBind !== (sv.bind_all_interfaces !== false)
      );
      const needsRestart = (curPort !== Number(sv.port || 3000)) || (curBind !== (sv.bind_all_interfaces !== false));
      const dirtyHint = document.getElementById('settingsDirtyHint');
      const saveBtn = document.getElementById('settingsSaveBtn');
      const restartNotice = document.getElementById('settingsRestartNotice');
      if (dirtyHint) dirtyHint.style.display = dirty ? 'inline' : 'none';
      if (saveBtn) saveBtn.disabled = !dirty;
      if (restartNotice) restartNotice.style.display = needsRestart ? 'flex' : 'none';
    };
    this._updateSettingsDirty = updateDirty;
    ids.forEach(id => {
      const el = document.getElementById(id);
      if (!el) return;
      el.addEventListener('change', updateDirty);
      el.addEventListener('input', updateDirty);
    });
  }

  async prefetchSettings() {
    try {
      const res = await fetch(`${this.apiUrl}/api/settings`);
      const data = await res.json();
      if (data.success) {
        this._settingsConfig = data.config;
        const autoNextEl = document.getElementById('autoNextCheck');
        if (autoNextEl && data.config?.playback?.auto_next_episode !== undefined) {
          autoNextEl.checked = data.config.playback.auto_next_episode !== false;
        }
        this.syncAutoRotateToNative();
        this.syncSubDubButton();
      }
    } catch {
      // Offline or server not ready — default auto-rotate stays enabled
    }
  }

  switchSettingsTab(tab) {
    const tabMap = { playback: 'panePlayback', server: 'paneServer', cache: 'paneCache', system: 'paneSystem' };
    document.querySelectorAll('.settings-tab-btn').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.settings-pane').forEach(p => p.classList.remove('active'));
    const btn = document.getElementById(`tabBtn_${tab}`);
    const pane = document.getElementById(tabMap[tab]);
    if (btn) btn.classList.add('active');
    if (pane) pane.classList.add('active');
  }

  async openSettingsModal() {
    if (!this.settingsModal) return;
    this._openModalEl(this.settingsModal);
    if (typeof feather !== 'undefined') feather.replace();

    try {
      const res = await fetch(`${this.apiUrl}/api/settings`);
      const data = await res.json();
      if (data.success) {
        this._settingsConfig = data.config;
        const cfg = data.config;
        const stats = data.stats || {};

        // Populate Playback
        const qualityEl = document.getElementById('settingQuality');
        const audioEl = document.getElementById('settingAudio');
        const autoNextEl = document.getElementById('settingAutoNext');
        const autoRotateEl = document.getElementById('settingAutoRotate');
        if (qualityEl) qualityEl.value = cfg.playback?.preferred_quality || '1080p';
        if (audioEl) audioEl.value = cfg.playback?.default_mode || 'sub';
        if (autoNextEl) autoNextEl.checked = cfg.playback?.auto_next_episode !== false;
        if (autoRotateEl) autoRotateEl.checked = cfg.playback?.auto_rotate_fullscreen !== false;

        // Populate Server
        const portEl = document.getElementById('settingPort');
        const autoLaunchEl = document.getElementById('settingAutoLaunch');
        const bindAllEl = document.getElementById('settingBindAll');
        if (portEl) portEl.value = cfg.server?.port || 3000;
        if (autoLaunchEl) autoLaunchEl.checked = cfg.server?.auto_launch_browser !== false;
        if (bindAllEl) bindAllEl.checked = cfg.server?.bind_all_interfaces !== false;

        // Populate Cache Stats
        const cliCacheEl = document.getElementById('statCliCache');
        const historyEl = document.getElementById('statHistory');
        const watchlistEl = document.getElementById('statWatchlist');
        if (cliCacheEl) cliCacheEl.textContent = stats.cli_cache_entries || 0;
        if (historyEl) historyEl.textContent = Object.keys(this.history || {}).length;
        if (watchlistEl) watchlistEl.textContent = (this.watchlist || []).length;

        // Populate System Info
        const verEl = document.getElementById('sysServerVersion');
        if (verEl && stats.version) verEl.textContent = stats.version;
        const mpvEl = document.getElementById('sysMpvStatus');
        const lanEl = document.getElementById('sysLanAddress');
        if (mpvEl) mpvEl.textContent = stats.mpv_available ? 'MPV Installed ✓' : 'Not Available';
        if (lanEl) lanEl.textContent = this.apiUrl || `http://${stats.local_ip || 'localhost'}:${stats.port || 3000}`;

        // Show "Change Server" button in APK mode
        const isCapacitor = !!(window.Capacitor || window.location.protocol === 'capacitor:');
        const changeRow = document.getElementById('changeServerRow');
        if (changeRow) changeRow.style.display = isCapacitor ? 'block' : 'none';
        if (typeof this._updateSettingsDirty === 'function') this._updateSettingsDirty();
      }
    } catch (e) {
      console.warn('Failed to load settings:', e);
    }
  }

  closeSettingsModal() {
    this._closeModalEl(this.settingsModal);
  }

  changeServer() {
    // Clear saved server, reload page to show connect screen
    localStorage.removeItem('erumi_server_url');
    this.closeSettingsModal();
    window.location.reload();
  }

  async saveSettingsFromModal() {
    const portVal = parseInt(document.getElementById('settingPort')?.value, 10);
    if (!Number.isFinite(portVal) || portVal < 1024 || portVal > 65535) {
      this.switchSettingsTab('server');
      document.getElementById('settingPort')?.focus();
      this.showToast('Server port must be between 1024 and 65535.', 'warning');
      return;
    }

    const prevServer = this._settingsConfig?.server || {};
    const nextBind = document.getElementById('settingBindAll')?.checked ?? true;
    const requiresRestart = (portVal !== Number(prevServer.port || 3000)) || (nextBind !== (prevServer.bind_all_interfaces !== false));

    const payload = {
      playback: {
        preferred_quality: document.getElementById('settingQuality')?.value || '1080p',
        auto_next_episode: document.getElementById('settingAutoNext')?.checked ?? true,
        default_mode: document.getElementById('settingAudio')?.value || 'sub',
        auto_rotate_fullscreen: document.getElementById('settingAutoRotate')?.checked ?? true,
      },
      server: {
        port: portVal,
        auto_launch_browser: document.getElementById('settingAutoLaunch')?.checked ?? true,
        bind_all_interfaces: nextBind,
      }
    };

    try {
      const res = await fetch(`${this.apiUrl}/api/settings`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (data.success) {
        this._settingsConfig = data.config;
        const autoNextEl = document.getElementById('autoNextCheck');
        if (autoNextEl) autoNextEl.checked = data.config?.playback?.auto_next_episode !== false;
        this.syncSubDubButton();
        this.syncAutoRotateToNative();
        if (typeof this._updateSettingsDirty === 'function') this._updateSettingsDirty();
        this.showToast(
          requiresRestart ? 'Settings saved. Restart Erumi to apply port/LAN changes.' : 'Settings saved successfully!',
          requiresRestart ? 'warning' : 'success'
        );
        this.closeSettingsModal();
      } else {
        this.showToast('Failed to save settings.', 'error');
      }
    } catch (e) {
      this.showToast('Error saving settings: ' + e.message, 'error');
    }
  }


  /* ══════════════════════════════════════════════════════════════
     FEATURE v2.8 — Franchise / Season Switcher
     ══════════════════════════════════════════════════════════════ */

  toggleSeasonDropdown() {
    const wrap = document.getElementById('seasonSwitcherWrap');
    if (!wrap) return;
    const willOpen = !wrap.classList.contains('open');
    wrap.classList.toggle('open', willOpen);
    if (this._seasonCloseListener) {
      document.removeEventListener('click', this._seasonCloseListener);
      this._seasonCloseListener = null;
    }
    if (willOpen) {
      this._seasonCloseListener = (e) => {
        if (!wrap.contains(e.target)) {
          wrap.classList.remove('open');
          document.removeEventListener('click', this._seasonCloseListener);
          this._seasonCloseListener = null;
        }
      };
      setTimeout(() => {
        if (this._seasonCloseListener) document.addEventListener('click', this._seasonCloseListener);
      }, 10);
    }
  }

  async loadFranchiseSwitcher(anime) {
    const wrap = document.getElementById('seasonSwitcherWrap');
    const menu = document.getElementById('seasonDropdownMenu');
    const labelEl = document.getElementById('seasonSelectLabel');
    if (!wrap || !menu) return;
    const seq = (this._franchiseSeq = (this._franchiseSeq || 0) + 1);
    wrap.style.display = 'none';
    menu.innerHTML = '';

    try {
      const url = new URL(`${this.apiUrl}/api/metadata`);
      url.searchParams.set('q', this.cleanTitleForSearch(anime.title));
      if (anime.year) url.searchParams.set('year', String(anime.year));
      const res = await fetch(url.toString(), { signal: timeoutSignal(10000) });
      const json = await res.json();
      if (seq !== this._franchiseSeq) return;
      if (!json.success || !json.data) return;

      const meta = json.data;
      const relations = meta.relations?.edges || [];

      // Valid anime formats for franchise switching (includes ONA, SPECIAL, MOVIE, TV)
      const validFormats = new Set(['TV', 'TV_SHORT', 'ONA', 'MOVIE', 'SPECIAL', 'OVA']);

      // Collect related entries, deduplicated by AniList ID
      const currentId = meta.id || null;
      const seenIds = new Set();
      if (currentId) seenIds.add(currentId);

      const relatedEntries = [];
      for (const edge of relations) {
        const node = edge.node;
        if (!node) continue;
        const rType = edge.relationType;
        if (rType !== 'SEQUEL' && rType !== 'PREQUEL' && rType !== 'SIDE_STORY') continue;
        if (node.format && !validFormats.has(node.format)) continue;

        // Skip promotional chibi mini shorts (e.g. 30s mini animations)
        const titleLower = (node.title?.english || node.title?.romaji || '').toLowerCase();
        if (
          titleLower.includes('petit') ||
          titleLower.includes('mini animation') ||
          titleLower.includes('date movie') ||
          titleLower.includes('collab mini') ||
          titleLower.includes('fashion check')
        ) {
          continue;
        }

        if (seenIds.has(node.id)) continue;
        seenIds.add(node.id);
        relatedEntries.push({ node, relationType: rType });
      }

      // Need at least 1 related season to show the switcher
      if (relatedEntries.length === 0) return;

      // Current season info
      const currentYear = meta.seasonYear || anime.year || 9999;
      const currentTitle = anime.title || meta.title?.english || meta.title?.romaji || 'Current Season';

      const allEntries = [
        {
          displayTitle: currentTitle,
          year: currentYear,
          isCurrent: true,
          node: meta,
          relationType: 'CURRENT'
        },
        ...relatedEntries.map(({ node, relationType }) => ({
          displayTitle: node.title?.english || node.title?.romaji || 'Season',
          year: node.seasonYear || 9999,
          isCurrent: false,
          node,
          relationType
        }))
      ];

      // Sort by year ascending (earliest season first)
      allEntries.sort((a, b) => (a.year || 9999) - (b.year || 9999));

      // Determine label for the dropdown button
      const currentSeasonInfo = this.getSeasonAndPart(anime.title);
      const currentIdx = allEntries.findIndex(e => e.isCurrent);
      let shortSeasonName = '';
      if (currentSeasonInfo.season) {
        shortSeasonName = `Season ${currentSeasonInfo.season}`;
        if (currentSeasonInfo.part) shortSeasonName += ` Part ${currentSeasonInfo.part}`;
      } else if (currentIdx >= 0) {
        shortSeasonName = `Season ${currentIdx + 1}`;
      } else {
        shortSeasonName = 'Current Season';
      }

      // Display clean descriptive title in the button label
      let buttonLabel = currentTitle;
      if (shortSeasonName && !buttonLabel.toLowerCase().includes('season') && !buttonLabel.toLowerCase().includes('part')) {
        buttonLabel = `${shortSeasonName}: ${buttonLabel}`;
      }
      if (labelEl) {
        labelEl.textContent = buttonLabel;
        labelEl.title = buttonLabel;
      }

      // Render dropdown items in chronological order
      allEntries.forEach((entry) => {
        const itemBtn = document.createElement('button');
        itemBtn.className = 'season-dropdown-item' + (entry.isCurrent ? ' active' : '');
        itemBtn.type = 'button';
        const tagLabel = entry.isCurrent ? 'Current' : entry.relationType.toLowerCase().replace('_', ' ');
        const yearStr = (entry.year && entry.year !== 9999) ? `${entry.year}` : '';
        const fmtStr = entry.node?.format ? entry.node.format : '';
        const metaStr = [yearStr, fmtStr].filter(Boolean).join(' · ');

        itemBtn.innerHTML = `
          <div class="season-dropdown-item-main">
            <span class="season-dropdown-item-title">${escapeHtml(entry.displayTitle)}</span>
            ${metaStr ? `<span class="season-dropdown-item-meta">${escapeHtml(metaStr)}</span>` : ''}
          </div>
          <span class="season-dropdown-item-tag">${escapeHtml(tagLabel)}</span>
        `;

        if (entry.isCurrent) {
          itemBtn.onclick = () => wrap.classList.remove('open');
        } else {
          itemBtn.onclick = () => {
            wrap.classList.remove('open');
            const relatedAnime = {
              title: entry.displayTitle,
              name: entry.node.title?.romaji || entry.displayTitle,
              englishName: entry.node.title?.english || entry.displayTitle,
              year: entry.node.seasonYear || null,
              index: 1,
              mode: 'direct',
              session: null,
              episodes: [],
              genres: []
            };
            this.openWatchView(relatedAnime, 0);
          };
        }
        menu.appendChild(itemBtn);
      });

      wrap.style.display = 'inline-flex';
      if (window.feather) feather.replace();
    } catch (err) {
      console.warn('[Yorumi] loadFranchiseSwitcher failed:', err);
    }
  }

  /* ══════════════════════════════════════════════════════════════
     FEATURE v2.8 — Sub/Dub Quick Toggle
     ══════════════════════════════════════════════════════════════ */

  toggleSubDub() {
    const audioSel = document.getElementById('settingAudio');
    const current = audioSel?.value || this._settingsConfig?.playback?.default_mode || 'sub';
    const next = current === 'sub' ? 'dub' : 'sub';
    if (audioSel) audioSel.value = next;
    if (this._settingsConfig?.playback) {
      this._settingsConfig.playback.default_mode = next;
    }
    fetch(`${this.apiUrl}/api/settings`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ playback: { default_mode: next } })
    }).catch(() => {});

    this.syncSubDubButton();

    const overlay = document.getElementById('inplayerErrorOverlay');
    if (overlay) overlay.style.display = 'none';

    if (this.currentEpisodes && this.currentEpIndex >= 0) {
      this.playEpisode(this.currentEpIndex);
    }
    this.showToast(`Switched to ${next.toUpperCase()}`, 'info');
  }

  syncSubDubButton() {
    const audioSel = document.getElementById('settingAudio');
    const current = audioSel?.value || 'sub';
    const label = document.getElementById('subDubToggleText');
    const btn = document.getElementById('subDubToggleBtn');
    if (label) label.textContent = current.toUpperCase();
    if (btn) {
      btn.classList.toggle('is-dub', current === 'dub');
    }
  }

  /* ══════════════════════════════════════════════════════════════
     FEATURE v2.8 — Playback Speed Control
     ══════════════════════════════════════════════════════════════ */

  toggleSpeedDropdown() {
    const dd = document.getElementById('speedDropdown');
    if (!dd) return;
    const willOpen = !dd.classList.contains('open');
    dd.classList.toggle('open', willOpen);
    if (this._speedCloseListener) {
      document.removeEventListener('click', this._speedCloseListener);
      this._speedCloseListener = null;
    }
    if (willOpen) {
      this._speedCloseListener = (e) => {
        if (!document.getElementById('speedControlWrap')?.contains(e.target)) {
          dd.classList.remove('open');
          document.removeEventListener('click', this._speedCloseListener);
          this._speedCloseListener = null;
        }
      };
      setTimeout(() => {
        if (this._speedCloseListener) document.addEventListener('click', this._speedCloseListener);
      }, 10);
    }
  }

  setPlaybackSpeed(rate) {
    this._playbackRate = rate;
    if (this.videoPlayer) this.videoPlayer.playbackRate = rate;
    const lbl = document.getElementById('speedLabel');
    if (lbl) lbl.textContent = rate === 1 ? '1\u00d7' : `${rate}\u00d7`;
    const dd = document.getElementById('speedDropdown');
    if (dd) {
      dd.querySelectorAll('.speed-dropdown-item').forEach(btn => {
        btn.classList.toggle('active', parseFloat(btn.textContent) === rate);
      });
      dd.classList.remove('open');
    }
  }

  /* ══════════════════════════════════════════════════════════════
     FEATURE v2.8 — Skip Intro
     ══════════════════════════════════════════════════════════════ */

  skipIntro() {
    if (!this.videoPlayer) return;
    this.videoPlayer.currentTime += 85;
    const btn = document.getElementById('skipIntroBtn');
    if (btn) btn.classList.remove('visible');
    this._skipIntroDismissed = true;
  }

  _startSkipIntroWatcher() {
    if (this._skipIntroTimerId) clearInterval(this._skipIntroTimerId);
    this._skipIntroDismissed = false;
    const btn = document.getElementById('skipIntroBtn');
    if (!btn || !this.videoPlayer) return;
    btn.classList.remove('visible');

    this._skipIntroTimerId = setInterval(() => {
      const t   = this.videoPlayer?.currentTime || 0;
      const dur = this.videoPlayer?.duration   || 0;
      // Show the Skip Intro button during 30–150 s, hide if user already clicked it
      if (!this._skipIntroDismissed && t >= 30 && t <= 150 && dur > 200) {
        btn.classList.add('visible');
      } else {
        btn.classList.remove('visible');
      }
    }, 1000);
  }

  /* ══════════════════════════════════════════════════════════════
     FEATURE v2.8 — In-Player Error Recovery Overlay
     ══════════════════════════════════════════════════════════════ */

  showInPlayerError(msg) {
    msg = msg || 'Stream failed to load. Try Retry, switch audio, or open in MPV.';
    const overlay = document.getElementById('inplayerErrorOverlay');
    const msgEl   = document.getElementById('inplayerErrorMsg');
    if (!overlay) return;
    if (msgEl) msgEl.textContent = msg;
    overlay.style.display = 'flex';
    if (window.feather) feather.replace();
  }

  hideInPlayerError() {
    const overlay = document.getElementById('inplayerErrorOverlay');
    if (overlay) overlay.style.display = 'none';
  }

  retryStream() {
    this.hideInPlayerError();
    if (this.currentEpisodes && this.currentEpIndex >= 0) {
      this.playEpisode(this.currentEpIndex);
    }
  }

  /* ══════════════════════════════════════════════════════════════
     FEATURE v2.8 — Upcoming / Unreleased Season State
     ══════════════════════════════════════════════════════════════ */

  showUpcomingState(title, nextAiringEpisode) {
    title = title || '';
    let airingInfo = '';
    if (nextAiringEpisode && nextAiringEpisode.timeUntilAiring) {
      const days = Math.ceil(nextAiringEpisode.timeUntilAiring / 86400);
      airingInfo = `<div class="upcoming-airing-badge"><i data-feather="clock"></i><span>Episode ${escapeHtml(nextAiringEpisode.episode)} airs in ${days} day${days !== 1 ? 's' : ''}</span></div>`;
    }
    const html = `
      <div class="upcoming-state-card">
        <div class="upcoming-state-icon"><i data-feather="clock"></i></div>
        <p class="upcoming-state-title">Coming Soon</p>
        <p class="upcoming-state-sub">${title ? `<strong>${escapeHtml(title)}</strong> hasn\u2019t aired yet. ` : ''}Check back closer to the premiere date.</p>
        ${airingInfo}
      </div>
    `;
    this.sidebarEpisodesList.innerHTML = html;
    this.sidebarEpCount.textContent = 'Not yet aired';
    if (window.feather) feather.replace();
  }

  /* ══════════════════════════════════════════════════════════════
     FEATURE v2.8 — Genre Filter Chips
     ══════════════════════════════════════════════════════════════ */

  async loadGenreFilter(genre) {
    if (!genre || genre.toLowerCase() === 'all') {
      return this.loadLatest();
    }

    // Make sure browse view is visible
    this.showBrowseView();

    // Ensure genre chips row is displayed
    const genreRow = document.getElementById('genreChipsRow');
    if (genreRow) genreRow.style.display = 'flex';
    if (this.libraryFilterBar) this.libraryFilterBar.style.display = 'none';
    this._currentGenre = genre;
    document.title = `${genre} Anime — Erumi`;

    // Update active chip highlight accurately using dataset
    document.querySelectorAll('.genre-chip-btn').forEach(btn => {
      const g = btn.dataset.genre || btn.textContent.trim();
      btn.classList.toggle('active', g.toLowerCase() === genre.toLowerCase());
    });

    // Clear category pill active states
    document.querySelectorAll('.filter-pills .pill').forEach(p => p.classList.remove('active'));

    this.showLoader(`Browsing ${genre} anime...`);
    this.currentMode = 'genre';
    this.sectionTitle.textContent = `${genre} Anime`;
    this.sectionSubtitle.textContent = `Top ${genre} anime releases`;
    if (this.heroSection) this.heroSection.style.display = 'none';

    const recoSection = document.getElementById('recommendationsSection');
    if (recoSection) recoSection.style.display = 'none';
    if (this.continueWatchingSection) this.continueWatchingSection.style.display = 'none';

    const gSeq = (this._genreSeq = (this._genreSeq || 0) + 1);
    try {
      const res = await fetch(`${this.apiUrl}/api/browse?genre=${encodeURIComponent(genre)}&limit=36`);
      const json = await res.json();
      if (gSeq !== this._genreSeq || this.currentMode !== 'genre') return;
      this.hideLoader();

      if (json.success && json.data && json.data.results && json.data.results.length > 0) {
        this.hideError();
        this.renderAnimeGrid(json.data.results, { mode: 'direct' });
      } else {
        this.showError(`No ${genre} anime found. Try selecting another genre.`);
        if (this.emptyActions) {
          this.emptyActions.innerHTML = `<button type="button" class="btn btn-primary" onclick="app.loadLatest()">Back to Latest</button>`;
        }
      }
    } catch (e) {
      if (gSeq !== this._genreSeq || this.currentMode !== 'genre') return;
      this.hideLoader();
      this.showError(`Could not load ${genre} anime: ${e.message}`);
      if (this.emptyActions) {
        this.emptyActions.innerHTML = `<button type="button" class="btn btn-primary" onclick="app.loadLatest()">Back to Latest</button>`;
      }
    }
  }

  async clearBackendCache() {
    try {
      const res = await fetch(`${this.apiUrl}/api/cache/clear`, { method: 'POST' });
      const data = await res.json();
      if (data.success) {
        const el = document.getElementById('statCliCache');
        if (el) el.textContent = '0';
        this.showToast('In-memory cache cleared!', 'success');
      }
    } catch (e) {
      this.showToast('Failed to clear cache.', 'error');
    }
  }

  clearBrowserCache() {
    try {
      localStorage.removeItem('erumi_meta_cache_v2');
      this.metaCache = {};
      if ('caches' in window) {
        caches.keys().then(keys => Promise.all(keys.map(k => caches.delete(k)))).catch(() => {});
      }
      this.showToast('Browser image & metadata cache reset!', 'success');
    } catch (e) {
      this.showToast('Failed to clear browser cache.', 'error');
    }
  }
}

// Initialize application on DOM ready
document.addEventListener('DOMContentLoaded', () => {
  window.app = new ErumiApp();

  // Only register Service Worker on non-desktop web/LAN origins (avoid stale cache inside WebView2)
  if ('serviceWorker' in navigator) {
    const isDesktop = !!window.pywebview || document.body.classList.contains('is-pywebview') || window.location.hostname === '127.0.0.1';
    window.addEventListener('load', () => {
      if (isDesktop || window.pywebview) {
        navigator.serviceWorker.getRegistrations().then(regs => regs.forEach(r => r.unregister())).catch(() => {});
      } else {
        navigator.serviceWorker.register('/sw.js')
          .then(reg => console.log('Service Worker registered successfully:', reg.scope))
          .catch(err => console.warn('Service Worker registration failed:', err));
      }
    });
  }
});
