/* BolPotli Service Worker — Safe public app-shell caching for true offline launch.
 * NEVER caches: /v1/*, /transcribe, /mode, /health*, /auth*, Supabase tokens,
 * magic links, private recordings, transcripts, share links, AI responses,
 * or any URL containing query strings or hash fragments.
 */
const CACHE_NAME = 'bolpotli-shell-v5';
const STATIC_ASSETS = [
  '/',
  '/manifest.webmanifest',
  '/static/brand/potlu.svg',
  '/static/brand/potlu-animated.svg',
  '/static/brand/potlu-listening.svg',
  '/static/brand/potlu-thinking.svg',
  '/static/brand/potlu-saved.svg',
  '/static/brand/potlu-no-results.svg',
  '/static/brand/potlu-offline.svg',
  '/static/icons/favicon.svg',
  '/static/icons/favicon.ico',
  '/static/icons/favicon-16.png',
  '/static/icons/favicon-32.png',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
  '/static/icons/icon-maskable-512.png',
  '/static/icons/apple-touch-icon.png',
];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(cache => cache.addAll(STATIC_ASSETS))
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

function isSafeStatic(request) {
  if (request.method !== 'GET') return false;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return false;
  // Never cache URLs with query strings or hash tokens (auth callbacks, invites, filters)
  if (url.search || url.hash) return false;
  if (url.pathname.startsWith('/v1/')) return false;
  if (url.pathname.startsWith('/transcribe')) return false;
  if (url.pathname.startsWith('/mode')) return false;
  if (url.pathname.startsWith('/health')) return false;
  if (url.pathname.startsWith('/auth')) return false;
  return STATIC_ASSETS.includes(url.pathname);
}

self.addEventListener('fetch', event => {
  if (!isSafeStatic(event.request)) {
    return;
  }
  const url = new URL(event.request.url);
  // Network-first for the public HTML shell so deployments update cleanly while supporting true offline launch
  if (event.request.mode === 'navigate' || url.pathname === '/') {
    event.respondWith(
      fetch(event.request)
        .then(resp => {
          if (resp && resp.ok && resp.type === 'basic') {
            const clone = resp.clone();
            caches.open(CACHE_NAME).then(c => c.put('/', clone));
          }
          return resp;
        })
        .catch(() => caches.match('/'))
    );
    return;
  }
  // Cache-first for versioned static icons & manifest
  event.respondWith(
    caches.match(event.request).then(cached => cached || fetch(event.request).then(resp => {
      if (resp && resp.ok && resp.type === 'basic') {
        const clone = resp.clone();
        caches.open(CACHE_NAME).then(c => c.put(event.request, clone));
      }
      return resp;
    }))
  );
});

self.addEventListener('message', event => {
  if (!event.data) return;
  if (event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  } else if (event.data.type === 'CLEAR_CACHE') {
    event.waitUntil(caches.keys().then(keys => Promise.all(keys.map(k => caches.delete(k)))));
  }
});
