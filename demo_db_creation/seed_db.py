#!/usr/bin/env python3
"""
seed_db.py — Generate Hebrew military command-tree data and load into PostgreSQL.
Hierarchy: Pikud > Ugda > Hativa > Gdud > Pluga > Force

Tree shape:
  2 Pikudim
    2 Ugdot each  (4 total)
      2 Hatavot each  (8 total)
        3 Gdudim each  (24 total)
          3 Plugot each  (72 total)
            4 Forces each  (288 total)
"""

import math
import random
import time
import uuid
from datetime import datetime, timezone

import pg8000.dbapi as pg8000

# ---------------------------------------------------------------------------
# Config — read from .env in the same directory
# ---------------------------------------------------------------------------
import os, pathlib

def _load_env():
    env_path = pathlib.Path(__file__).parent / ".env"
    cfg = {}
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line and "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg

_env = _load_env()
DB_CONFIG = dict(
    host=_env.get("PGHOST", "localhost"),
    port=int(_env.get("PGPORT", 5432)),
    dbname=_env.get("PGDATABASE", "sasos"),
    user=_env.get("PGUSER", "postgres"),
    password=_env.get("PGPASSWORD", ""),
)

# Geographic bounding box  (min_lon, min_lat, max_lon, max_lat)
# Covers roughly Israel + immediate surroundings
TOTAL_BBOX = (34.3, 29.5, 36.1, 33.3)

random.seed(42)

# ---------------------------------------------------------------------------
# Name pools
# ---------------------------------------------------------------------------
FORCE_TYPES = ["ט120", "ט175", "נ200", "נ500", "ח7"]

OP_NAMES = [
    "ברק", "חץ", "מלאך", "כוכב", "שביט", "פלסר", "קוואזר",
    "נובה", "אורביט", "קוסמוס", "פולסר", "מטאור", "לונה", "נוגה",
    "מאדים", "גלקסיה", "תמנון", "קודקוד", "מנעול", "נשר", "בז",
    "עיט", "אריה", "נמר", "פנתר", "כיפה", "מגן", "חרב", "אש",
    "יטבתה", "מצדה", "ערד", "גלעד", "גלבוע", "חרמון", "כרמל",
    "ציון", "מורייה", "בשן", "ירקון", "כינרת", "ערבה", "נגב",
]

PLUGA_LETTERS = ["א", "ב", "ג"]

PIKUD_DEFS = [
    "פיקוד חלל צפון",
    "פיקוד חלל דרום",
]

UGDA_NUMBERS = random.sample(range(50, 260), 4)

HATIVA_PREFIXES = ["חט' לונה", "חט' חצן", "חט' חיר", "מאדים", "יחידה"]

GDUD_PREFIXES = ["גד' חיר", "גד' חצן", "גדסח", "גד' צנחנים"]


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def subdivide(bbox, n, margin=0.015):
    """Split bbox into n sub-boxes arranged in a grid."""
    min_lon, min_lat, max_lon, max_lat = bbox
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    lon_step = (max_lon - min_lon) / cols
    lat_step = (max_lat - min_lat) / rows
    boxes = []
    for i in range(n):
        col = i % cols
        row = i // cols
        boxes.append((
            round(min_lon + col * lon_step + margin, 6),
            round(min_lat + row * lat_step + margin, 6),
            round(min_lon + (col + 1) * lon_step - margin, 6),
            round(min_lat + (row + 1) * lat_step - margin, 6),
        ))
    return boxes[:n]


def bbox_to_wkt(bbox):
    a, b, c, d = bbox   # min_lon, min_lat, max_lon, max_lat
    return f"POLYGON(({a} {b}, {c} {b}, {c} {d}, {a} {d}, {a} {b}))"


def random_point(bbox):
    return (
        round(random.uniform(bbox[0], bbox[2]), 6),
        round(random.uniform(bbox[1], bbox[3]), 6),
    )


def area_to_half_deg(area_m2):
    """Return half-side in degrees for a square approximating the given area."""
    side_m = math.sqrt(area_m2)
    return round(side_m / 2 / 111_000, 5)


def circle_wkt(lon, lat, half_deg):
    """Approximate circle as 8-point polygon."""
    pts = []
    for i in range(8):
        angle = 2 * math.pi * i / 8
        pts.append((round(lon + half_deg * math.cos(angle), 6),
                    round(lat + half_deg * math.sin(angle), 6)))
    pts.append(pts[0])
    coords = ", ".join(f"{p[0]} {p[1]}" for p in pts)
    return f"POLYGON(({coords}))"


# ---------------------------------------------------------------------------
# Force-name helpers
# ---------------------------------------------------------------------------

