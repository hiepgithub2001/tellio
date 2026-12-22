// Keep review data and media on their normal authenticated network paths.
// Navigation preload avoids waiting for the worker to start on app launch.
self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    if (self.registration.navigationPreload) {
      await self.registration.navigationPreload.enable();
    }
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.mode !== "navigate" || url.origin !== self.location.origin || url.pathname !== "/") {
    return;
  }
  event.respondWith((async () => {
    try {
      return (await event.preloadResponse) || await fetch(event.request);
    } catch (_) {
      return new Response(`<!doctype html>
        <html lang="en"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <meta name="theme-color" content="#15181e"><title>Tellio Studio</title>
        <style>body{margin:2rem;background:#111318;color:#f2f0eb;font:16px/1.5 system-ui,sans-serif}
        a{color:#e5b778}</style></head>
        <body><h1>Tellio Studio</h1><p>Connect to Tailscale and try again to access your film projects.</p>
        <a href="/">Try again</a></body></html>`,
      {status: 503, headers: {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}});
    }
  })());
});
