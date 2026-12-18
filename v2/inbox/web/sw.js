"use strict";

// For navigations controlled by the installed app, keep share parameters
// out of the request sent to the relay. No cache or offline storage.
self.addEventListener("fetch", event => {
  const req = event.request;
  if (req.mode !== "navigate" || req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin === self.location.origin && url.pathname === "/" && url.search) {
    event.respondWith(fetch("/", {cache:"no-store", referrerPolicy:"no-referrer"}));
  }
});
