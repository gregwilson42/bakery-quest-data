"""Freshness checks: find catalog places that have probably closed, before they are written to tiles.

Overture keeps listings long after a shop closes (most of its places come from business pages nobody takes
down), and its confidence score only says "this place probably existed". So the build cross-checks every
place against two outside signals:

  1. OpenStreetMap. People map shops by hand and retag them when they close (`disused:shop=bakery`, ...).
     A place OSM also has, open, is "confirmed". OSM also tells us when a place closed or moved.
  2. The place's own website, for places OSM doesn't have. A dead domain, a 404, a parked page, or a page that
     no longer mentions the place's name all count against it.

Rules, in order (the first that applies wins):

  osm_closed   OSM maps a closed place with a matching name within MATCH_M  -> drop
  confirmed    OSM maps an open place with a matching name within MATCH_M   -> keep, f=2
  osm_replaced OSM has a different, open place within REPLACED_M and nothing else nearly as close:
               the shop has a new tenant                                    -> drop
  osm_moved    the name is unique in the region in both sources, and OSM has it 150 m .. MOVED_KM away
               (and not here), unless its website still names it            -> drop
  shared_spot  two places of the same category share a street address, neither is in OSM: the one with
               the lower confidence is probably the previous tenant         -> drop it
  web_dead     the domain is gone, the home page 404s, the page is parked or says closed -> drop
  web_live     the website responds and still names the place              -> keep, f=1
  unconfirmed  nothing either way                                           -> keep, f=0

`f` is written to every tile place so the app can treat unconfirmed places with less trust.
Only the standard library is used, so this runs anywhere the builder runs.
"""
from __future__ import annotations

import concurrent.futures as cf
import gzip
import html
import json
import math
import re
import socket
import ssl
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path

MATCH_M = 100          # same place if a matching name is this close
MOVED_MIN_M = 150      # ... and "moved" if the only match is at least this far
MOVED_KM = 10
SHARED_SPOT_M = 40
REPLACED_M = 15        # OSM has a different place this close ...
REPLACED_ALONE_M = 30  # ... and nothing else this close, unless it is 3x farther (food halls, strips of shops)

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
# OSM values (of shop / amenity / craft, with or without a lifecycle prefix) that count as food and drink.
OSM_VALUES = (
    "bakery|pastry|confectionery|chocolate|cafe|coffee|tea|restaurant|fast_food|food_court|bar|pub|biergarten"
    "|nightclub|brewery|distillery|winery|deli|ice_cream|donut|bagel|cheese|butcher|wine|alcohol|beverages"
)
LIFECYCLE = "disused|was|closed|abandoned|demolished|razed|removed|not"

WEB_TTL_DAYS = 30      # re-check a website after this long
WEB_UNKNOWN_TTL_DAYS = 7
CACHE_VERSION = 2      # bump when the website rules change, so old "dead"/"unknown" verdicts are re-checked
WEB_TIMEOUT = 12
WEB_MAX_BYTES = 600_000
WEB_PER_HOST = 2       # concurrent requests to one host (chains share a domain)

# Words that say nothing about which place it is. Stripped before names are compared.
GENERIC = set(
    """the a an and of at on in by n & co company inc llc l l c ltd corp corporation shop shoppe store
    bakery bakeshop bakehouse bake panaderia patisserie pastry pastries boulangerie cafe caffe coffee
    coffeehouse espresso roasters roastery tea house kitchen restaurant grill bar pub tavern taproom brewery
    brewing beer co. deli delicatessen bistro eatery cantina taqueria pizzeria pizza donuts donut doughnuts
    bagels bagel sandwich sandwiches market foods food mpls minneapolis stpaul paul chicago tampa st
    petersburg fl il mn""".split()
)
PARKED = re.compile(
    r"domain (name )?(is|may be) for sale|buy this domain|this domain (is|has been) (parked|registered)"
    r"|parked (free|domain)|hugedomains|sedo\.com|dan\.com|afternic|domain has expired|account (has been )?suspended"
    r"|this site can.t be reached|website (is )?(coming soon|under construction)|future home of",
    re.I,
)
CLOSED_TEXT = re.compile(
    r"(we (are|have|re) )?(permanently closed|closed (our doors )?permanently|closed for good)"
    r"|thank you for \d+ (wonderful |amazing )?years|we have closed",
    re.I,
)
SOCIAL = re.compile(r"(^|\.)(facebook|instagram|fb|yelp|tiktok|x|twitter|linktr|google|goo|toasttab|square)\.", re.I)

