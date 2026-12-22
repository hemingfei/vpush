/* V Push Service Worker —— network-first：静态外壳离线可用，API 永不缓存 */
const CACHE = "dav-shell-65e7a96a4e4a";
const SHELL = [
  "/",
  "/app.d24cc88dfc47.js",
  // asset-modules:start
  "/core/dialog.7687bbb78d96.js",
  "/core/html.817ab2339b89.js",
  "/core/icons.23f0669a7a7d.js",
  "/core/lightbox.362ec10437b5.js",
  "/core/platforms.4ca4d56112a2.js",
  "/views/admin/cicc.0cd7529b8514.js",
  "/views/admin/codes.0448f2182b10.js",
  "/views/admin/dashboard.6b0bd4140ad5.js",
  "/views/admin/ima-collector.f5df4416f5ed.js",
  "/views/admin/infra.ce3f202d382a.js",
  "/views/admin/knowledge.04e8c4660166.js",
  "/views/admin/kol.ec08925bc2fb.js",
  "/views/admin/news.84e45f034b03.js",
  "/views/admin/users.133003fe2c0f.js",
  "/views/feishu-personal.d74ec140be8a.js",
  "/views/holdings.7dac06e8828d.js",
  "/views/ima.4ee73e107acf.js",
  "/views/market.b64771017dd0.js",
  "/views/mx-kol-holdings.453fc3e82b53.js",
  "/views/mx-views.a59432167a9b.js",
  "/views/news.e0a43a6d3173.js",
  "/views/post-card-export.27dbd2f5c5fa.js",
  "/views/push-settings.44b214df22ef.js",
  // asset-modules:end
  "/style.a107527be7b0.css",
  "/mx-views.c676e4943480.css",
  "/holdings.7270168e6a4f.css",
  "/mx-kol-holdings.a2574defb0f4.css",
  "/vendor/design-tokens.a9ab42f1db7a.css",
  "/logo-mark.svg",
  "/icon-192.png",
  "/icon-512.png",
  "/icon-192-dark.png",
  "/icon-512-dark.png",
  "/manifest.webmanifest",
  "/manifest-dark.webmanifest",
];

self.addEventListener("install", (e) => {
  e.waitUntil(
    caches.open(CACHE)
      .then((c) => c.addAll(SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  let url;
  try {
    url = new URL(e.request.url);
  } catch {
    return;
  }
  if (e.request.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) return; // 动态数据永不缓存
  if (e.request.mode === "navigate") {
    e.respondWith(networkFirstNavigate(e.request));
    return;
  }
  e.respondWith(networkFirst(e.request));
});

self.addEventListener("push", (e) => {
  let data = {};
  try {
    data = e.data ? e.data.json() : {};
  } catch {
    data = { body: e.data ? e.data.text() : "" };
  }
  // 仅通知页面有变化，消息内容仍由页面按当前登录用户的权限拉取。
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(windows => {
    for (const client of windows) client.postMessage({ type: "vpush-update" });
  }));
  e.waitUntil(self.registration.showNotification(data.title || "VPush", {
    body: data.body || "",
    icon: "/icon-192.png",
    badge: "/icon-192.png",
    data: { url: data.url || "/" },
    tag: data.tag || "vpush",
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || "/";
  e.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of windows) {
      if ("focus" in client) {
        await client.focus();
        if ("navigate" in client && url) await client.navigate(url);
        return;
      }
    }
    await self.clients.openWindow(url);
  })());
});

async function networkFirstNavigate(req) {
  try {
    const fresh = await fetch(req, { cache: "reload" });
    if (fresh && fresh.ok) return fresh;
  } catch {
    /* 离线 */
  }
  return (await caches.match("/")) || Response.error();
}

async function networkFirst(req) {
  let fresh;
  try {
    // cache:"reload" 绕过 HTTP 缓存：CF 会给裸 URL 模块强加 4h 浏览器缓存，
    // 不绕过的话「网络优先」会被浏览器缓存短路，发版后模块最长滞后 4 小时
    fresh = await fetch(req, { cache: "reload" });
  } catch {
    const cached = await caches.match(req, { ignoreSearch: true });
    return cached || Response.error();
  }
  if (fresh && fresh.ok && fresh.type === "basic") {
    // 后台写缓存：Cache.put 对 206（大文件 Range）等响应会抛错，
    // 绝不能影响已经拿到的网络响应
    let cacheKey;
    try {
      // 用裸路径作缓存键，避免 ?v= 版本号 query 撑爆缓存
      cacheKey = new Request(new URL(req.url).pathname);
    } catch {
      return fresh;
    }
    caches.open(CACHE)
      .then((cache) => cache.put(cacheKey, fresh.clone()))
      .catch(() => {});
  }
  return fresh;
}