def make_force_name(pluga_letter, gdud_num, op_name, force_num):
    """Produce a realistic (occasionally noisy) force name."""
    r = random.random()
    if r < 0.55:
        sep = random.choice(["\\", "/"])
        return f"{pluga_letter}{sep}{op_name}{sep}{force_num}"
    elif r < 0.80:
        return f"יח' {op_name} {force_num}"
    elif r < 0.92:
        return f"חללית {op_name} {force_num}"
    else:
        # Manually-pinned: just a plain Hebrew name (may duplicate)
        return random.choice(OP_NAMES)


def normalize(name):
    return name.replace("/", "\\").strip()


# ---------------------------------------------------------------------------
# Settlements (static, realistic data)
# ---------------------------------------------------------------------------
# Each row: (name, lon_frac, lat_frac, type, area_m2, country)
# lon_frac / lat_frac are [0,1] fractions within TOTAL_BBOX
SETTLEMENT_DATA = [
    # ציון (Israel-like)
    ("קריית שמונה",  0.60, 0.95, "עיר",       5_200_000, "ציון"),
    ("נהריה",        0.50, 0.90, "עיר",       4_500_000, "ציון"),
    ("עכו",          0.48, 0.85, "עיר",       6_000_000, "ציון"),
    ("חיפה",         0.47, 0.80, "עיר",      45_000_000, "ציון"),
    ("נצרת",         0.55, 0.75, "עיר",      14_000_000, "ציון"),
    ("עפולה",        0.60, 0.73, "עיר",       7_500_000, "ציון"),
    ("טבריה",        0.65, 0.78, "עיר",       8_000_000, "ציון"),
    ("צפת",          0.62, 0.83, "עיר",       4_500_000, "ציון"),
    ("כרמיאל",       0.57, 0.84, "עיר",       6_000_000, "ציון"),
    ("זיכרון יעקב", 0.45, 0.70, "עיר",       5_000_000, "ציון"),
    ("חדרה",         0.43, 0.67, "עיר",      10_000_000, "ציון"),
    ("נתניה",        0.38, 0.63, "עיר",      17_000_000, "ציון"),
    ("הרצליה",       0.37, 0.58, "עיר",      20_000_000, "ציון"),
    ("תל אביב",      0.35, 0.53, "עיר",      52_000_000, "ציון"),
    ("רמת גן",       0.37, 0.53, "עיר",      13_000_000, "ציון"),
    ("פתח תקווה",    0.42, 0.55, "עיר",      20_000_000, "ציון"),
    ("ראשון לציון",  0.35, 0.49, "עיר",      25_000_000, "ציון"),
    ("רחובות",       0.37, 0.44, "עיר",      14_000_000, "ציון"),
    ("אשדוד",        0.30, 0.40, "עיר",      22_000_000, "ציון"),
    ("אשקלון",       0.27, 0.35, "עיר",      18_000_000, "ציון"),
    ("ירושלים",      0.52, 0.50, "עיר",     125_000_000, "ציון"),
    ("מודיעין",      0.47, 0.52, "עיר",      20_000_000, "ציון"),
    ("באר שבע",      0.32, 0.20, "עיר",      32_000_000, "ציון"),
    ("דימונה",       0.42, 0.14, "עיר",       8_000_000, "ציון"),
    ("מצפה רמון",    0.28, 0.10, "עירה",      2_000_000, "ציון"),
    ("אילת",         0.27, 0.01, "עיר",      13_000_000, "ציון"),
    ("כפר בלום",     0.67, 0.92, "כפר",         800_000, "ציון"),
    ("מאחז השומרון", 0.55, 0.62, "מאחז",        255_000, "ציון"),
    ("כפר הגליל",    0.58, 0.87, "כפר קטן",     120_000, "ציון"),
    # ארקדיה (fictional neighbor)
    ("נובה ארקדיה",  0.88, 0.88, "עיר",      30_000_000, "ארקדיה"),
    ("פורט גלקסיה",  0.92, 0.60, "עיר",      25_000_000, "ארקדיה"),
    ("כפר קוואזר",   0.90, 0.40, "כפר",         900_000, "ארקדיה"),
    ("מאחז פולסר",   0.85, 0.28, "מאחז",        255_000, "ארקדיה"),
    ("כפר לונה",     0.87, 0.14, "כפר קטן",     130_000, "ארקדיה"),
]


# ---------------------------------------------------------------------------
# Build the tree and collect rows
# ---------------------------------------------------------------------------

