"""Nearest Toilet service: keeps a local copy of UK+Ireland OSM toilets, answers nearest queries.
Visitor locations are used only to answer the request; nothing is logged or stored."""
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8091"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DATA = os.path.join(DATA_DIR, "toilets.json")
HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
BBOX = (49.8, -11.0, 61.0, 2.0)  # S, W, N, E : Great Britain + Ireland
REFRESH_DAYS = 7
MIRRORS = [
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass-api.de/api/interpreter",
]
KEEP = ("name", "fee", "charge", "wheelchair", "changing_table", "diaper", "unisex", "access",
        "opening_hours", "addr:street", "operator", "location", "changing_places", "radar_key",
        "centralkey", "female", "male", "wheelchair:description", "toilets:disposal", "level")

# ---------- visitor problem reports (no personal data: just which toilet, what, when) ----------
REPORTS = os.path.join(DATA_DIR, "reports.json")
REPORT_KINDS = {"closed", "missing", "private", "ok"}
REPORT_DAYS = 90
_reports = {}
_rep_hits = {}


def _load_reports():
    global _reports
    try:
        with open(REPORTS) as f:
            _reports = json.load(f)
    except Exception:
        _reports = {}


def _key(lat, lon):
    return f"{float(lat):.5f},{float(lon):.5f}"


def add_report(lat, lon, kind):
    cutoff = time.time() - REPORT_DAYS * 86400
    with _lock:
        k = _key(lat, lon)
        lst = [r for r in _reports.get(k, []) if r[1] > cutoff]
        lst.append([kind, int(time.time())])
        _reports[k] = lst[-20:]
        for kk in [kk for kk, v in _reports.items() if not v or max(r[1] for r in v) < cutoff]:
            del _reports[kk]
        data = json.dumps(_reports, separators=(",", ":"))
    with open(REPORTS + ".tmp", "w") as f:
        f.write(data)
    os.replace(REPORTS + ".tmp", REPORTS)


def report_summary(lat, lon):
    lst = _reports.get(_key(lat, lon))
    if not lst:
        return None
    cutoff = time.time() - REPORT_DAYS * 86400
    out = {}
    for kind, ts in lst:
        if ts > cutoff:
            c = out.setdefault(kind, [0, 0])
            c[0] += 1
            c[1] = max(c[1], ts)
    return out or None

_points = []          # list of (lat, lon, tags)
_grid = {}            # (int(lat*10), int(lon*10)) -> [idx]
_meta = {"updated": None, "count": 0}
_lock = threading.Lock()
_hits = {}


def _index(points):
    g = {}
    for i, (la, lo, _) in enumerate(points):
        g.setdefault((int(math.floor(la * 10)), int(math.floor(lo * 10))), []).append(i)
    return g


def _load():
    global _points, _grid
    try:
        with open(DATA, encoding="utf-8") as f:
            d = json.load(f)
        pts = [tuple(p) for p in d["points"]]
        with _lock:
            _points, _grid = pts, _index(pts)
            _meta.update(updated=d.get("updated"), count=len(pts), fetched=d.get("fetched", 0))
        return True
    except Exception:
        return False


B = f"{BBOX[0]},{BBOX[1]},{BBOX[2]},{BBOX[3]}"
Q_PUBLIC = f'[out:json][timeout:300];nwr["amenity"="toilets"]({B});out center tags;'
Q_VENUES = ('[out:json][timeout:300];('
            f'nwr["toilets"="yes"]["shop"~"^(supermarket|department_store|mall|garden_centre|doityourself)$"]({B});'
            f'nwr["toilets"="yes"]["amenity"~"^(cafe|restaurant|fast_food|pub|fuel|library|community_centre)$"]({B});'
            f'nwr["shop"="supermarket"]["brand"~"^(Tesco|Asda|Sainsbury\'s|Morrisons)$"]({B});'
            ');out center tags;')
Q_ROI = '[out:json][timeout:300];rel(62273);out geom;'  # Republic of Ireland national boundary
SHOPLIKE = {"supermarket", "department_store", "mall", "garden_centre", "doityourself",
            "library", "community_centre", "fuel"}
EATDRINK = {"cafe", "restaurant", "fast_food", "pub"}
SMALL_STORE = re.compile(r"\b(express|local|metro|daily|little|petrol|fuel|pfs)\b", re.I)
VENUE_KEEP = ("toilets:wheelchair", "toilets:fee", "toilets:access", "toilets:unisex",
              "toilets:changing_table", "brand")


