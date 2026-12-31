// The phone's service worker (Plan 5b): installability, Web Push notices and the tap back to an item.
// It caches only the manifest, the two icons and the offline page; every other request (the page, its scripts,
// /api/*) goes to the network as if no worker were there. v0.14.4: a page open (a navigation) that cannot reach the
// box gets the offline page ("Can't reach the box", Retry) instead of the browser's own error. v0.14.6: so does a page
// open that the HTTPS proxy answers 502/503/504 (the box restarting behind tailscale serve), and the offline page
// retries by itself. A classic script, registered from boot.js with scope "/".
const SHELL_CACHE = "dragonos-shell-v4";   // v4: the offline page retries (v3: the offline page; v2: Hearth colours)
const PROXY_DOWN = new Set([502, 503, 504]);
const OFFLINE = "/static/offline.html";
const SHELL = ["/static/manifest.webmanifest", "/static/icon-192.png", "/static/icon-512.png", OFFLINE];
const ICON = "/static/icon-192.png";
const FALLBACK = { title: "DragonOS", body: "Something needs you", tag: "dragonos-needs-you", url: "/?mode=phone" };

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys()
    .then((names) => Promise.all(names.filter((name) => name !== SHELL_CACHE).map((name) => caches.delete(name))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.mode === "navigate" && url.origin === self.location.origin) {
    // the page itself from the network, always; the offline page only when the network fails
    const offline = (fallback) => caches.match(OFFLINE).then((hit) => hit || fallback || Response.error());
    event.respondWith(fetch(event.request)
      .then((r) => (r && PROXY_DOWN.has(r.status) ? offline(r) : r), () => offline(null)));
    return;
  }
  if (url.origin !== self.location.origin || !SHELL.includes(url.pathname)) return;   // the network serves it
  event.respondWith(caches.match(event.request).then((hit) => hit || fetch(event.request)));
});

function readPayload(event) {
  try {
    const data = event.data ? event.data.json() : null;
    if (data && typeof data.title === "string" && data.title) return data;
  } catch (err) {
    // not JSON: the fixed notice below
  }
  return FALLBACK;
}

self.addEventListener("push", (event) => {
  const data = readPayload(event);
  // renotify: a notice that replaces one with the same tag alerts again (sound, vibration) instead of updating
  // the tray text silently.
  event.waitUntil(self.registration.showNotification(data.title, {
    body: data.body, tag: data.tag || FALLBACK.tag, renotify: true, icon: ICON, data: { url: data.url },
  }));
});

async function openItem(url) {
  const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  const target = new URL(url);
  const open = windows.find((client) => new URL(client.url).origin === target.origin);
  if (!open) return self.clients.openWindow(target.href);
  await open.focus();
  try {
    return await open.navigate(target.href);
  } catch (err) {
    // navigate() rejects for a window this worker does not control (e.g. after a hard reload): open one instead
    return self.clients.openWindow(target.href);
  }
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const wanted = (event.notification.data && event.notification.data.url) || FALLBACK.url;
  event.waitUntil(openItem(new URL(wanted, self.registration.scope).href));
});
