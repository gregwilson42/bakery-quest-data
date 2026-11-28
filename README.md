# bakery-quest-data

Static place catalog for Bakery Quest: Overture Maps places, with probably-closed places removed, cut into
versioned JSON tiles and served from Netlify.

## First run (do these in order)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r scripts/requirements.txt

# 1. See which taxonomy ids exist in real data, then fix taxonomy.json to match.
python scripts/build_catalog.py discover --region chicago

# 2. Build. Prints per-region, per-category counts, how many places were dropped as closed, and tile sizes.
python scripts/build_catalog.py build

# Tests for the closure checks (offline, no extra dependencies)
python -m unittest scripts/test_freshness.py
```

Check the counts per region look plausible and the largest tile is well under ~400 KB gzipped.
If not, lower `tileDeg` in `regions.json` (0.0625 halves the tile width and height).

Add a region: append to `regions.json` and rerun with `--force`.

Every build gets its own release id, `<Overture release>-b<build>` (e.g. `2026-11-18.0-b2`): the first build of
an Overture release is `b1`, and each `--force` rebuild of it adds one. Tiles are cached forever by URL, so
a rebuild has to publish under a new id for browsers to pick up the changes.

## Closure checks

Overture keeps listings long after a place closes, so the build checks every place against OpenStreetMap
and, for places OSM doesn't have, the place's website (`scripts/freshness.py`; the rules are in its docstring).
In short, a place is dropped when OSM maps it as closed, OSM has a different place at that exact spot,
OSM has it somewhere else (moved), a lower-confidence place shares its address with another of the same
category, or its website is gone (the domain doesn't resolve, the home page is a 404, or it's parked or says
closed). A website that just doesn't mention the place is not counted against it, and a live website saves a
place that OSM seems to show elsewhere. Each kept place gets `f`:
2 = confirmed by OSM, 1 = its website still names it, 0 = unconfirmed.

- `checks/dropped.csv` lists every dropped place with the rule and reason. **Skim it after each build**;
  if a rule misfires, tune it in `freshness.py` and add the case to `scripts/test_freshness.py`.
- `checks/websites.json` caches website verdicts (30 days; 7 for "unknown") so each build only fetches new or
  stale sites. It is committed so the weekly workflow keeps it. The first build checks every site: allow an hour.
- `--report-only` runs the checks and writes `dropped.csv` but keeps everything. Use it to review a rule change.
- `--no-osm-check`, `--no-web-check` skip one signal. If Overpass is down, that region's OSM rules are skipped
  for the build (see `checks.osm` in the manifest). If known-good sites don't load, or more than 35% of
  websites look dead, website verdicts are ignored for that build, so a network problem never empties the map.
- OSM data is fetched from the public Overpass API, at most once per region per day (cached in `.cache/osm/`).

## Deploy

1. Push this repo to GitHub.
2. Netlify: new project from that repo. Publish directory `site`, no build command (it is in `netlify.toml`).
   New projects start private on credit-based accounts: publish it, or tile requests will fail.
3. The workflow `.github/workflows/catalog.yml` runs weekly, rebuilds only when Overture has a newer release,
   and commits the result. Netlify deploys on that push.
   GitHub may pause scheduled workflows in repos with no recent activity: glance at the Actions tab monthly.

## Contract with the app

`/catalog/manifest.json`

| field | meaning |
|---|---|
| `release`, `previous` | current release id and the one before it (both stay deployed). Ids look like `2026-11-18.0-b2`; older manifests used the bare Overture release |
| `overture`, `build` | the Overture release the tiles were built from, and the build number for it |
| `tileDeg` | tile size in degrees |
| `tilePath` | `releases/{release}/t/{tx}_{ty}.json` |
| `regions[]` | `{id, name, bbox:[w,s,e,n], count}`. **Coverage ends at the bbox**, even if a tile extends past it |
| `tiles` | `{ "tx_ty": placeCount }`. Request only keys listed here; absent tiles are empty |
| `attribution` | `{text, url}`. Must be shown in the app (includes OpenStreetMap when the OSM checks ran) |
| `checks` | `{osm: {regionId: bool}, web, reportOnly, dropped: {rule: n}, kept: {rule: n}}`, for information |

Tile math (tile files are named by these indices):

```ts
tx = Math.floor((lng + 180) / tileDeg)
ty = Math.floor((lat + 90) / tileDeg)
```

To search around `(lat, lng)` within `r` km: convert `r` to degrees (`dLat = r/111.32`, `dLng = r/(111.32*cos(lat))`),
take every tile index in `[floor((lng-dLng+180)/deg) .. floor((lng+dLng+180)/deg)]` × the same for lat,
keep those present in `manifest.tiles`, fetch them, then filter by real distance.

Tile file: `{"v":1,"tile":"tx_ty","places":[...]}`, each place:

| key | meaning |
|---|---|
| `i` | Overture GERS id (stable across releases) |
| `n` | name |
| `y`, `x` | latitude, longitude |
| `c` | `bakery` \| `brewery` \| `distillery` \| `beer_garden` \| `cafe` \| `sandwich_shop` \| `bar` \| `restaurant` |
| `t` | Overture taxonomy.primary (optional) |
| `q` | confidence 0..1 (optional) |
| `a`, `w` | address line, website (optional) |
| `f` | freshness: 2 confirmed by OpenStreetMap, 1 website still names it, 0 unconfirmed |

Clients must cache by full URL and use the `release` from the manifest: that is what makes tiles immutable.

## Licence

Overture places are CDLA-Permissive-2.0 (some sources Apache-2.0 or CC0): keep the attribution visible.
The closure checks use OpenStreetMap data (ODbL): the `f` values and the choice of what to drop are derived
from it, so the attribution names OpenStreetMap contributors too.
