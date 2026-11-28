#!/usr/bin/env python3
"""Bakery Quest catalog builder: Overture places -> versioned static JSON tiles.

  python scripts/build_catalog.py discover --region chicago   # which taxonomy ids exist? (run this first)
  python scripts/build_catalog.py build                       # latest Overture release -> site/catalog/

Reads Overture GeoParquet in place with DuckDB (no full download), keeps only the configured regions
and categories, drops places that have probably closed (scripts/freshness.py: OpenStreetMap + website
checks), writes one small JSON file per map tile plus a manifest. Safe to run repeatedly:
if the manifest was already built from the latest Overture release, it exits without touching anything.
Each build is published under its own release id (<overture release>-b<build>), so cached tiles never go stale.
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import duckdb

import freshness

REPO = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = "s3://overturemaps-us-west-2/release/{release}/theme=places/type=place/*.parquet"
STAC_URL = "https://stac.overturemaps.org/catalog.json"
RELEASE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(-[a-z]+)?\.\d+$")
USER_AGENT = "bakery-quest-data-catalog-builder/1.0 (+https://github.com/gregwilson42/bakery-quest-data)"
TILE_GZ_WARN = 400_000  # warn if a single tile compresses past this many bytes


def q(s: object) -> str:
    """SQL string literal. Inputs come from our own config files and CLI flags, never from the data."""
    return "'" + str(s).replace("'", "''") + "'"


def fail(msg: str, code: int = 1) -> "None":
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


# --------------------------------------------------------------------------- inputs

def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        fail(f"cannot read {path}: {e}")


def latest_release() -> str:
    # GitHub's shared runner IPs get rate-limited (HTTP 429), so identify ourselves and back off politely.
    req = urllib.request.Request(STAC_URL, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    delays = [5, 15, 45]
    for attempt in range(len(delays) + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                rel = json.load(r).get("latest")
            break
        except Exception as e:  # network, JSON, anything
            retryable = isinstance(e, urllib.error.URLError) and not (
                isinstance(e, urllib.error.HTTPError) and e.code != 429 and e.code < 500
            )
            if not retryable or attempt == len(delays):
                fail(f"could not read the latest release from {STAC_URL}: {e}\n       Pass --release YYYY-MM-DD.N explicitly.")
            wait = delays[attempt]
            retry_after = e.headers.get("Retry-After") if isinstance(e, urllib.error.HTTPError) and e.headers else None
            if retry_after and retry_after.strip().isdigit():
                wait = min(max(int(retry_after.strip()), wait), 120)
            print(f"STAC lookup failed ({e}); retrying in {wait}s ({attempt + 1}/{len(delays)})", file=sys.stderr)
            time.sleep(wait)
    if not isinstance(rel, str) or not RELEASE_RE.match(rel):
        fail(f"unexpected 'latest' value in the STAC catalog: {rel!r}")
    return rel


def resolve_source(args) -> tuple[str, str]:
    release = args.release or latest_release()
    if not RELEASE_RE.match(release):
        fail(f"release {release!r} does not look like YYYY-MM-DD.N")
    return release, (args.source or DEFAULT_SOURCE).replace("{release}", release)


def connect(source: str) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    if source.startswith("s3://"):
        con.execute("INSTALL httpfs")
        con.execute("LOAD httpfs")
        con.execute("SET s3_region='us-west-2'")  # bucket is public: no credentials needed
    return con


def read_columns(con, source: str) -> dict[str, str]:
    try:
        rows = con.execute(f"DESCRIBE SELECT * FROM read_parquet({q(source)}, hive_partitioning=1)").fetchall()
    except Exception as e:
        fail(f"cannot read parquet at {source}\n       {e}")
    cols = {r[0]: r[1] for r in rows}
    missing = [c for c in ("id", "names", "bbox", "taxonomy") if c not in cols]
    if missing:
        fail(
            f"this release has no {missing} column(s). Overture's places schema may have changed again;\n"
            f"       columns found: {sorted(cols)}"
        )
    return cols


# --------------------------------------------------------------------------- query

def category_case(rules: dict) -> str:
    whens = []
    for cat in rules["order"]:
        ids = rules["match"].get(cat, [])
        if not ids:
            continue
        cond = " OR ".join(
            f"tprimary = {q(i)} OR bc = {q(i)} OR list_contains(thier, {q(i)})" for i in ids
        )
        whens.append(f"WHEN {cond} THEN {q(cat)}")
    if not whens:
        fail("taxonomy.json has no match rules")
    return "CASE " + " ".join(whens) + " END"


def place_query(cols: dict[str, str], source: str, rules: dict, with_conf_filter: bool) -> str:
    has = cols.__contains__
    where = [
        "bbox.xmin BETWEEN ? AND ?",
        "bbox.ymin BETWEEN ? AND ?",
        "names.primary IS NOT NULL",
    ]
    if with_conf_filter and has("confidence"):
        where.append("COALESCE(confidence, 1) >= ?")
    if has("operating_status"):
        where.append("COALESCE(operating_status, 'open') <> 'permanently_closed'")
    return f"""
    SELECT id, name, lng, lat, conf, tprimary, addr, loc, web, cat FROM (
      SELECT id, name, lng, lat, conf, tprimary, thier, bc, addr, loc, web, {category_case(rules)} AS cat FROM (
        SELECT
          id,
          names.primary AS name,
          bbox.xmin AS lng,
          bbox.ymin AS lat,
          {"confidence" if has("confidence") else "NULL::DOUBLE"} AS conf,
          taxonomy.primary AS tprimary,
          taxonomy.hierarchy AS thier,
          {"basic_category" if has("basic_category") else "NULL::VARCHAR"} AS bc,
          {"addresses[1].freeform" if has("addresses") else "NULL::VARCHAR"} AS addr,
          {"addresses[1].locality" if has("addresses") else "NULL::VARCHAR"} AS loc,
          {"websites[1]" if has("websites") else "NULL::VARCHAR"} AS web
        FROM read_parquet({q(source)}, hive_partitioning=1)
        WHERE {" AND ".join(where)}
      )
    ) WHERE cat IS NOT NULL
    """


# --------------------------------------------------------------------------- tiles

def tile_key(lat: float, lng: float, deg: float) -> str:
    return f"{math.floor((lng + 180) / deg)}_{math.floor((lat + 90) / deg)}"


def slim(row: tuple) -> dict:
    pid, name, lng, lat, conf, sub, addr, loc, web, cat = row
    place = {"i": pid, "n": name.strip(), "y": round(lat, 5), "x": round(lng, 5), "c": cat}
    if sub:
        place["t"] = sub
    if conf is not None:
        place["q"] = round(conf, 2)
    street = ", ".join(p.strip() for p in (addr, loc) if p and p.strip())
    if street:
        place["a"] = street
    if web:
        place["w"] = web
    return place


def attribution(with_osm: bool) -> dict:
    osm = " Closed places are filtered using OpenStreetMap data © OpenStreetMap contributors (ODbL)." if with_osm else ""
    return {
        "text": "Places data © Overture Maps Foundation (sources include Meta, Microsoft, Foursquare and others, "
        "under CDLA-Permissive-2.0, Apache-2.0 and CC0-1.0)." + osm,
        "url": "https://overturemaps.org/attribution",
    }


# --------------------------------------------------------------------------- commands

def cmd_build(args) -> None:
    cfg = load_json(Path(args.regions))
    rules = load_json(Path(args.taxonomy))
    settings = cfg.get("settings", {})
    deg = float(settings.get("tileDeg", 0.125))
    min_conf = float(args.min_confidence if args.min_confidence is not None else settings.get("minConfidence", 0.5))
    regions = cfg["regions"]
    if args.only:
        regions = [r for r in regions if r["id"] in args.only]
        if not regions:
            fail(f"no region matches {args.only}")

    out_root = Path(args.out)
    cat_dir = out_root / "catalog"
    manifest_path = cat_dir / "manifest.json"
    old = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}

    overture, source = resolve_source(args)
    old_overture = old.get("overture", old.get("release"))  # manifests before builds had no "overture" field
    if old_overture == overture and not args.force:
        print(f"Catalog already built from {overture}; nothing to do. (--force to rebuild)")
        return
    # Tiles are cached forever per release id, so every build gets a new id: "<overture>-b<build>".
    # The first build of an Overture release is b1; each rebuild (--force) of the same release adds one.
    build = (int(old.get("build", 1)) + 1) if old_overture == overture else 1
    release = f"{overture}-b{build}"

    print(f"Release {release} (Overture {overture}, build {build})\nSource  {source}\n"
          f"Tiles   {deg} degrees, min confidence {min_conf}\n")
    con = connect(source)
    cols = read_columns(con, source)
    sql = place_query(cols, source, rules, with_conf_filter=True)

    checks_dir = Path(args.checks_dir)
    web_cache = freshness.WebCache(None if args.no_web_check else checks_dir / "websites.json")

    def web_check(jobs):
        return freshness.check_websites(jobs, web_cache, args.web_workers)

    seen: dict[str, dict] = {}
    handled: set[str] = set()  # every id already exported or dropped (regions can overlap)
    region_meta = []
    totals: Counter = Counter()
    rule_totals: Counter = Counter()
    dropped_all: list[dict] = []
    osm_ok: dict[str, bool] = {}
    for r in regions:
        w, s, e, n = r["bbox"]
        params = [w, e, s, n] + ([min_conf] if "confidence" in cols else [])
        rows = con.execute(sql, params).fetchall()
        fresh = []
        for row in rows:
            if row[0] in handled:  # a place inside two overlapping regions is checked and exported once
                continue
            handled.add(row[0])
            fresh.append(slim(row))

        osm = None
        if not args.no_osm_check:
            print(f"  {r['name']}: fetching OpenStreetMap...")
            osm = freshness.fetch_osm(r["bbox"], REPO / ".cache" / "osm", log=print)
            if osm is None:
                print(f"  WARNING: OpenStreetMap unavailable for {r['id']}; its OSM checks are skipped this build.")
        osm_ok[r["id"]] = osm is not None
        kept, dropped, rules_hit = freshness.apply(fresh, osm, None if args.no_web_check else web_check)
        if args.report_only:  # list what would go, but keep everything (marked unconfirmed)
            kept += [dict(d["place"], f=0) for d in dropped]
        for p in kept:
            seen[p["i"]] = p
        dropped_all += dropped
        rule_totals.update(rules_hit)

        by_cat: Counter = Counter(p["c"] for p in kept)
        totals.update(by_cat)
        region_meta.append({"id": r["id"], "name": r["name"], "bbox": r["bbox"], "count": sum(by_cat.values())})
        detail = ", ".join(f"{c} {by_cat.get(c, 0)}" for c in rules["order"])
        gone = ", ".join(f"{k} {v}" for k, v in sorted(rules_hit.items()) if k in freshness.DROP_RULES) or "none"
        verb = "would drop (report only)" if args.report_only else "dropped as probably closed"
        print(f"  {r['name']:<34} {sum(by_cat.values()):>7} places  ({detail})\n"
              f"  {'':<34} {verb}: {len(dropped)} ({gone})")

    web_cache.save({freshness.WebCache.key(freshness.normalize_url(p["w"]), p["n"])
                    for p in list(seen.values()) + [d["place"] for d in dropped_all]
                    if freshness.normalize_url(p.get("w"))})
    freshness.write_report(checks_dir / "dropped.csv", dropped_all)

    empty = [c for c in rules["order"] if totals.get(c, 0) == 0]
    if empty and not args.allow_empty_category:
        fail(
            f"no places matched category {empty}. The taxonomy ids in taxonomy.json are probably wrong.\n"
            f"       Run: python scripts/build_catalog.py discover --region {regions[0]['id']}",
            code=2,
        )
    if not seen:
        fail("no places exported at all", code=2)

    tiles: dict[str, list[dict]] = {}
    for p in seen.values():
        tiles.setdefault(tile_key(p["y"], p["x"], deg), []).append(p)

    # Write into a temp dir, then move into place, so a crash never leaves a half-written release.
    releases = cat_dir / "releases"
    tmp = releases / f".{release}.tmp"
    final = releases / release
    if tmp.exists():
        shutil.rmtree(tmp)
    (tmp / "t").mkdir(parents=True)
    sizes: dict[str, tuple[int, int]] = {}
    for key in sorted(tiles):
        tiles[key].sort(key=lambda p: p["i"])  # deterministic output keeps git diffs and caches honest
        blob = json.dumps({"v": 1, "tile": key, "places": tiles[key]}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        (tmp / "t" / f"{key}.json").write_bytes(blob)
        sizes[key] = (len(blob), len(gzip.compress(blob, 6)))
    if final.exists():
        shutil.rmtree(final)
    tmp.rename(final)

    previous = old.get("release") if old.get("release") != release else old.get("previous")
    manifest = {
        "schema": 1,
        "release": release,
        "overture": overture,
        "build": build,
        "previous": previous,
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tileDeg": deg,
        "tilePath": "releases/{release}/t/{tx}_{ty}.json",
        "categories": rules["order"],
        "attribution": attribution(any(osm_ok.values())),
        "checks": {
            "osm": osm_ok,
            "web": not args.no_web_check,
            "reportOnly": bool(args.report_only),
            "dropped": {k: v for k, v in sorted(rule_totals.items()) if k in freshness.DROP_RULES},
            "kept": {k: v for k, v in sorted(rule_totals.items()) if k not in freshness.DROP_RULES},
        },
        "regions": region_meta,
        "tiles": {k: len(v) for k, v in sorted(tiles.items())},
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    keep = {release, previous}
    for d in releases.iterdir():
        if d.is_dir() and d.name not in keep:
            shutil.rmtree(d)

    raw = sum(v[0] for v in sizes.values())
    gz = sum(v[1] for v in sizes.values())
    big = max(sizes.items(), key=lambda kv: kv[1][1])
    print(
        f"\nWrote {len(tiles)} tiles, {len(seen)} places. {raw/1e6:.2f} MB raw, ~{gz/1e6:.2f} MB gzipped.\n"
        f"Largest tile {big[0]}: {big[1][0]/1e3:.0f} KB raw, ~{big[1][1]/1e3:.0f} KB gzipped."
    )
    if big[1][1] > TILE_GZ_WARN:
        print(f"WARNING: the largest tile is over {TILE_GZ_WARN/1e3:.0f} KB gzipped. Lower tileDeg in regions.json.")
    print(f"Manifest: {manifest_path}  (previous release kept: {previous})")
    verb = "Would drop" if args.report_only else "Dropped"
    print(f"{verb} as probably closed: {len(dropped_all)} (list: {checks_dir / 'dropped.csv'})")


def cmd_discover(args) -> None:
    cfg = load_json(Path(args.regions))
    region = next((r for r in cfg["regions"] if r["id"] == args.region), None)
    if region is None:
        fail(f"unknown region {args.region!r}; choose from {[r['id'] for r in cfg['regions']]}")
    _, source = resolve_source(args)
    con = connect(source)
    cols = read_columns(con, source)
    w, s, e, n = region["bbox"]
    basic = "basic_category" if "basic_category" in cols else "NULL::VARCHAR"

    def run(extra: str):
        return con.execute(
            f"""SELECT taxonomy.hierarchy[1] AS l0, {basic} AS basic, taxonomy.primary AS "primary", count(*) AS n
                FROM read_parquet({q(source)}, hive_partitioning=1)
                WHERE bbox.xmin BETWEEN ? AND ? AND bbox.ymin BETWEEN ? AND ? {extra}
                GROUP BY ALL ORDER BY n DESC LIMIT {int(args.limit)}""",
            [w, e, s, n],
        ).fetchall()

    rows = run(f"AND taxonomy.hierarchy[1] = {q(args.l0)}")
    if not rows:
        print(f"Nothing under top-level category {args.l0!r}; showing the most common categories overall.\n")
        rows = run("")
    print(f"{'top level':<22}{'basic_category':<26}{'taxonomy.primary':<36}places")
    for l0, b, p, c in rows:
        print(f"{str(l0):<22}{str(b):<26}{str(p):<36}{c}")
    print("\nPut the ids you want into taxonomy.json (its \"order\" lists the categories).")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--release", help="Overture release, e.g. 2026-11-18.0 (default: latest from the STAC catalog)")
        p.add_argument("--source", help="parquet glob; {release} is substituted (default: Overture's public S3 bucket)")
        p.add_argument("--regions", default=str(REPO / "regions.json"))
        p.add_argument("--taxonomy", default=str(REPO / "taxonomy.json"))

    b = sub.add_parser("build", help="build tiles and manifest")
    common(b)
    b.add_argument("--out", default=str(REPO / "site"))
    b.add_argument("--only", action="append", help="build only this region id (repeatable)")
    b.add_argument("--min-confidence", type=float)
    b.add_argument("--force", action="store_true",
                   help="rebuild even if this Overture release is already published (as the next build number)")
    b.add_argument("--allow-empty-category", action="store_true")
    b.add_argument("--no-osm-check", action="store_true", help="skip the OpenStreetMap closure checks")
    b.add_argument("--no-web-check", action="store_true", help="skip checking place websites")
    b.add_argument("--web-workers", type=int, default=24, help="websites checked in parallel (default 24)")
    b.add_argument("--report-only", action="store_true",
                   help="run the closure checks and write dropped.csv, but keep every place in the tiles")
    b.add_argument("--checks-dir", default=str(REPO / "checks"), help="website cache and dropped.csv go here")
    b.set_defaults(fn=cmd_build)

    d = sub.add_parser("discover", help="list the taxonomy ids present in a region")
    common(d)
    d.add_argument("--region", required=True)
    d.add_argument("--l0", default="food_and_drink")
    d.add_argument("--limit", type=int, default=60)
    d.set_defaults(fn=cmd_discover)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
