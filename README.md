# bakery-quest-data

Static place catalog for Bakery Quest: Overture Maps places, cut into versioned JSON tiles and served from Netlify.

## First run (do these in order)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r scripts/requirements.txt

# 1. See which taxonomy ids exist in real data, then fix taxonomy.json to match.
python scripts/build_catalog.py discover --region chicago

# 2. Build. Prints per-region, per-category counts and tile sizes.
python scripts/build_catalog.py build
```

Check the counts per region look plausible and the largest tile is well under ~400 KB gzipped.
If not, lower `tileDeg` in `regions.json` (0.0625 halves the tile width and height).

Add a region: append to `regions.json` and rerun with `--force` (same release).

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
| `release`, `previous` | current release and the one before it (both stay deployed) |
| `tileDeg` | tile size in degrees |
| `tilePath` | `releases/{release}/t/{tx}_{ty}.json` |
| `regions[]` | `{id, name, bbox:[w,s,e,n], count}`. **Coverage ends at the bbox**, even if a tile extends past it |
| `tiles` | `{ "tx_ty": placeCount }`. Request only keys listed here; absent tiles are empty |
| `attribution` | `{text, url}`. Must be shown in the app |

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

Clients must cache by full URL and use the `release` from the manifest: that is what makes tiles immutable.

## Licence

Overture places are CDLA-Permissive-2.0 (some sources Apache-2.0 or CC0): keep the attribution visible.
