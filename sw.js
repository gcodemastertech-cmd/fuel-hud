// Fuel HUD service worker: app shell works offline; prices always try the network first;
// price alerts are re-checked in the background where the browser supports periodic sync.
const CACHE = 'fuelhud-v3';
const SHELL = ['./', 'index.html', 'manifest.webmanifest', 'icon-192.png', 'icon-512.png'];
const DATA = ['prices.json', 'states.json'];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE && k !== 'fuelhud-alerts').map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  const dataFile = DATA.find((f) => url.pathname.endsWith(f));
  if (dataFile) {
    // Network first, fall back to the last saved copy when offline.
    e.respondWith(
      fetch(e.request).then((res) => {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put(dataFile, copy));
        return res;
      }).catch(() => caches.match(dataFile))
    );
    return;
  }
  e.respondWith(
    fetch(e.request).then((res) => {
      const copy = res.clone();
      caches.open(CACHE).then((c) => c.put(e.request, copy));
      return res;
    }).catch(() => caches.match(e.request).then((r) => r || caches.match('index.html')))
  );
});

// ---- Background alert checks (Chrome/Android, installed app) ----
const LABELS = {
  wti: 'WTI crude oil', brent: 'Brent crude oil', pump_gas: 'Pump gas, regular', pump_diesel: 'Pump diesel',
  rbob: 'Gasoline futures', ulsd: 'Diesel futures', ng: 'Natural gas', propane: 'Propane', dxy: 'U.S. Dollar Index',
  gold: 'Gold', silver: 'Silver', btc: 'Bitcoin', fed_funds: 'Fed funds rate', t10: '10-year Treasury yield',
  mortgage30: '30-year mortgage rate', cpi: 'Inflation (CPI)', sp500: 'S&P 500', dow: 'Dow Jones', nasdaq: 'Nasdaq Composite',
  st_reg: 'Regular gas', st_dsl: 'Diesel',
};
const PCT = new Set(['fed_funds', 't10', 'mortgage30', 'cpi']);
const PTS = new Set(['sp500', 'dow', 'nasdaq', 'dxy']);
const fmt = (s, v) => PCT.has(s) ? v.toFixed(2) + '%' : PTS.has(s) ? v.toLocaleString('en-US', { maximumFractionDigits: 2 }) : '$' + v.toLocaleString('en-US', { maximumFractionDigits: 3 });

async function checkInBackground() {
  const ac = await caches.open('fuelhud-alerts');
  const res = await ac.match('alerts.json');
  if (!res) return;
  const alerts = await res.json();
  if (!alerts.length) return;
  const [p, st] = await Promise.all([
    fetch('prices.json?t=' + Date.now(), { cache: 'no-store' }).then((r) => r.json()),
    fetch('states.json?t=' + Date.now(), { cache: 'no-store' }).then((r) => r.ok ? r.json() : null).catch(() => null),
  ]);
  const last = {};
  for (const r of p.rows) if (r.kind === 'actual' && (!last[r.series] || r.date >= last[r.series].date)) last[r.series] = r;
  const today = new Date().toISOString().slice(0, 10);
  let changed = false;
  for (const a of alerts) {
    let cur = null, label = LABELS[a.series] || a.series;
    if (a.series.startsWith('st_')) {
      const s = st && st.states && st.states[a.state];
      if (s && s.hist && s.hist.length) { const h = s.hist[s.hist.length - 1]; cur = a.series === 'st_reg' ? h[1] : h[2]; label += ' · ' + s.name; }
    } else if (last[a.series]) cur = last[a.series].value;
    if (cur == null) continue;
    const met = a.dir === 'below' ? cur < a.value : cur > a.value;
    if (met && a.fired !== today) {
      a.fired = today; changed = true;
      await self.registration.showNotification('Fuel HUD alert', { body: `${label} is ${fmt(a.series, cur)} (${a.dir} ${fmt(a.series, a.value)})`, icon: 'icon-192.png', badge: 'icon-192.png', tag: 'fuelhud-' + a.series + a.dir + a.value });
    }
    if (!met && a.fired) { a.fired = null; changed = true; }
  }
  if (changed) await ac.put('alerts.json', new Response(JSON.stringify(alerts), { headers: { 'Content-Type': 'application/json' } }));
}

self.addEventListener('periodicsync', (e) => {
  if (e.tag === 'price-check') e.waitUntil(checkInBackground().catch(() => {}));
});

self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({ type: 'window' }).then((list) => {
    for (const c of list) if ('focus' in c) return c.focus();
    return self.clients.openWindow('./');
  }));
});
