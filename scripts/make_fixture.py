#!/usr/bin/env python3
"""Writes a synthetic parquet file shaped like Overture's places schema, for offline tests.
   usage: make_fixture.py OUT_DIR   (creates OUT_DIR/theme=places/type=place/part-0.parquet)"""
import random
import sys
import uuid
from pathlib import Path

import duckdb

out = Path(sys.argv[1]) / "theme=places" / "type=place"
out.mkdir(parents=True, exist_ok=True)
rnd = random.Random(7)

KINDS = [  # (taxonomy.primary, hierarchy, basic_category, weight)
    ("bakery", ["food_and_drink", "bakery"], "bakery", 3),
    ("coffee_shop", ["food_and_drink", "cafe", "coffee_shop"], "cafe", 5),
    ("brewery", ["food_and_drink", "bar", "brewery"], "brewery", 2),
    ("pizza_restaurant", ["food_and_drink", "restaurant", "pizza_restaurant"], "restaurant", 12),
    ("thai_restaurant", ["food_and_drink", "restaurant", "thai_restaurant"], "restaurant", 6),
    ("dentist", ["health_care", "dentist"], "dentist", 6),  # must be excluded
]
CENTERS = [  # (lat, lng, spread, n)
    (41.88, -87.63, 0.07, 2500),  # Chicago
    (44.98, -93.20, 0.09, 1500),  # Minneapolis / St. Paul
    (27.95, -82.46, 0.05, 900),   # Tampa
    (43.04, -87.91, 0.04, 300),   # Milwaukee: outside every region, must be excluded
]

con = duckdb.connect()
con.execute("""CREATE TABLE t (
  id VARCHAR, bbox STRUCT(xmin FLOAT, ymin FLOAT, xmax FLOAT, ymax FLOAT), names STRUCT("primary" VARCHAR),
  confidence DOUBLE, operating_status VARCHAR, basic_category VARCHAR,
  taxonomy STRUCT("primary" VARCHAR, hierarchy VARCHAR[], alternates VARCHAR[]),
  addresses STRUCT(freeform VARCHAR, locality VARCHAR, postcode VARCHAR, region VARCHAR, country VARCHAR)[],
  websites VARCHAR[])""")

rows = []
for lat0, lng0, spread, n in CENTERS:
    for i in range(n):
        prim, hier, basic, _ = rnd.choices(KINDS, weights=[k[3] for k in KINDS])[0]
        lat, lng = rnd.gauss(lat0, spread), rnd.gauss(lng0, spread * 1.3)
        roll = rnd.random()
        name = None if roll < 0.01 else f"Test {prim.replace('_', ' ').title()} {i}"
        conf = rnd.choice([0.95, 0.9, 0.8, 0.7, 0.3]) if roll > 0.05 else 0.2
        status = "permanently_closed" if 0.05 <= roll < 0.08 else "open"
        addr = f"{rnd.randint(1, 9999)} Main St" if roll > 0.1 else None
        web = [f"https://example.com/{i}"] if roll > 0.5 else None
        rows.append((str(uuid.UUID(int=rnd.getrandbits(128), version=4)), lng, lat, name, conf, status, basic, prim, hier, addr, web))

con.executemany(
    """INSERT INTO t VALUES (?, {'xmin': ?::FLOAT, 'ymin': ?::FLOAT, 'xmax': ?::FLOAT, 'ymax': ?::FLOAT},
       {'primary': ?::VARCHAR}, ?::DOUBLE, ?::VARCHAR, ?::VARCHAR,
       {'primary': ?::VARCHAR, 'hierarchy': ?::VARCHAR[], 'alternates': []::VARCHAR[]},
       CASE WHEN ?::VARCHAR IS NULL THEN NULL
            ELSE [{'freeform': ?::VARCHAR, 'locality': 'Testville', 'postcode': NULL::VARCHAR, 'region': NULL::VARCHAR, 'country': 'US'}] END,
       ?::VARCHAR[])""",
    [(r[0], r[1], r[2], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[9], r[10]) for r in rows],
)
con.execute(f"COPY t TO '{out / 'part-0.parquet'}' (FORMAT parquet)")
print(f"wrote {len(rows)} rows to {out}")
