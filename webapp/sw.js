"use strict";
// Keeps the site itself available without internet. Data (/api) is never cached here.
const CACHE = "sklad-shell-53";
const SHELL = ["/", "/static/app.css", "/static/app.js", "/static/fx.js", "/static/gsap.min.js", "/static/lenis.min.js", "/static/extra.js", "/static/invoice.js", "/static/transit.js", "/static/trips.js", "/static/boxes.js", "/static/i18n.js", "/static/uz.js", "/manifest.webmanifest", "/icon.svg"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.startsWith("/k/")) { // a personal address: without internet it shows the saved page
    e.respondWith(fetch(e.request).catch(() => caches.match("/")));
    return;
  }
  if (!SHELL.includes(url.pathname) && !url.pathname.startsWith("/photo/")) return;
  // the network first, so an update of the program is seen at once
  e.respondWith(fetch(e.request).then((response) => {
    if (response.ok) { const copy = response.clone(); caches.open(CACHE).then((c) => c.put(e.request, copy)); }
    return response;
  }).catch(() => caches.match(e.request, { ignoreSearch: true })));
});
