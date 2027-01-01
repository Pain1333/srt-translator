self.addEventListener('install', e => e.waitUntil(self.skipWaiting()));
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  const u = e.request.url;
  if (u.startsWith(self.location.origin + '/static/') || u === self.location.origin + '/' || u.endsWith('.html')) {
    e.respondWith(caches.open('yessnap-v1').then(c => c.match(e.request).then(r => r || fetch(e.request).then(f => { c.put(e.request, f.clone()); return f; }))));
  }
});