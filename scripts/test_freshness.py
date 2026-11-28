"""Offline tests for freshness.py. Run: python -m unittest scripts/test_freshness.py (no network needed).
The fixtures are real Minneapolis cases from November 2026 (OSM and Overture data trimmed to what matters)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import freshness as f  # noqa: E402


def osm_el(i, lat, lon, **tags):
    return {"type": "node", "id": i, "lat": lat, "lon": lon, "tags": tags}


OSM = f.parse_osm({"elements": [
    osm_el(1, 44.92303, -93.32449, **{"disused:amenity": "cafe", "was:name": "Café Cerés"}),
    osm_el(2, 44.92302, -93.32449, shop="bakery", name="Marc Heu Patisserie"),
    osm_el(3, 44.90500, -93.30845, amenity="cafe", name="Cafe Ceres"),
    osm_el(4, 44.92192, -93.32947, amenity="restaurant", name="Hello Pizza"),
    osm_el(5, 44.92182, -93.32968, amenity="restaurant", name="Convention Grill"),
    osm_el(6, 44.97894, -93.25728, amenity="cafe", name="Bushel & Peck", check_date="2026-11-01"),
    osm_el(7, 44.91545, -93.26281, amenity="restaurant", name="Creekside Supperclub"),
    osm_el(8, 44.96681, -93.34984, amenity="restaurant", name="Roti Modern Mediterranean"),
    # a food hall: several stalls at one spot
    osm_el(20, 44.94881, -93.26099, amenity="restaurant", name="The Kitchen by Baked Brands"),
    osm_el(21, 44.94893, -93.26094, amenity="restaurant", name="El Taco Torro"),
    osm_el(22, 44.94898, -93.26094, amenity="restaurant", name="Pham's Rice Bowl"),
    osm_el(30, 44.95, -93.30, shop="hardware", name="Ace Hardware"),  # not food: ignored
]})


def place(i, n, y, x, c="cafe", q=0.9, a=None, w=None):
    p = {"i": i, "n": n, "y": y, "x": x, "c": c, "q": q}
    if a:
        p["a"] = a
    if w:
        p["w"] = w
    return p


PLACES = [
    place("pennys", "Penny's Coffee", 44.92306, -93.32448, q=0.67, a="3509 W 44th St, Minneapolis", w="http://www.pennyscoffee.com"),
    place("ceres44", "Cafe Ceres", 44.92295, -93.32435, q=0.96, a="3509 W 44th St, Minneapolis", w="http://www.cafeceresmpls.com"),
    place("ghost", "Grey Ghost Grub L.l.c", 44.9219, -93.32947, c="restaurant", q=0.95, a="3904 Sunnyside Rd, Edina"),
    place("bushel", "Bushel & Peck", 44.97869, -93.25733, c="restaurant", q=0.99, a="704 S 2nd St, Minneapolis", w="http://bushelandpeck.us"),
    place("creek", "The Creekside Supper Club", 44.91547, -93.26283, c="restaurant"),
    place("roti", "Roti Mediterranean Bowls Salads Pitas", 44.96685, -93.34990, c="restaurant"),
    place("stall", "Momo Dosa", 44.94885, -93.26097, c="restaurant"),
    place("nowhere", "Lonely Bakery", 44.80, -93.10, c="bakery", w="https://lonely.example"),
    place("nowhere2", "Quiet Cafe", 44.81, -93.11),
]


def fake_web(results):
    return lambda jobs: {j: results[j[0]] for j in jobs if j[0] in results}


class Rules(unittest.TestCase):
    def run_rules(self, web=None):
        kept, dropped, stats = f.apply([dict(p) for p in PLACES], OSM, web)
        return {p["i"]: p["f"] for p in kept}, {d["place"]["i"]: d["rule"] for d in dropped}, stats

    def test_known_minneapolis_cases(self):
        kept, dropped, _ = self.run_rules()
        self.assertEqual(dropped.get("ceres44"), "osm_closed")    # OSM: disused:amenity=cafe, was:name=Café Cerés
        self.assertEqual(dropped.get("pennys"), "osm_replaced")   # Marc Heu Patisserie is there now
        self.assertEqual(dropped.get("ghost"), "osm_replaced")    # Hello Pizza is there now
        self.assertEqual(kept.get("bushel"), 2)                   # confirmed by OSM
        self.assertEqual(kept.get("creek"), 2)                    # "Supper Club" vs "Supperclub"
        self.assertEqual(kept.get("roti"), 2)                     # name variants of one chain
        self.assertIn("stall", kept)                              # food hall: never "replaced"

    def test_web_rules_apply_only_without_osm_match(self):
        web = fake_web({"https://lonely.example": f.WebResult("dead", "domain does not resolve"),
                        "http://bushelandpeck.us": f.WebResult("dead", "should never be asked")})
        kept, dropped, _ = self.run_rules(web)
        self.assertEqual(dropped.get("nowhere"), "web_dead")
        self.assertEqual(kept.get("bushel"), 2)
        self.assertEqual(kept.get("nowhere2"), 0)

    def test_web_live_marks_f1(self):
        kept, _, _ = self.run_rules(fake_web({"https://lonely.example": f.WebResult("live", "names the place")}))
        self.assertEqual(kept.get("nowhere"), 1)

    def test_no_osm_skips_osm_rules(self):
        kept, dropped, stats = f.apply([dict(p) for p in PLACES], None, None)
        self.assertEqual(dropped, [])
        self.assertTrue(all(p["f"] == 0 for p in kept))

    def test_moved(self):
        osm = f.parse_osm({"elements": [osm_el(1, 44.905, -93.308, amenity="cafe", name="Zephyr Roasters")]})
        _, dropped, _ = f.apply([place("z", "Zephyr Roasters", 44.95, -93.30)], osm, None)
        self.assertEqual(dropped[0]["rule"], "osm_moved")
        # chains (name appears twice in Overture) are never "moved"
        two = [place("z1", "Zephyr Roasters", 44.95, -93.30), place("z2", "Zephyr Roasters", 44.96, -93.31)]
        _, dropped, _ = f.apply(two, osm, None)
        self.assertEqual(dropped, [])

    def test_moved_is_overruled_by_a_live_website(self):
        osm = f.parse_osm({"elements": [osm_el(1, 44.905, -93.308, amenity="cafe", name="Zephyr Roasters")]})
        p = place("z", "Zephyr Roasters", 44.95, -93.30, w="https://zephyr.example")
        kept, dropped, _ = f.apply([p], osm, fake_web({"https://zephyr.example": f.WebResult("live", "names the place")}))
        self.assertEqual((len(dropped), kept[0]["f"]), (0, 1))
        kept, dropped, _ = f.apply([dict(p)], osm, fake_web({"https://zephyr.example": f.WebResult("unknown", "403")}))
        self.assertEqual(dropped[0]["rule"], "osm_moved")

    def test_shared_spot_needs_a_confidence_gap(self):
        a = place("a", "Ostrich Diner", 44.80, -93.10, q=0.6, a="12 Main St, X")
        b = place("b", "Bluebird Grill", 44.8001, -93.1001, q=0.95, a="12 Main St, X")
        osm = f.parse_osm({"elements": []})
        _, dropped, _ = f.apply([a, b], osm, None)
        self.assertEqual([d["place"]["i"] for d in dropped], ["a"])
        a["q"] = 0.9
        _, dropped, _ = f.apply([a, b], osm, None)
        self.assertEqual(dropped, [])


class Names(unittest.TestCase):
    def test_matches(self):
        for a, b in [("Cafe Ceres", "Café Cerés"), ("Breadsmith", "Breadsmith Bakery"), ("Bushel & Peck", "Bushel and Peck"),
                     ("Spyhouse Coffee Shop", "Spyhouse"), ("Penny's Coffee", "Pennys"),
                     ("Famous Dave's Bar-B-Que", "Famous Daves")]:
            self.assertTrue(f.names_match(a, b), (a, b))

    def test_non_matches(self):
        for a, b in [("Penny's Coffee", "Marc Heu Patisserie"), ("Grey Ghost Grub L.l.c", "Hello Pizza"),
                     ("Pizza Luna", "Luna & The Bear")]:
            self.assertFalse(f.names_match(a, b), (a, b))


class Pages(unittest.TestCase):
    def page(self, name, html, url="https://x.example/"):
        return f.classify_page(name, url, url, html.encode(), "text/html; charset=utf-8").state

    def test_live(self):
        self.assertEqual(self.page("Bushel & Peck", "<title>Bushel &amp; Peck | Minneapolis</title><p>Hours Wed-Sun</p>"), "live")
        self.assertEqual(self.page("Rustica Bakery", "<p>x</p>", url="https://rusticabakery.com/"), "live")  # name in domain

    def test_dead(self):
        self.assertEqual(self.page("Joe's Bagels", "<title>This domain is for sale!</title>" + "<p>buy now</p>"), "dead")
        self.assertEqual(self.page("Joe's Bagels", "<p>After 12 years we have closed. Thank you!</p>"), "dead")
        forum = "<title>Gadget Forum</title>" + "<p>phone monitoring tips for parents and more talk</p>" * 20
        self.assertEqual(self.page("Joe's Bagels", forum), "unknown")  # portals and wrong links aren't closures

    def test_script_only_site_is_unknown(self):
        self.assertEqual(self.page("Joe's Bagels", "<html><body><div id=root></div><script>x()</script></body></html>"), "unknown")

    def test_address_key(self):
        self.assertEqual(f.address_key("3509 W 44th St, Minneapolis"), "3509 w 44th")
        self.assertIsNone(f.address_key("Southdale Center, Edina"))


class Cache(unittest.TestCase):
    def test_ttl_and_prune(self):
        import tempfile, json
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "w.json"
            c = f.WebCache(path)
            c.put("https://a.example", "A Cafe", f.WebResult("live", "ok"))
            c.put("https://b.example", "B Cafe", f.WebResult("unknown", "403", at="2000-01-01"))
            self.assertEqual(c.get("https://a.example", "A Cafe").state, "live")
            self.assertIsNone(c.get("https://b.example", "B Cafe"))  # expired
            c.save({f.WebCache.key("https://a.example", "A Cafe")})
            self.assertEqual(len(json.loads(path.read_text())), 1)

    def test_old_rule_verdicts_are_rechecked(self):
        c = f.WebCache(None)
        today = f.date.today().isoformat()
        c.data[f.WebCache.key("https://a.example", "A")] = {"s": "dead", "why": "HTTP 404", "at": today}  # no "v"
        c.data[f.WebCache.key("https://b.example", "B")] = {"s": "live", "why": "ok", "at": today}
        self.assertIsNone(c.get("https://a.example", "A"))
        self.assertEqual(c.get("https://b.example", "B").state, "live")


class Redirects(unittest.TestCase):
    def test_308_is_followed(self):
        self.assertTrue(hasattr(f._NoAuthRedirect, "http_error_308"))


if __name__ == "__main__":
    unittest.main()