def _overpass(q, min_elements):
    body = urllib.parse.urlencode({"data": q}).encode()
    for url in MIRRORS:
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "nearest-toilet/1.0 (+https://github.com/vve1sh/nearest-toilet)"})
            with urllib.request.urlopen(req, timeout=330) as r:
                d = json.load(r)
            if len(d.get("elements") or []) >= min_elements:
                return d, url
            print(f"{url}: only {len(d.get('elements') or [])} elements", flush=True)
        except Exception as ex:
            print(f"query via {url} failed: {ex}", flush=True)
    return None, None


def _xy(e):
    return e.get("lat", (e.get("center") or {}).get("lat")), e.get("lon", (e.get("center") or {}).get("lon"))


def _venue(t):
    """Return kind for a shop/cafe-style place, or None if its toilets aren't usable without buying."""
    kind = t.get("shop") or t.get("amenity")
    acc = t.get("toilets:access", "")
    if t.get("toilets") == "no" or acc in ("no", "private"):
        return None
    if t.get("toilets") == "yes":
        if kind in SHOPLIKE:
            return "venue"
        if kind in EATDRINK and acc in ("yes", "public", "permissive"):
            return "venue"
        return None
    # big-brand supermarket without a toilets tag: usually has customer toilets
    if kind == "supermarket" and not SMALL_STORE.search(t.get("name", "")):
        return "likely"
    return None


def _fetch():
    pub, url = _overpass(Q_PUBLIC, 5000)
    if not pub:
        return False
    pts = []
    for e in pub["elements"]:
        la, lo = _xy(e)
        t = e.get("tags") or {}
        if la is None or t.get("access") in ("private", "no") or t.get("disused") == "yes":
            continue
        tags = {k: t[k] for k in KEEP if k in t}
        tags["_k"] = "public"
        pts.append([round(la, 6), round(lo, 6), tags])
    venues = _get_venues()
    if venues is None:  # keep previous venues rather than lose them; refresher retries hourly
        with _lock:
            venues = [list(p) for p in _points if p[2].get("_k") in ("venue", "likely")]
    _save(pts + venues, pub.get("osm3s", {}).get("timestamp_osm_base"), time.time())
    print(f"refreshed {len(pts)} public + {len(venues)} shop/venue toilets", flush=True)
    _fetch_roi()
    _load_roi()
    return _load()


def _get_venues():
    ven, _ = _overpass(Q_VENUES, 1000)
    if not ven:
        return None
    out = []
    for e in ven["elements"]:
        la, lo = _xy(e)
        t = e.get("tags") or {}
        k = _venue(t) if la is not None else None
        if not k:
            continue
        tags = {x: t[x] for x in KEEP + VENUE_KEEP if x in t}
        tags["_k"] = k
        tags["_type"] = t.get("shop") or t.get("amenity")
        out.append([round(la, 6), round(lo, 6), tags])
    return out


def _save(points, updated, fetched):
    tmp = DATA + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"updated": updated, "fetched": fetched, "points": points}, f, separators=(",", ":"))
    os.replace(tmp, DATA)


def _retry_venues():
    venues = _get_venues()
    if not venues:
        return False
    with _lock:
        public = [list(p) for p in _points if p[2].get("_k") not in ("venue", "likely")]
    _save(public + venues, _meta.get("updated"), _meta.get("fetched", time.time()))
    print(f"added {len(venues)} shop/venue toilets", flush=True)
    return _load()


def _has_venues():
    with _lock:
        return any(p[2].get("_k") in ("venue", "likely") for p in _points)


# ---------- Republic of Ireland outline (for km vs miles) ----------
ROI_FILE = os.path.join(DATA_DIR, "roi.json")
_roi = {"bbox": None, "segs": []}


def _fetch_roi():
    d, _ = _overpass(Q_ROI, 1)
    if not d:
        return
    segs = []
    for m in d["elements"][0].get("members", []):
        g = m.get("geometry") or []
        for a, b in zip(g, g[1:]):
            segs.append((a["lat"], a["lon"], b["lat"], b["lon"]))
    if len(segs) < 1000:
        return
    lats = [s[0] for s in segs]
    lons = [s[1] for s in segs]
    out = {"bbox": [min(lats), min(lons), max(lats), max(lons)], "segs": segs}
    with open(ROI_FILE + ".tmp", "w") as f:
        json.dump(out, f, separators=(",", ":"))
    os.replace(ROI_FILE + ".tmp", ROI_FILE)
    print(f"Ireland outline: {len(segs)} segments", flush=True)


