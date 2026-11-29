/* ID-5100 web head — minimal service worker.
 * Purpose: PWA installability (Chrome/Android) + resilient shell.
 * Strategy:
 *  - hashed build assets (/assets/*): cache-first, immutable (content-hashed names)
 *  - navigation + everything else: network passthrough (falls back to the
 *    cached index.html when the network is down, so the installed app still
 *    opens and explains the connection state; the bridge is live-only)
 * Deliberately NO cache of /bridge-api/ — rig state must never be stale.
 */
const VERSION = 'v1';
const SHELL = `${VERSION}-shell`;
const ASSETS = `${VERSION}-assets`;
const CORE = ['/', '/manifest.webmanifest', '/icons/icon-192.png', '/icons/icon-512.png', '/apple-touch-icon.png'];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(SHELL).then((c) => Promise.allSettled(CORE.map((u) => c.add(u)))).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then((keys) => Promise.all(
      keys.filter((k) => k !== SHELL && k !== ASSETS).map((k) => caches.delete(k))
    )).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;

  // NEVER serve rig traffic from cache
  if (url.pathname.startsWith('/bridge-api/')) return;

  if (url.pathname.startsWith('/assets/')) {
    e.respondWith(
      caches.match(req).then((hit) => hit || fetch(req).then((res) => {
        const copy = res.clone();
        caches.open(ASSETS).then((c) => c.put(req, copy));
        return res;
      }).catch(() => new Response('offline', { status: 503, headers: { 'Content-Type': 'text/plain' } })))
    );
    return;
  }

  if (req.mode === 'navigate') {
    e.respondWith(
      fetch(req).catch((err) =>
        caches.match('/').then((hit) => hit || Promise.reject(err))
      )
    );
    return;
  }
  // everything else: passthrough
});
