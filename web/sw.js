/* UniShare 离线外壳：只缓存页面与图标，API 永远走网络 */
const CACHE = "unishare-v1";
const SHELL = [
  "/",
  "/manifest.webmanifest",
  "/assets/icons/icon-192.png",
  "/assets/icons/icon-512.png",
  "/assets/unishare.ico",
  "/assets/unishare-256.png"
];

self.addEventListener("install", e => {
  e.waitUntil(
    caches.open(CACHE).then(c => Promise.all(SHELL.map(u =>
      // no-store：绕开 WebView 的 HTTP 缓存（壳文件 mtime 停在打包时刻，
      // 启发式缓存会把旧页面当新鲜的存数周，2026-11-30 事故）
      fetch(u, {cache: "no-store"}).then(r => c.put(u, r)).catch(() => {})
    ))).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", e => {
  e.waitUntil(
    caches.keys()
      .then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (url.pathname.startsWith("/api/")) return;          // 数据接口不缓存

  if (url.pathname === "/" || url.pathname === "/index.html") {
    e.respondWith(
      fetch(req.url, {cache: "no-store", credentials: "same-origin"})
        .then(r => { const copy = r.clone(); caches.open(CACHE).then(c => c.put("/", copy)); return r; })
        .catch(() => caches.match("/"))
    );
    return;
  }
  e.respondWith(
    caches.match(req).then(hit => hit || fetch(req).then(res => {
      if (res.ok) { const copy = res.clone(); caches.open(CACHE).then(c => c.put(req, copy)); }
      return res;
    }))
  );
});