DROP_RULES = ("osm_closed", "osm_replaced", "osm_moved", "shared_spot", "web_dead")

UA = "bakery-quest-data-catalog-builder/1.0 (+https://github.com/gregwilson42/bakery-quest-data)"


# --------------------------------------------------------------------------- names and distance

def norm_name(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def key_tokens(s: str | None) -> list[str]:
    """Distinctive words of a name. Falls back to all words when every word is generic ("The Bakery")."""
    words = [_singular(w) for w in norm_name(s).split()]
    keep = [w for w in words if w not in GENERIC and len(w) > 1]
    return keep or words


def _singular(w: str) -> str:
    """"mathers" -> "mather", so "Mather Cafe" matches "Mather's More Than a Cafe"."""
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w


def name_score(a: str | None, b: str | None) -> float:
    ta, tb = key_tokens(a), key_tokens(b)
    if not ta or not tb:
        return 0.0
    ja, jb = " ".join(ta), " ".join(tb)
    if ja == jb:
        return 1.0
    sa, sb = ja.replace(" ", ""), jb.replace(" ", "")
    if sa == sb:
        return 1.0
    if min(len(sa), len(sb)) >= 6 and (sa in sb or sb in sa):
        return 0.9
    shared = set(ta) & set(tb)
    overlap = len(shared) / max(len(set(ta)), len(set(tb)))
    if len(shared) >= 2 and len(shared) / min(len(set(ta)), len(set(tb))) >= 0.66:
        overlap = max(overlap, 0.8)  # "Roti Mediterranean Bowls" vs "Roti Modern Mediterranean"
    spelling = SequenceMatcher(None, sa, sb).ratio()  # typos and spelling variants only, not shared words
    return max(overlap, spelling if spelling >= 0.8 else 0.0)


def names_match(a: str | None, b: str | None) -> bool:
    return name_score(a, b) >= 0.6


def meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    x = math.radians(lng2 - lng1) * math.cos(math.radians((lat1 + lat2) / 2))
    y = math.radians(lat2 - lat1)
    return 6_371_000 * math.hypot(x, y)


class Grid:
    """Points bucketed into ~110 m cells for neighbour lookups."""

    CELL = 0.001

    def __init__(self, items, lat=lambda o: o["lat"], lng=lambda o: o["lng"]):
        self.cells: dict[tuple[int, int], list] = defaultdict(list)
        self.lat, self.lng = lat, lng
        for o in items:
            self.cells[self._key(lat(o), lng(o))].append(o)

    def _key(self, lat, lng):
        return int(math.floor(lat / self.CELL)), int(math.floor(lng / self.CELL))

    def near(self, lat: float, lng: float, radius_m: float):
        ky, kx = self._key(lat, lng)
        ry = int(radius_m / 111_000 / self.CELL) + 1
        rx = int(radius_m / (111_000 * max(math.cos(math.radians(lat)), 0.2)) / self.CELL) + 1
        for dy in range(-ry, ry + 1):
            for dx in range(-rx, rx + 1):
                for o in self.cells.get((ky + dy, kx + dx), ()):
                    d = meters(lat, lng, self.lat(o), self.lng(o))
                    if d <= radius_m:
                        yield d, o


# --------------------------------------------------------------------------- OpenStreetMap

def overpass_query(bbox) -> str:
    w, s, e, n = bbox
    key = f"^(({LIFECYCLE}):)?(shop|amenity|craft|cuisine)$"
    return f'[out:json][timeout:240];nwr[~"{key}"~"^({OSM_VALUES})$"]({s},{w},{n},{e});out tags center;'


def parse_osm(data: dict) -> list[dict]:
    """Overpass JSON -> [{name, lat, lng, closed, osm}] for named food and drink features."""
    want = re.compile(f"^({OSM_VALUES})$")
    life = re.compile(f"^({LIFECYCLE}):(shop|amenity|craft)$")
    out = []
    for el in data.get("elements", []):
        t = el.get("tags") or {}
        c = el.get("center") or el
        if "lat" not in c or "lon" not in c:
            continue
        open_ = any(want.match(t.get(k, "")) for k in ("shop", "amenity", "craft"))
        closed = any(life.match(k) and want.match(v) for k, v in t.items())
        if not open_ and not closed:
            continue
        names = [t.get(k) for k in ("name", "brand", "official_name", "alt_name", "old_name", "was:name", "disused:name")]
        names = [x for x in names if x]
        if not names:
            continue
        # A feature can be open under a new name and closed under the old one ("was:name" + "shop=cafe").
        if open_:
            out.append({"names": [x for x in names if x not in (t.get("was:name"), t.get("disused:name"), t.get("old_name"))] or names[:1],
                        "lat": c["lat"], "lng": c["lon"], "closed": False, "osm": f"{el['type']}/{el['id']}"})
            old = [t.get(k) for k in ("was:name", "disused:name", "old_name") if t.get(k)]
            if old:
                out.append({"names": old, "lat": c["lat"], "lng": c["lon"], "closed": True, "osm": f"{el['type']}/{el['id']}"})
        else:
            out.append({"names": names, "lat": c["lat"], "lng": c["lon"], "closed": True, "osm": f"{el['type']}/{el['id']}"})
    return out


def fetch_osm(bbox, cache_dir: Path | None = None, log=print) -> list[dict] | None:
    """Food and drink features in bbox from Overpass, or None if every server failed."""
    query = overpass_query(bbox)
    body = urllib.parse.urlencode({"data": query}).encode()
    cache = None
    if cache_dir:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache = cache_dir / ("osm_" + "_".join(f"{v:g}" for v in bbox) + f"_{date.today().isoformat()}.json.gz")
        if cache.exists():
            return parse_osm(json.loads(gzip.decompress(cache.read_bytes())))
    for attempt in range(2):
        if attempt:
            time.sleep(45)  # Overpass servers are often briefly overloaded; one patient retry round
        for url in OVERPASS_URLS:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": UA, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    raw = r.read()
                data = json.loads(raw)
                if "remark" in data and not data.get("elements"):
                    raise ValueError(data["remark"][:200])
                if cache:
                    cache.write_bytes(gzip.compress(raw, 6))
                return parse_osm(data)
            except Exception as e:  # network, rate limit, timeout, bad JSON: try the next server
                log(f"    Overpass {urllib.parse.urlparse(url).netloc} failed: {str(e)[:160]}")
    return None


# --------------------------------------------------------------------------- websites

@dataclass
class WebResult:
    state: str            # live | dead | unknown
    why: str
    at: str = field(default_factory=lambda: date.today().isoformat())


def _page_text(raw: bytes, ctype: str) -> tuple[str, str]:
    m = re.search(r"charset=([\w-]+)", ctype or "", re.I)
    text = raw.decode(m.group(1) if m else "utf-8", errors="replace")
    title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    metas = " ".join(re.findall(r'<meta[^>]+content="([^"]*)"', text, re.I))
    body = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", text, flags=re.I | re.S)
    body = re.sub(r"<[^>]+>", " ", body)
    return html.unescape(title.group(1) if title else ""), html.unescape(metas + " " + body)


def classify_page(name: str, url: str, final_url: str, raw: bytes, ctype: str) -> WebResult:
    title, text = _page_text(raw, ctype)
    blob = f"{title} {text}"
    if PARKED.search(blob[:20_000]) and len(text) < 20_000:
        return WebResult("dead", "parked or for sale")
    if CLOSED_TEXT.search(blob):
        return WebResult("dead", "page says closed")
    hay = norm_name(f"{title} {text} {urllib.parse.urlparse(final_url).netloc.replace('.', ' ')} "
                    f"{urllib.parse.urlparse(url).netloc.replace('.', ' ')}")
    hay_words = set(hay.split())
    toks = key_tokens(name)
    squashed = hay.replace(" ", "")
    if any(t in hay_words or (len(t) >= 5 and t in squashed) for t in toks):
        return WebResult("live", "names the place")
    if len(norm_name(text)) < 300:
        return WebResult("unknown", "page has almost no text (script-only site?)")
    # A page that doesn't name the place is often a portal, a parent company or a wrong link, not a closure.
    return WebResult("unknown", "page doesn't name the place")


def normalize_url(u: str | None) -> str | None:
    if not u or not u.strip():
        return None
    u = u.strip()
    if not re.match(r"^https?://", u, re.I):
        u = "http://" + u
    p = urllib.parse.urlparse(u)
    if not p.netloc or "." not in p.netloc:
        return None
    return u


class _NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Follows 308 too (urllib only learned it in Python 3.11)."""

    max_redirections = 6

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, 307 if code == 308 else code, msg, headers, newurl)

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302


def check_website(name: str, url: str) -> WebResult:
    host = urllib.parse.urlparse(url).hostname or ""
    if SOCIAL.search(host):
        return WebResult("unknown", "social or booking site")
    if not urllib.request.getproxies():  # behind a proxy we can't see DNS, so never call a domain dead for it
        try:
            socket.getaddrinfo(host, 443)
        except socket.gaierror:
            return WebResult("dead", "domain does not resolve")
        except Exception as e:
            return WebResult("unknown", f"dns: {e}"[:120])
    opener = urllib.request.build_opener(_NoAuthRedirect())
    tries = [url] if url.lower().startswith("https://") else [re.sub("^http://", "https://", url, flags=re.I), url]
    last = "no response"
    for u in tries:
        req = urllib.request.Request(u, headers={
            "User-Agent": f"Mozilla/5.0 (compatible; {UA})",
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
            "Accept-Language": "en-US,en;q=0.8",
        })
        try:
            with opener.open(req, timeout=WEB_TIMEOUT) as r:
                final = r.geturl()
                if SOCIAL.search(urllib.parse.urlparse(final).hostname or ""):
                    return WebResult("unknown", "redirects to a social site")
                raw = r.read(WEB_MAX_BYTES)
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return classify_page(name, url, final, raw, r.headers.get("Content-Type", ""))
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                parts = urllib.parse.urlparse(u)
                if parts.path in ("", "/") and not parts.query:
                    return WebResult("dead", f"HTTP {e.code}")
                # A missing deep link (a location page, a page on a portal) says little: ask the home page.
                home = check_website(name, f"{parts.scheme}://{parts.netloc}/")
                return WebResult(home.state, f"deep link {e.code}; home page: {home.why}")
            last = f"HTTP {e.code}"
            if e.code in (401, 403, 429) or e.code >= 500:
                return WebResult("unknown", last)
        except (ssl.SSLError, ssl.CertificateError) as e:
            last = f"tls: {e}"[:120]
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = f"{getattr(e, 'reason', e)}"[:120]
        except Exception as e:  # malformed responses, decoding, anything odd: never a verdict
            return WebResult("unknown", f"error: {e}"[:120])
    return WebResult("unknown", last)


class WebCache:
    """Website verdicts keyed by URL + name, kept in the repo so each run only checks what's new or stale."""

    def __init__(self, path: Path | None):
        self.path = path
        self.data: dict[str, dict] = {}
        if path and path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self.data = {}

    @staticmethod
    def key(url: str, name: str) -> str:
        return f"{url}\t{' '.join(key_tokens(name))}"

    def get(self, url: str, name: str) -> WebResult | None:
        hit = self.data.get(self.key(url, name))
        if not hit:
            return None
        if hit.get("v") != CACHE_VERSION and hit["s"] != "live":
            return None  # verdict from older rules: check again
        ttl = WEB_UNKNOWN_TTL_DAYS if hit["s"] == "unknown" else WEB_TTL_DAYS
        try:
            age = (date.today() - date.fromisoformat(hit["at"])).days
        except (KeyError, ValueError):
            return None
        return WebResult(hit["s"], hit.get("why", ""), hit["at"]) if age < ttl else None

    def put(self, url: str, name: str, r: WebResult) -> None:
        self.data[self.key(url, name)] = {"s": r.state, "why": r.why, "at": r.at, "v": CACHE_VERSION}

    def save(self, used: set[str]) -> None:
        if not self.path:
            return
        keep = {k: v for k, v in self.data.items() if k in used}  # forget places no longer in the catalog
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(keep, ensure_ascii=False, indent=0, sort_keys=True) + "\n", encoding="utf-8")


