// Service worker: lets the dashboard show notifications via registration.showNotification,
// which keeps working while the tab is in the background (and is required on Android Chrome).
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const c of all) { if ('focus' in c) { c.postMessage({ type: 'open_signal', data: event.notification.data }); return c.focus(); } }
    return self.clients.openWindow(url);
  })());
});
