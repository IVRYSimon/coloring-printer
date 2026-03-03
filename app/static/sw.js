/**
 * MalDruck Service Worker
 * - Cache-first for thumbnails (stable images)
 * - Stale-while-revalidate for app shell
 * - Network-only for API calls
 */

const CACHE_NAME = 'maldruck-v3';
const SHELL_URLS = ['/'];

self.addEventListener('install', event => {
    event.waitUntil(
        caches.open(CACHE_NAME)
            .then(cache => cache.addAll(SHELL_URLS))
            .then(() => self.skipWaiting())
    );
});

self.addEventListener('activate', event => {
    event.waitUntil(
        caches.keys()
            .then(keys => Promise.all(
                keys.filter(key => key !== CACHE_NAME).map(key => caches.delete(key))
            ))
            .then(() => self.clients.claim())
    );
});

self.addEventListener('fetch', event => {
    const { request } = event;
    const url = new URL(request.url);

    // API calls: always network, never cache
    if (url.pathname.startsWith('/api/')) {
        return; // let browser handle normally
    }

    // Thumbnails: cache-first (they're stable, keyed by content hash)
    if (url.pathname.startsWith('/static/thumbnails/')) {
        event.respondWith(
            caches.open(CACHE_NAME).then(cache =>
                cache.match(request).then(cached => {
                    if (cached) return cached;
                    return fetch(request).then(response => {
                        if (response.ok) cache.put(request, response.clone());
                        return response;
                    }).catch(() => cached || new Response('', { status: 503 }));
                })
            )
        );
        return;
    }

    // Fonts, static assets, app shell: stale-while-revalidate
    event.respondWith(
        caches.open(CACHE_NAME).then(cache =>
            cache.match(request).then(cached => {
                const networkFetch = fetch(request).then(response => {
                    if (response.ok && request.method === 'GET') {
                        cache.put(request, response.clone());
                    }
                    return response;
                }).catch(() => cached);
                return cached || networkFetch;
            })
        )
    );
});
