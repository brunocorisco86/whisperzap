// Service Worker minimalista — Mnemosine / WhisperZap
// Apenas habilita instalação PWA e cache leve de assets estáticos.
// Nunca faz cache de rotas /api/, /auth/ ou /health.

const CACHE_NAME = 'mnemosine-pwa-v1';
const STATIC_ASSETS = [
  '/mnemosine/static/css/style.css',
  '/mnemosine/static/favicon.svg',
  '/mnemosine/static/images/icon-192.png',
  '/mnemosine/static/images/icon-512.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS).catch(() => {}))
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  // Nunca intercepta API, auth, health ou origens externas
  if (
    url.origin !== self.location.origin ||
    url.pathname.includes('/api/') ||
    url.pathname.includes('/auth/') ||
    url.pathname.endsWith('/health')
  ) {
    return;
  }

  // Somente assets estáticos usam cache-first com fallback de rede
  if (url.pathname.includes('/static/')) {
    event.respondWith(
      caches.match(req).then((cached) => {
        if (cached) return cached;
        return fetch(req).then((resp) => {
          if (resp && resp.status === 200) {
            const copy = resp.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, copy));
          }
          return resp;
        });
      })
    );
  }
});
