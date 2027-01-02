/* 盘星定北 Service Worker
 * 目标：离线可打开；行情数据（data.js / data.json）优先取最新，失败回退缓存。
 */
const VERSION = 'fupan-v142';
const SHELL = './';
const ASSETS = [
  './index.html',
  './codes.js',
  './manifest.webmanifest',
  './icons/icon-192.png',
  './icons/icon-512.png',
  './icons/maskable-512.png',
  './assets/rules/ma1.jpg',
  './assets/rules/ma2.jpg',
  './assets/rules/ma3.jpg',
  './assets/rules/ma4.jpg',
  './assets/rules/ma5.jpg',
  './assets/rules/ma6.jpg',
  './assets/rules/ma7.jpg',
  './assets/rules/ma8.jpg',
  './assets/rules/day1.jpg',
  './assets/rules/day2.jpg',
  './assets/rules/day3.jpg',
  './assets/rules/day4.jpg',
  './assets/rules/day5.jpg',
  './assets/rules/day6.jpg',
  './assets/rules/day7.jpg',
  './assets/rules/day8.jpg',
  './assets/rules/rev1.jpg',
  './assets/rules/rev2.jpg',
  './assets/rules/rev3.jpg',
  './assets/rules/rev4.jpg',
  './assets/rules/rev5.jpg',
  './assets/rules/mid1.jpg',
  './assets/rules/mid2.jpg',
  './assets/rules/mid3.jpg',
  './assets/rules/mid4.jpg',
  './assets/rules/mid5.jpg',
  './assets/rules/kc1.jpg',
  './assets/rules/kc2.jpg',
  './assets/rules/kc3.jpg',
  './assets/rules/kc4.jpg',
  './assets/rules/kc5.jpg',
  './assets/rules/vol1.jpg',
  './assets/rules/vol2.jpg',
  './assets/rules/vol3.jpg',
  './assets/rules/vol4.jpg',
  './assets/rules/vol5.jpg',
  './assets/rules/vol5a.jpg',
  './assets/rules/vol5b.jpg',
  './assets/rules/ks1.jpg',
  './assets/rules/ks2.jpg',
  './assets/rules/ks3.jpg',
  './assets/rules/ks4.jpg',
  './assets/rules/ks5.jpg',
  './assets/rules/ks6.jpg',
  './assets/rules/ks7.jpg',
  './assets/rules/ks8.jpg',
  './assets/rules/ks9.jpg',
  './assets/rules/ksa1.jpg',
  './assets/rules/ksa2.jpg',
  './assets/rules/ksa3.jpg',
  './assets/rules/ksa4.jpg',
  './assets/rules/ksa5.jpg',
  './assets/rules/ksa6.jpg',
  './assets/rules/ksa7.jpg',
  './assets/rules/ksa8.jpg',
  './assets/rules/ksa9.jpg',
  './assets/rules/vol2b.jpg'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(VERSION).then((cache) => Promise.all(ASSETS.map((url) => {
      // index.html 必须取新版；其余素材若旧缓存已有则直接复用，版本升级不再全量重下
      if (url === './index.html') {
        return fetch(url, { cache: 'no-cache' }).then((res) => { if (res && res.ok) return cache.put(url, res); }).catch(() => undefined);
      }
      return caches.match(url).then((hit) => {
        if (hit) return cache.put(url, hit.clone());
        return fetch(url).then((res) => { if (res && res.ok) return cache.put(url, res); });
      }).catch(() => undefined);
    }))).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

function isData(url) {
  if (/(^|\/)codes\.js(\?|$)/.test(url.pathname + url.search)) return true;
  return /\/data\.(js|json)(\?|$)/.test(url.pathname + url.search) ||
         /\/(data-[\w.-]+)\.(js|json)(\?|$)/.test(url.pathname);
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // 页面导航：network-first，离线回退缓存首页
  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req)
        .then((res) => {
          const copy = res.clone();
          caches.open(VERSION).then((c) => c.put('./index.html', copy));
          return res;
        })
        .catch(() => caches.match('./index.html').then((hit) => hit || caches.match(SHELL)))
    );
    return;
  }

  // 行情数据：network-first，失败回退缓存
  if (isData(url)) {
    event.respondWith(
      fetch(req, { cache: 'no-store' })
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(VERSION).then((c) => c.put(req, copy));
          }
          return res;
        })
        .catch(() =>
          caches.match(req).then((hit) =>
            hit || caches.match('./data.js') || caches.match('./data.json')
          )
        )
    );
    return;
  }

  // 其他静态资源：cache-first
  event.respondWith(
    caches.match(req).then((hit) => {
      if (hit) return hit;
      return fetch(req).then((res) => {
        if (res && res.ok && (res.type === 'basic' || res.type === 'default')) {
          const copy = res.clone();
          caches.open(VERSION).then((c) => c.put(req, copy));
        }
        return res;
      }).catch(() => hit);
    })
  );
});