CANARIES = [("Example Domain", "https://example.com/"), ("Wikipedia", "https://www.wikipedia.org/")]
MAX_DEAD_SHARE = 0.35  # if more checked sites than this look dead, suspect our network, not the sites


def network_ok(checker=check_website) -> bool:
    """True when known-good sites check as live. Without this, a broken network would 'close' every place."""
    return all(checker(n, u).state == "live" for n, u in CANARIES)


def check_websites(jobs: list[tuple[str, str]], cache: WebCache, workers: int, log=print, checker=check_website):
    """jobs: (url, name). Returns {(url, name): WebResult}. Polite: at most WEB_PER_HOST requests per host.
       Fresh verdicts are discarded (and not cached) if the network looks broken."""
    out: dict[tuple[str, str], WebResult] = {}
    todo = []
    for job in dict.fromkeys(jobs):
        hit = cache.get(*job)
        if hit:
            out[job] = hit
        else:
            todo.append(job)
    if not todo:
        return out
    if not network_ok(checker):
        log("  WARNING: known-good test sites don't load from here; skipping website checks this build.")
        return out
    log(f"  Checking {len(todo)} websites ({len(out)} cached), {workers} at a time...")
    locks: dict[str, threading.Semaphore] = defaultdict(lambda: threading.Semaphore(WEB_PER_HOST))
    guard = threading.Lock()

    def run(job):
        host = urllib.parse.urlparse(job[0]).hostname or ""
        with guard:
            sem = locks[host]
        with sem:
            return job, checker(job[1], job[0])

    started, fresh = time.monotonic(), {}
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in cf.as_completed([pool.submit(run, j) for j in todo]):
            job, res = fut.result()
            fresh[job] = res
            if len(fresh) % 500 == 0:
                log(f"    {len(fresh)}/{len(todo)} websites checked ({time.monotonic() - started:.0f}s)")
    dead = sum(r.state == "dead" for r in fresh.values())
    if len(fresh) >= 50 and dead / len(fresh) > MAX_DEAD_SHARE:
        log(f"  WARNING: {dead} of {len(fresh)} websites look dead, which points at our network. "
            "Ignoring this run's website verdicts.")
        return out
    for job, res in fresh.items():
        out[job] = res
        cache.put(*job, res)
    states = Counter(r.state for r in fresh.values())
    log(f"    websites: {states.get('live', 0)} live, {dead} dead, {states.get('unknown', 0)} unknown "
        f"({time.monotonic() - started:.0f}s)")
    return out


