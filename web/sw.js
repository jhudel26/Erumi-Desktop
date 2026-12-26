const CACHE_NAME = 'erumi-pwa-v23';
const OFFLINE_PAGE = '/offline.html';

const ASSETS = [
  '/',
  '/index.html',
  '/offline.html',
  '/style.css',
  '/style.css?v=2.9.0',
  '/manga.css',
  '/manga.css?v=2.9.0',
  '/erumi_desktop_shell.css',
  '/erumi_desktop_shell.css?v=2.9.0',
  '/app.js',
  '/app.js?v=2.9.0',
  '/manga.js',
  '/manga.js?v=2.9.0',
  '/erumi_desktop_shell.js',
  '/erumi_desktop_shell.js?v=2.9.0',
  '/hls.min.js',
  '/feather.min.js',
  '/erumi.png',
  '/site.webmanifest',
  '/favicon.ico',
  '/favicon-16x16.png',
  '/favicon-32x32.png',
  '/apple-touch-icon.png',
  '/android-chrome-192x192.png',
  '/android-chrome-512x512.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) =>
      Promise.allSettled(ASSETS.map((url) => cache.add(url)))
    )
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key))
      )
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  if (event.request.method !== 'GET') return;

  const url = new URL(event.request.url);
  const path = url.pathname.toLowerCase();

  // Only handle same-origin static assets; skip API routes, proxies, media segments, and third-party CDNs
  if (
    url.origin !== self.location.origin ||
    path.startsWith('/api/') ||
    path.includes('/stream') ||
    /\.(m3u8|ts|m4s|aac|mp4|key|vtt)$/.test(path)
  ) {
    return;
  }

  if (event.request.mode === 'navigate') {
    event.respondWith(
      fetch(event.request).catch(() =>
        caches.match(OFFLINE_PAGE).then((res) => res || caches.match('/'))
      )
    );
    return;
  }

  event.respondWith(
    caches.match(event.request).then((cachedResponse) => {
      const fetchPromise = fetch(event.request)
        .then((networkResponse) => {
          if (networkResponse && networkResponse.status === 200) {
            const clone = networkResponse.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(event.request, clone));
          }
          return networkResponse;
        })
        .catch((err) => {
          if (cachedResponse) return cachedResponse;
          if (event.request.destination === 'image') {
            return caches.match('/erumi.png');
          }
          throw err;
        });
      return cachedResponse || fetchPromise;
    })
  );
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
  if (event.data && event.data.type === 'CLEAR_CACHE') {
    event.waitUntil(
      caches.keys().then((keys) => Promise.all(keys.map((key) => caches.delete(key))))
    );
  }
});