def _load_roi():
    try:
        with open(ROI_FILE) as f:
            d = json.load(f)
        _roi.update(bbox=d["bbox"], segs=[tuple(s) for s in d["segs"]])
    except Exception:
        pass


def in_roi(lat, lon):
    bb = _roi["bbox"]
    if not bb or not (bb[0] <= lat <= bb[2] and bb[1] <= lon <= bb[3]):
        return False
    inside = False
    for a_lat, a_lon, b_lat, b_lon in _roi["segs"]:  # even-odd ray cast eastwards
        if (a_lat > lat) != (b_lat > lat):
            x = a_lon + (lat - a_lat) * (b_lon - a_lon) / (b_lat - a_lat)
            if x > lon:
                inside = not inside
    return inside


def _refresher():
    while True:
        age = time.time() - (_meta.get("fetched") or 0)
        if age > REFRESH_DAYS * 86400:
            if not _fetch():
                time.sleep(6 * 3600)  # retry later
                continue
        if _points and not _has_venues():
            _retry_venues()
        time.sleep(3600)


def _dist(a, b, c, d):
    r = math.radians
    h = math.sin(r(c - a) / 2) ** 2 + math.cos(r(a)) * math.cos(r(c)) * math.sin(r(d - b) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def nearest(lat, lon, n=8, max_m=15000):
    if not (BBOX[0] <= lat <= BBOX[2] and BBOX[1] <= lon <= BBOX[3]):
        return {"coverage": False}
    with _lock:
        pts, grid = _points, _grid
    if not pts:
        return {"coverage": False}
    cy, cx = int(math.floor(lat * 10)), int(math.floor(lon * 10))
    found = []
    for ring in range(0, 15):  # 0.1 deg cells; ~11 km per ring north-south
        for y in range(cy - ring, cy + ring + 1):
            for x in range(cx - ring, cx + ring + 1):
                if max(abs(y - cy), abs(x - cx)) != ring:
                    continue
                for i in grid.get((y, x), ()):
                    la, lo, t = pts[i]
                    found.append((_dist(lat, lon, la, lo), la, lo, t))
        if len(found) >= n and ring >= 2:
            break
    found.sort(key=lambda z: z[0])
    res = [{"d": round(d), "lat": la, "lon": lo, "t": t, "rep": report_summary(la, lo)}
           for d, la, lo, t in found[:n] if d <= max_m]
    return {"coverage": True, "updated": _meta.get("updated"),
            "units": "km" if in_roi(lat, lon) else "mi", "results": res}


# ---------- installable app (PWA) ----------
MANIFEST = json.dumps({
    "name": "Nearest Toilet", "short_name": "Toilet", "start_url": "/", "scope": "/",
    "display": "standalone", "background_color": "#0f172a", "theme_color": "#0f172a",
    "description": "Find the nearest public toilet",
    "icons": [{"src": f"/icon-{s}.png", "sizes": f"{s}x{s}", "type": "image/png", "purpose": "any maskable"}
              for s in (192, 512)],
})

# Network-first for the page (so updates show straight away), cached copy when offline. Never caches /api.
SW_JS = """
const C = 'loo-v1';
self.addEventListener('install', e => { e.waitUntil(caches.open(C).then(c => c.addAll(['/', '/icon-192.png']))); self.skipWaiting(); });
self.addEventListener('activate', e => e.waitUntil(clients.claim()));
self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.origin !== location.origin || u.pathname.startsWith('/api/')) return;
  e.respondWith(fetch(e.request).then(r => {
    if (r.ok && u.pathname === '/') { const copy = r.clone(); caches.open(C).then(c => c.put('/', copy)); }
    return r;
  }).catch(() => caches.match(u.pathname === '/' || u.pathname === '/index.html' ? '/' : e.request)));
});
"""

_icons = {}


def icon_png(size):
    """Draw the app icon (white map pin with a toilet-blue centre on a blue gradient), pure Python."""
    if size in _icons:
        return _icons[size]
    import struct
    import zlib
    rows = []
    ss = 3  # supersampling for smooth edges
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            cov_pin = cov_hole = 0
            for sy in range(ss):
                for sx in range(ss):
                    u = (x + (sx + .5) / ss) / size
                    v = (y + (sy + .5) / ss) / size
                    # pin: circle at (.5,.42) r=.21 plus a tapering tail to (.5,.80)
                    dx, dy = u - .5, v - .42
                    in_circle = dx * dx + dy * dy <= .21 ** 2
                    in_tail = .42 <= v <= .80 and abs(dx) <= .21 * (.80 - v) / .38 * 0.93
                    if in_circle or in_tail:
                        cov_pin += 1
                        if dx * dx + dy * dy <= .085 ** 2:
                            cov_hole += 1
            n = ss * ss
            t = y / size
            bg = (int(37 + (29 - 37) * t), int(99 + (78 - 99) * t), int(235 + (216 - 235) * t))
            a, h = cov_pin / n, cov_hole / n
            px = [bg[i] * (1 - a) + 255 * (a - h) + bg[i] * h for i in range(3)]
            row += bytes(max(0, min(255, int(c))) for c in px)
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", raw) + chunk(b"IEND", b""))
    _icons[size] = png
    return png


class H(BaseHTTPRequestHandler):
    def _send(self, body, ctype, code=200, cache=False):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "public, max-age=604800" if cache else "no-cache")
        self.send_header("X-Robots-Tag", "noindex")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Permissions-Policy", "geolocation=(self)")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _limited(self):
        ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
        now = time.time()
        with _lock:
            t = [x for x in _hits.get(ip, []) if now - x < 60]
            t.append(now)
            _hits[ip] = t
            if len(_hits) > 5000:
                _hits.clear()
        return len(t) > 30

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/health":
            return self._send(json.dumps({"ok": True, **{k: _meta.get(k) for k in ("count", "updated")}}),
                              "application/json")
        if u.path == "/api/nearest":
            if self._limited():
                return self._send('{"error":"slow down"}', "application/json", 429)
            q = urllib.parse.parse_qs(u.query)
            try:
                lat, lon = float(q["lat"][0]), float(q["lon"][0])
                assert -90 <= lat <= 90 and -180 <= lon <= 180
            except Exception:
                return self._send('{"error":"bad location"}', "application/json", 400)
            try:
                n = max(1, min(40, int(q.get("n", ["8"])[0])))
            except ValueError:
                n = 8
            return self._send(json.dumps(nearest(lat, lon, n=n)), "application/json")
        if u.path == "/manifest.webmanifest":
            return self._send(MANIFEST, "application/manifest+json")
        if u.path == "/sw.js":
            return self._send(SW_JS, "text/javascript")
        m = re.fullmatch(r"/icon-(180|192|512)\.png", u.path)
        if m:
            return self._send(icon_png(int(m.group(1))), "image/png", cache=True)
        if u.path in ("/", "/index.html"):
            with open(HTML, "rb") as f:
                return self._send(f.read(), "text/html; charset=utf-8")
        self.send_error(404)

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/api/report":
            return self.send_error(404)
        ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
        now = time.time()
        with _lock:
            t = [x for x in _rep_hits.get(ip, []) if now - x < 3600]
            if len(t) >= 10:
                return self._send('{"error":"too many reports"}', "application/json", 429)
            t.append(now)
            _rep_hits[ip] = t
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 512)
            d = json.loads(self.rfile.read(n))
            lat, lon, kind = float(d["lat"]), float(d["lon"]), d["kind"]
            assert kind in REPORT_KINDS and -90 <= lat <= 90 and -180 <= lon <= 180
        except Exception:
            return self._send('{"error":"bad report"}', "application/json", 400)
        add_report(lat, lon, kind)
        self._send(json.dumps({"ok": True, "rep": report_summary(lat, lon)}), "application/json")

    def log_message(self, *a):
        pass  # never log visitor requests (they contain locations)


if __name__ == "__main__":
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    _load()  # if missing/broken, the refresher fetches it straight away
    _load_roi()
    _load_reports()
    threading.Thread(target=lambda: [icon_png(s) for s in (180, 192, 512)], daemon=True).start()
    if not _roi["segs"] and _points:
        threading.Thread(target=lambda: (_fetch_roi(), _load_roi()), daemon=True).start()
    threading.Thread(target=_refresher, daemon=True).start()
    ThreadingHTTPServer((os.environ.get("HOST", "0.0.0.0"), PORT), H).serve_forever()