# --------------------------------------------------------------------------- rules

def address_key(a: str | None) -> str | None:
    """"3509 W 44th St, Minneapolis" -> "3509 w 44th". Needs a house number, else None."""
    if not a:
        return None
    street = norm_name(a.split(",")[0])
    m = re.match(r"^(\d+[a-z]?) (.+)$", street)
    if not m:
        return None
    words = [w for w in m.group(2).split() if w not in {"st", "street", "ave", "avenue", "rd", "road", "blvd", "dr", "ln", "pl", "ct", "pkwy", "hwy", "suite", "ste", "unit"}]
    return f"{m.group(1)} {' '.join(words[:3])}" if words else None


def apply(places: list[dict], osm: list[dict] | None, web_check, log=print) -> tuple[list[dict], list[dict], Counter]:
    """places: slim tile dicts of one region (need n, y, x, c; may have q, a, w).
       osm: parse_osm() output, or None when OSM was unavailable (OSM rules are then skipped).
       web_check: callable(list[(url, name)]) -> {(url, name): WebResult}, or None to skip websites.
       Returns (kept places with "f" set, dropped [{place, rule, why}], rule counts)."""
    stats: Counter = Counter()
    verdict: dict[str, tuple[str, str]] = {}  # place id -> (rule, detail)
    moved: dict[str, str] = {}  # place id -> detail; decided after the website check

    if osm is not None:
        grid = Grid(osm, lng=lambda o: o["lng"])
        osm_by_name: dict[str, list[dict]] = defaultdict(list)
        for o in osm:
            for nm in o["names"]:
                osm_by_name[" ".join(key_tokens(nm))].append(o)
        ov_name_count = Counter(" ".join(key_tokens(p["n"])) for p in places)

        for p in places:
            best_open = best_closed = None
            for d, o in grid.near(p["y"], p["x"], MATCH_M):
                s = max(name_score(p["n"], nm) for nm in o["names"])
                if s < 0.6:
                    continue
                if o["closed"]:
                    if not best_closed or s > best_closed[0]:
                        best_closed = (s, d, o)
                elif not best_open or s > best_open[0]:
                    best_open = (s, d, o)
            if best_open and (not best_closed or best_open[0] >= best_closed[0]):
                verdict[p["i"]] = ("confirmed", f"OSM {best_open[2]['osm']} {best_open[1]:.0f} m")
            elif best_closed:
                verdict[p["i"]] = ("osm_closed", f"OSM {best_closed[2]['osm']} mapped as closed")
            else:
                close = sorted(((d, o) for d, o in grid.near(p["y"], p["x"], REPLACED_ALONE_M) if not o["closed"]),
                               key=lambda t: t[0])
                uniq = list({o["osm"]: (d, o) for d, o in reversed(close)}.values())[::-1]
                # Alone at the spot, or clearly the closest (a stall in a food hall never is).
                if uniq and uniq[0][0] <= REPLACED_M and (
                    len(uniq) == 1 or (uniq[1][0] >= max(3 * uniq[0][0], REPLACED_M))
                ):
                    d, o = uniq[0]
                    verdict[p["i"]] = ("osm_replaced", f"OSM has {o['names'][0]!r} here now ({o['osm']}, {d:.0f} m)")

        for p in places:  # moved: a unique name that OSM has somewhere else in the region, but not here
            if p["i"] in verdict:
                continue
            k = " ".join(key_tokens(p["n"]))
            if len(k) < 4 or ov_name_count[k] != 1:
                continue
            same = [o for o in osm_by_name.get(k, []) if not o["closed"]]
            if len({o["osm"] for o in same}) != 1:
                continue
            o = same[0]
            d = meters(p["y"], p["x"], o["lat"], o["lng"])
            if MOVED_MIN_M <= d <= MOVED_KM * 1000:
                # Tentative: OSM often maps only one branch of a small chain, so a live website overrules this.
                moved[p["i"]] = f"OSM has it {d / 1000:.1f} km away ({o['osm']})"

        groups: dict[tuple, list[dict]] = defaultdict(list)  # shared spot: previous tenant at the same address
        for p in places:
            ak = address_key(p.get("a"))
            if ak and p["i"] not in verdict and p["i"] not in moved:
                groups[(ak, p["c"])].append(p)
        for grp in groups.values():
            if len(grp) != 2:  # three or more is a food hall or a mall: leave those alone
                continue
            a, b = sorted(grp, key=lambda p: p.get("q") or 0)
            if names_match(a["n"], b["n"]) or meters(a["y"], a["x"], b["y"], b["x"]) > SHARED_SPOT_M:
                continue
            if (b.get("q") or 0) - (a.get("q") or 0) >= 0.1:
                verdict[a["i"]] = ("shared_spot", f"same address as {b['n']!r} (confidence {a.get('q')} < {b.get('q')})")

    if web_check is not None:
        jobs = []
        for p in places:
            u = normalize_url(p.get("w"))
            if u and p["i"] not in verdict:
                jobs.append((u, p["n"]))
        results = web_check(jobs) if jobs else {}
        for p in places:
            u = normalize_url(p.get("w"))
            if p["i"] in verdict or not u:
                continue
            r = results.get((u, p["n"]))
            if r and r.state == "dead":
                verdict[p["i"]] = ("web_dead", r.why)
            elif r and r.state == "live":
                verdict[p["i"]] = ("web_live", r.why)
    for pid, why in moved.items():
        verdict.setdefault(pid, ("osm_moved", why))

    kept, dropped = [], []
    for p in places:
        rule, why = verdict.get(p["i"], ("unconfirmed", ""))
        stats[rule] += 1
        if rule in DROP_RULES:
            dropped.append({"place": p, "rule": rule, "why": why})
            continue
        p["f"] = 2 if rule == "confirmed" else 1 if rule == "web_live" else 0
        kept.append(p)
    return kept, dropped, stats


def write_report(path: Path, dropped: list[dict]) -> None:
    """Dropped places as CSV, for a human to skim after each build."""
    import csv

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["rule", "why", "category", "name", "address", "confidence", "website", "lat", "lng", "id"])
        for d in sorted(dropped, key=lambda d: (d["rule"], d["place"]["c"], d["place"]["n"])):
            p = d["place"]
            w.writerow([d["rule"], d["why"], p["c"], p["n"], p.get("a", ""), p.get("q", ""), p.get("w", ""), p["y"], p["x"], p["i"]])


if __name__ == "__main__":  # quick manual check: python scripts/freshness.py "Name" https://example.com
    r = check_website(sys.argv[1], normalize_url(sys.argv[2]))
    print(r)