def build_tree():
    sector_rows = []    # (id, name, eshelon, wkt, lut, unit_name)
    force_rows  = []    # (name, norm, lon, lat, ts_ms, type, company, gdud, hativa)

    now = datetime.now(timezone.utc)
    used_hativa_nums = set()
    used_gdud_nums   = set()
    op_pool = list(OP_NAMES)

    ugda_bboxes = subdivide(TOTAL_BBOX, 4, margin=0.04)
    ugda_idx = 0

    for pikud_name in PIKUD_DEFS:
        for _ in range(2):          # 2 Ugdot per Pikud
            ugda_num  = UGDA_NUMBERS[ugda_idx]
            ugda_name = f"אוגדת {ugda_num}"
            ugda_bbox = ugda_bboxes[ugda_idx]
            ugda_idx += 1

            sector_rows.append((str(uuid.uuid4()), ugda_name, "אוגדה",
                                 bbox_to_wkt(ugda_bbox), now, pikud_name))

            for h, hativa_bbox in enumerate(subdivide(ugda_bbox, 2, margin=0.012)):
                # Unique hativa number
                while True:
                    hnum = random.randint(1, 99)
                    if hnum not in used_hativa_nums:
                        used_hativa_nums.add(hnum)
                        break
                prefix    = random.choice(HATIVA_PREFIXES)
                hativa_name = f"{prefix} {hnum}"

                sector_rows.append((str(uuid.uuid4()), hativa_name, "חטיבה",
                                     bbox_to_wkt(hativa_bbox), now, ugda_name))

                for gdud_bbox in subdivide(hativa_bbox, 3, margin=0.008):
                    # Unique gdud number
                    while True:
                        gnum = random.randint(1, 199)
                        if gnum not in used_gdud_nums:
                            used_gdud_nums.add(gnum)
                            break
                    gdud_prefix = random.choice(GDUD_PREFIXES)
                    gdud_name   = f"{gdud_prefix} {gnum}"

                    sector_rows.append((str(uuid.uuid4()), gdud_name, "גדוד",
                                         bbox_to_wkt(gdud_bbox), now, hativa_name))

                    for p_letter, pluga_bbox in zip(PLUGA_LETTERS,
                                                    subdivide(gdud_bbox, 3, margin=0.004)):
                        company = p_letter if random.random() < 0.5 else f"{p_letter}{gnum}"
                        pluga_sb_name = f"פלוגה {p_letter} גד' {gnum}"

                        sector_rows.append((str(uuid.uuid4()), pluga_sb_name, "פלוגה",
                                             bbox_to_wkt(pluga_bbox), now, gdud_name))

                        for _ in range(4):      # 4 forces per pluga
                            lon, lat = random_point(pluga_bbox)
                            op_name  = random.choice(op_pool)
                            fnum     = random.randint(1, 999)
                            name     = make_force_name(company, gnum, op_name, fnum)
                            ts_ms    = int(time.time() * 1000) - random.randint(0, 30 * 86_400_000)

                            force_rows.append((
                                name, normalize(name),
                                lon, lat,
                                ts_ms,
                                random.choice(FORCE_TYPES),
                                company,
                                gdud_name,
                                hativa_name,
                            ))

    return sector_rows, force_rows


def build_settlements():
    rows = []
    min_lon, min_lat, max_lon, max_lat = TOTAL_BBOX
    lon_span = max_lon - min_lon
    lat_span = max_lat - min_lat

    for name, lon_f, lat_f, stype, area, country in SETTLEMENT_DATA:
        center_lon = round(min_lon + lon_f * lon_span, 6)
        center_lat = round(min_lat + lat_f * lat_span, 6)
        half = area_to_half_deg(area)
        wkt  = bbox_to_wkt((center_lon - half, center_lat - half,
                             center_lon + half, center_lat + half))
        rows.append((name, wkt, country, stype, area))
    return rows


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("Building data...")
    sector_rows, force_rows = build_tree()
    settlement_rows = build_settlements()

    print(f"  {len(sector_rows)} sector boundaries")
    print(f"  {len(force_rows)} forces")
    print(f"  {len(settlement_rows)} settlements")

    conn = pg8000.connect(
        host=DB_CONFIG["host"],
        port=DB_CONFIG["port"],
        database=DB_CONFIG["dbname"],
        user=DB_CONFIG["user"],
        password=DB_CONFIG["password"],
    )
    cur = conn.cursor()

    print("Inserting sector_boundaries...")
    cur.executemany("""
        INSERT INTO sector_boundaries (id, name, eshelon_name, geometry_wkt, lut, unit_name)
        VALUES (%s, %s, %s, ST_GeomFromText(%s, 4326), %s, %s)
        ON CONFLICT (id) DO NOTHING
    """, sector_rows)

    print("Inserting forces...")
    cur.executemany("""
        INSERT INTO forces
            (name, normalized_name, geography, timestamp, type, company, gdud, hativa)
        VALUES
            (%s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s, %s, %s, %s, %s)
    """, force_rows)

    print("Inserting settlements...")
    cur.executemany("""
        INSERT INTO settlements (name, geojson_position, country, type, area)
        VALUES (%s, ST_GeomFromText(%s, 4326), %s, %s, %s)
    """, settlement_rows)

    conn.commit()
    cur.close()
    conn.close()
    print("Done — all rows committed.")


if __name__ == "__main__":
    main()
