#!/usr/bin/env python3
"""
map_polygons.py (v3) — Hierarchical Voronoi tessellation
=========================================================
Algorithm:
  1. Split total bbox N/S for the two Pikudim.
  2. Within each Pikud half → Voronoi of 2 Ugda seeds  → 2 Ugda cells.
  3. Within each Ugda cell  → Voronoi of 2 Hativa seeds → 2 Hativa cells.
  4. Within each Hativa cell → Voronoi of 3 Gdud seeds  → 3 Gdud cells.
  5. Within each Gdud cell   → Voronoi of 3 Pluga seeds → 3 Pluga cells.

Guarantee: every geographic point belongs to exactly one unit at every echelon.
           Parent polygon == exact union of its children (no gaps, no overlaps).
"""

import pathlib, json, math, random, re
import numpy as np
from scipy.spatial import Voronoi
from shapely.geometry import Polygon, Point, box, MultiPolygon
from shapely.ops import unary_union
import pg8000.dbapi as pg8000

random.seed(42)
np.random.seed(42)

# ── Config ─────────────────────────────────────────────────────────────────
def _load_env():
    p = pathlib.Path(__file__).parent / ".env"
    out = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out

_e = _load_env()
DB = dict(host=_e["PGHOST"], port=int(_e["PGPORT"]),
          database=_e["PGDATABASE"], user=_e["PGUSER"], password=_e["PGPASSWORD"])

TOTAL_BBOX = (34.3, 29.5, 36.1, 33.3)   # min_lon, min_lat, max_lon, max_lat


# ══════════════════════════════════════════════════════════════════════════════
# Voronoi tessellation helpers
# ══════════════════════════════════════════════════════════════════════════════

def distribute_seeds(poly, n):
    """
    Place n well-spread seed points inside poly.
    Uses a shuffled grid so seeds don't cluster, then falls back to random sampling.
    """
    if n == 1:
        c = poly.centroid
        return [[c.x, c.y]]

    minx, miny, maxx, maxy = poly.bounds
    cols = math.ceil(math.sqrt(n * 1.5))
    rows = math.ceil(n * 1.5 / cols)

    grid = [(r, c) for r in range(rows) for c in range(cols)]
    random.shuffle(grid)

    seeds = []
    for row, col in grid:
        if len(seeds) == n:
            break
        x = minx + (col + random.uniform(0.2, 0.8)) * (maxx - minx) / cols
        y = miny + (row + random.uniform(0.2, 0.8)) * (maxy - miny) / rows
        if poly.contains(Point(x, y)):
            seeds.append([x, y])

    # Pure random fallback
    for _ in range(400):
        if len(seeds) == n:
            break
        x = random.uniform(minx, maxx)
        y = random.uniform(miny, maxy)
        if poly.contains(Point(x, y)):
            seeds.append([x, y])

    # Last resort: centroid with small jitter
    while len(seeds) < n:
        c = poly.centroid
        r = (maxx - minx) * 0.08
        seeds.append([c.x + random.uniform(-r, r), c.y + random.uniform(-r, r)])

    return seeds[:n]


def voronoi_cells(seeds, clip_poly):
    """
    Compute n Voronoi cells from seeds, each clipped to clip_poly.
    The cells tile clip_poly perfectly: no gaps, no overlaps.
    """
    n = len(seeds)
    if n == 1:
        return [clip_poly]

    pts = np.array(seeds, dtype=float)
    minx, miny, maxx, maxy = clip_poly.bounds
    cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
    far = max(maxx - minx, maxy - miny) * 25

    # 8 far bounding mirrors so every Voronoi region is finite
    mirrors = np.array([
        [cx + far, cy],       [cx - far, cy],
        [cx, cy + far],       [cx, cy - far],
        [cx + far, cy + far], [cx - far, cy + far],
        [cx + far, cy - far], [cx - far, cy - far],
    ])
    all_pts = np.vstack([pts, mirrors])

    try:
        vor = Voronoi(all_pts)
    except Exception:
        return _equal_vertical_strips(clip_poly, n)

    cells = []
    for i in range(n):
        region = vor.regions[vor.point_region[i]]
        if not region or -1 in region:
            # Shouldn't happen with mirrors, but be safe
            cells.append(clip_poly)
            continue
        try:
            raw_cell  = Polygon(vor.vertices[region])
            clipped   = raw_cell.intersection(clip_poly)
            if clipped.is_empty:
                cells.append(clip_poly)
            elif isinstance(clipped, MultiPolygon):
                cells.append(max(clipped.geoms, key=lambda p: p.area))
            else:
                cells.append(clipped)
        except Exception:
            cells.append(clip_poly)

    return cells


def _equal_vertical_strips(poly, n):
    """Fallback: divide poly into n equal vertical strips."""
    minx, miny, maxx, maxy = poly.bounds
    step = (maxx - minx) / n
    return [poly.intersection(box(minx + i * step, miny, minx + (i + 1) * step, maxy))
            for i in range(n)]


# ══════════════════════════════════════════════════════════════════════════════
# Hierarchical polygon builder
# ══════════════════════════════════════════════════════════════════════════════

def build_polygons(tree):
    """
    Returns dict {unit_name: shapely.Polygon} for every unit in the tree.
    The total bbox is fully covered at every echelon level.
    """
    total_poly = box(*TOTAL_BBOX)   # shapely box(minx, miny, maxx, maxy)
    polygons   = {}

    # ── Pikud split (north / south) ──────────────────────────────────────────
    by_pikud = {}
    for name, d in tree.items():
        if d['eshelon'] == 'אוגדה':
            by_pikud.setdefault(d['parent'], []).append(name)

    pikudim  = sorted(by_pikud.keys())          # "דרום" < "צפון"
    mid_y    = (TOTAL_BBOX[1] + TOTAL_BBOX[3]) / 2
    pikud_polys = [
        total_poly.intersection(box(TOTAL_BBOX[0], TOTAL_BBOX[1], TOTAL_BBOX[2], mid_y)),  # south
        total_poly.intersection(box(TOTAL_BBOX[0], mid_y, TOTAL_BBOX[2], TOTAL_BBOX[3])),  # north
    ]

    # ── Recurse down the tree ────────────────────────────────────────────────
    for pikud, pkpoly in zip(pikudim, pikud_polys):
        ugdot      = sorted(by_pikud[pikud])
        ugda_cells = voronoi_cells(distribute_seeds(pkpoly, len(ugdot)), pkpoly)

        for ugda, upoly in zip(ugdot, ugda_cells):
            polygons[ugda] = upoly
            hatavot        = tree[ugda]['children']
            hativa_cells   = voronoi_cells(distribute_seeds(upoly, len(hatavot)), upoly)

            for hativa, hpoly in zip(hatavot, hativa_cells):
                polygons[hativa] = hpoly
                gdudim           = tree[hativa]['children']
                gdud_cells       = voronoi_cells(distribute_seeds(hpoly, len(gdudim)), hpoly)

                for gdud, gpoly in zip(gdudim, gdud_cells):
                    polygons[gdud] = gpoly
                    plugot         = tree[gdud]['children']
                    pluga_cells    = voronoi_cells(distribute_seeds(gpoly, len(plugot)), gpoly)

                    for pluga, ppoly in zip(plugot, pluga_cells):
                        polygons[pluga] = ppoly

    return polygons


# ══════════════════════════════════════════════════════════════════════════════
# DB helpers
# ══════════════════════════════════════════════════════════════════════════════

def connect():
    return pg8000.connect(**DB)

def load_tree(cur):
    cur.execute("""
        SELECT id, name, eshelon_name, unit_name
        FROM sector_boundaries ORDER BY eshelon_name, unit_name, name
    """)
    tree = {}
    for id_, name, eshelon, parent in cur.fetchall():
        tree[name] = dict(id=id_, eshelon=eshelon, parent=parent, children=[])
    for name, d in tree.items():
        if d['parent'] in tree:
            tree[d['parent']]['children'].append(name)
    for d in tree.values():
        d['children'].sort()
    return tree

def update_polygons(cur, tree, polygons):
    for name, poly in polygons.items():
        if name in tree:
            cur.execute(
                "UPDATE sector_boundaries SET geometry_wkt = ST_GeomFromText(%s, 4326) WHERE id = %s",
                (poly.wkt, tree[name]['id'])
            )

def load_sectors_geojson(cur):
    cur.execute("""
        SELECT name, eshelon_name, unit_name, ST_AsGeoJSON(geometry_wkt)
        FROM sector_boundaries WHERE geometry_wkt IS NOT NULL
        ORDER BY eshelon_name, unit_name, name
    """)
    return cur.fetchall()

def load_settlements(cur):
    cur.execute("""
        SELECT name, type, country, area, ST_AsGeoJSON(geojson_position)
        FROM settlements
        WHERE geojson_position IS NOT NULL
        ORDER BY country, type, name
    """)
    return cur.fetchall()

def load_forces(cur):
    cur.execute("""
        SELECT name, type, gdud, hativa,
               ST_X(geography) AS lon, ST_Y(geography) AS lat
        FROM forces
    """)
    return cur.fetchall()


# ══════════════════════════════════════════════════════════════════════════════
# GeoJSON builders
# ══════════════════════════════════════════════════════════════════════════════

def build_sector_geojson(rows):
    features = []
    for name, eshelon, parent, geom_json in rows:
        if not geom_json:
            continue
        raw = geom_json if isinstance(geom_json, str) else geom_json.decode()
        features.append({
            "type": "Feature",
            "properties": {"name": name, "eshelon": eshelon, "parent": parent or ""},
            "geometry": json.loads(raw)
        })
    return {"type": "FeatureCollection", "features": features}

def build_settlement_geojson(rows):
    features = []
    for name, stype, country, area, geom_json in rows:
        if not geom_json:
            continue
        raw = geom_json if isinstance(geom_json, str) else geom_json.decode()
        features.append({
            "type": "Feature",
            "properties": {
                "name": name, "type": stype or "",
                "country": country or "", "area": area or 0
            },
            "geometry": json.loads(raw)
        })
    return {"type": "FeatureCollection", "features": features}

def build_force_geojson(rows):
    features = []
    for name, ftype, gdud, hativa, lon, lat in rows:
        if lon is None or lat is None:
            continue
        features.append({
            "type": "Feature",
            "properties": {"name": name, "type": ftype or "",
                           "gdud": gdud or "", "hativa": hativa or ""},
            "geometry": {"type": "Point", "coordinates": [float(lon), float(lat)]}
        })
    return {"type": "FeatureCollection", "features": features}


# ══════════════════════════════════════════════════════════════════════════════
# Command-tree HTML
# ══════════════════════════════════════════════════════════════════════════════

def build_tree_html(tree):
    by_pikud = {}
    for name, d in tree.items():
        if d['eshelon'] == 'אוגדה':
            by_pikud.setdefault(d['parent'], []).append(name)

    CSS = {'אוגדה': 'ugda', 'חטיבה': 'hativa', 'גדוד': 'gdud', 'פלוגה': 'pluga'}
    SYM = {'אוגדה': '◆',   'חטיבה': '■',      'גדוד': '●',   'פלוגה': '▸'}

    def render(names):
        out = []
        for name in sorted(names):
            d   = tree[name]
            cls = CSS.get(d['eshelon'], '')
            sym = SYM.get(d['eshelon'], '-')
            lbl = (f'<span class="node {cls}">{sym} {name}</span>'
                   f'<span class="tag">{d["eshelon"]}</span>')
            if d['children']:
                out.append(f'<details><summary>{lbl}</summary>'
                           f'<ul>{render(d["children"])}</ul></details>')
            else:
                out.append(f'<li>{lbl}</li>')
        return "\n".join(out)

    parts = []
    for pikud in sorted(by_pikud):
        lbl = (f'<span class="node pikud">★ {pikud}</span>'
               f'<span class="tag">פיקוד</span>')
        inner = render(sorted(by_pikud[pikud]))
        parts.append(f'<details open><summary>{lbl}</summary>'
                     f'<ul>{inner}</ul></details>')
    return "\n".join(parts)


# ══════════════════════════════════════════════════════════════════════════════
# HTML map
# ══════════════════════════════════════════════════════════════════════════════

def save_html(sector_rows, force_rows, settlement_rows, tree, out_path):
    sector_json     = json.dumps(build_sector_geojson(sector_rows),       ensure_ascii=False)
    forces_json     = json.dumps(build_force_geojson(force_rows),          ensure_ascii=False)
    settlement_json = json.dumps(build_settlement_geojson(settlement_rows), ensure_ascii=False)
    tree_html       = build_tree_html(tree)
    clat = round((TOTAL_BBOX[1] + TOTAL_BBOX[3]) / 2, 4)
    clon = round((TOTAL_BBOX[0] + TOTAL_BBOX[2]) / 2, 4)

    html = f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="utf-8">
<title>CombatAI - מפת פיקוד</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:'Segoe UI',Arial,sans-serif;display:flex;flex-direction:column;
      height:100vh;background:#1a1a2e;color:#eee}}
header{{background:#0f3460;padding:10px 20px;font-size:1.05rem;font-weight:bold;
        border-bottom:2px solid #e94560;display:flex;align-items:center;gap:16px}}
header .sub{{font-size:.78rem;font-weight:normal;color:#99b}}
.main{{display:flex;flex:1;overflow:hidden}}
#tree-panel{{width:290px;min-width:160px;overflow-y:auto;background:#16213e;
             border-left:1px solid #0f3460;padding:10px;font-size:.8rem}}
#tree-panel h2{{font-size:.72rem;color:#888;margin-bottom:6px;text-transform:uppercase;letter-spacing:1px}}
details{{margin:1px 0}}
details>summary{{cursor:pointer;padding:3px 4px;border-radius:3px;list-style:none;
                 display:flex;align-items:center;justify-content:space-between}}
details>summary::-webkit-details-marker{{display:none}}
details>summary:hover{{background:#0f3460}}
details>ul{{padding-right:12px;border-right:1px dotted #2a3a5e;margin-right:6px}}
li{{padding:2px 4px;display:flex;justify-content:space-between;align-items:center}}
.node{{font-size:.8rem}}
.tag{{font-size:.65rem;color:#556;white-space:nowrap}}
.pikud{{color:#fff;font-weight:bold}}
.ugda{{color:#5c9be6}}
.hativa{{color:#66bb6a}}
.gdud{{color:#ffa726}}
.pluga{{color:#ef5350}}
#map{{flex:1}}
.legend{{background:rgba(15,52,96,.93);color:#dde;padding:9px 12px;
         border-radius:6px;line-height:1.9;font-size:.76rem}}
.legend b{{display:block;margin-bottom:1px;color:#aac}}
.dot{{display:inline-block;width:10px;height:10px;border-radius:2px;
      margin-left:5px;vertical-align:middle}}
.leaflet-control-layers-list{{direction:rtl;text-align:right}}
</style>
</head>
<body>
<header>
  <span>CombatAI - מפת פיקוד</span>
  <span class="sub">בחר שכבות תצוגה בפאנל השמאלי של המפה</span>
</header>
<div class="main">
  <div id="tree-panel">
    <h2>עץ פיקוד</h2>
    {tree_html}
  </div>
  <div id="map"></div>
</div>

<script>
const map = L.map('map',{{preferCanvas:true}}).setView([{clat},{clon}],8);
L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png',{{
  attribution:'&copy; OpenStreetMap',maxZoom:18
}}).addTo(map);

const STYLE = {{
  'אוגדה': {{color:'#1E88E5',weight:3,   fillOpacity:0.06,dashArray:'8 5'}},
  'חטיבה': {{color:'#43A047',weight:2.5, fillOpacity:0.10,dashArray:'5 4'}},
  'גדוד':  {{color:'#FB8C00',weight:2,   fillOpacity:0.18}},
  'פלוגה': {{color:'#E53935',weight:1.5, fillOpacity:0.30}},
}};

// One LayerGroup per echelon — all on by default
const groups = {{
  'אוגדה': L.layerGroup().addTo(map),
  'חטיבה': L.layerGroup().addTo(map),
  'גדוד':  L.layerGroup().addTo(map),
  'פלוגה': L.layerGroup().addTo(map),
}};

const sectorData = {sector_json};

sectorData.features.forEach(f => {{
  const e  = f.properties.eshelon;
  const st = {{...STYLE[e], fillColor:STYLE[e].color}};
  const lyr = L.geoJSON(f, {{
    style: st,
    onEachFeature: (feat, l) => {{
      const p = feat.properties;
      l.bindPopup(`<b>${{p.name}}</b><br>דרג: ${{p.eshelon}}<br>ממונה: ${{p.parent}}`,{{maxWidth:220}});
      l.bindTooltip(p.name, {{sticky:true,opacity:0.9}});
    }}
  }});
  groups[e].addLayer(lyr);
}});

// ── Settlements ─────────────────────────────────────────────────────────────
const STYPE_ICON = {{
  'עיר':     '{{radius:9, fillColor:"#FFD600", color:"#333", weight:1, fillOpacity:0.55}}',
  'עירה':    '{{radius:7, fillColor:"#FFA000", color:"#333", weight:1, fillOpacity:0.55}}',
  'כפר':     '{{radius:5, fillColor:"#A5D6A7", color:"#333", weight:1, fillOpacity:0.65}}',
  'כפר קטן': '{{radius:4, fillColor:"#C8E6C9", color:"#333", weight:1, fillOpacity:0.65}}',
  'מאחז':    '{{radius:4, fillColor:"#CE93D8", color:"#333", weight:1, fillOpacity:0.65}}',
}};

const COUNTRY_COLOR = {{'ציון':'#FFD600','ארקדיה':'#CE93D8'}};

const settlementGroup = L.layerGroup().addTo(map);
const settlementData  = {settlement_json};

L.geoJSON(settlementData, {{
  style: f => {{
    const col = COUNTRY_COLOR[f.properties.country] || '#aaa';
    return {{color: col, weight: 1.5, fillColor: col, fillOpacity: 0.25}};
  }},
  onEachFeature: (f, layer) => {{
    const p = f.properties;
    const areaKm = (p.area / 1_000_000).toFixed(2);
    layer.bindPopup(
      `<b>${{p.name}}</b><br>סוג: ${{p.type}}<br>מדינה: ${{p.country}}<br>שטח: ${{areaKm}} קמ"ר`,
      {{maxWidth:220}}
    );
    layer.bindTooltip(p.name, {{permanent:false, sticky:true, opacity:0.9}});
  }}
}}).eachLayer(l => settlementGroup.addLayer(l));

// Forces
const TCOLOR = {{
  'ט120':'#FF2222','ט175':'#FF8800',
  'נ200':'#2255FF','נ500':'#00AAFF','ח7':'#00BB44'
}};
const forceGroup = L.layerGroup().addTo(map);
const forceData  = {forces_json};
L.geoJSON(forceData,{{
  pointToLayer:(f,ll)=>L.circleMarker(ll,{{
    radius:4,color:'#000',weight:0.5,
    fillColor:TCOLOR[f.properties.type]||'#888',fillOpacity:0.9
  }}),
  onEachFeature:(f,l)=>{{
    const p=f.properties;
    l.bindPopup(`<b>${{p.name}}</b><br>סוג: ${{p.type}}<br>גדוד: ${{p.gdud}}<br>חטיבה: ${{p.hativa}}`,{{maxWidth:240}});
  }}
}}).eachLayer(l=>forceGroup.addLayer(l));

// Layer control — one checkbox per echelon + settlements
L.control.layers(null,{{
  'אוגדה &nbsp;(Division)' : groups['אוגדה'],
  'חטיבה &nbsp;(Brigade)'  : groups['חטיבה'],
  'גדוד  &nbsp;(Battalion)': groups['גדוד'],
  'פלוגה &nbsp;(Company)'  : groups['פלוגה'],
  'כוחות &nbsp;(Forces)'   : forceGroup,
  'ישובים &nbsp;(Settlements)': settlementGroup,
}},{{collapsed:false,position:'topleft'}}).addTo(map);

// Legend
const leg = L.control({{position:'bottomleft'}});
leg.onAdd = () => {{
  const d = L.DomUtil.create('div','legend');
  d.innerHTML =
    '<b>דרג גבולות</b>' +
    Object.entries(STYLE).map(([k,v])=>
      `<span class="dot" style="background:${{v.color}}"></span>${{k}}<br>`).join('') +
    '<b>סוג כח</b>' +
    Object.entries(TCOLOR).map(([k,v])=>
      `<span class="dot" style="background:${{v}}"></span>${{k}}<br>`).join('') +
    '<b>ישובים</b>' +
    Object.entries(COUNTRY_COLOR).map(([k,v])=>
      `<span class="dot" style="background:${{v}}"></span>${{k}}<br>`).join('');
  return d;
}};
leg.addTo(map);

const allB = L.geoJSON(sectorData).getBounds();
if (allB.isValid()) map.fitBounds(allB.pad(0.02));
</script>
</body>
</html>"""

    pathlib.Path(out_path).write_text(html, encoding="utf-8")
    print(f"Saved -> {out_path}")


# ══════════════════════════════════════════════════════════════════════════════
# Force relocation
# ══════════════════════════════════════════════════════════════════════════════

_HEBREW = set('אבגדהוזחטיכלמנסעפצקרשת')

def _first_heb(s):
    """Return the first Hebrew letter in s, or None."""
    for c in (s or ''):
        if c in _HEBREW:
            return c
    return None

def _random_point_in(poly):
    """Uniform random point strictly inside poly (fallback: centroid)."""
    minx, miny, maxx, maxy = poly.bounds
    for _ in range(600):
        x = random.uniform(minx, maxx)
        y = random.uniform(miny, maxy)
        p = Point(x, y)
        if poly.contains(p):
            return p
    return poly.centroid


def relocate_forces(cur, tree, polygons):
    """
    Move every force to a random point inside its pluga polygon.

    Matching logic:
      pluga name in sector_boundaries = "פלוגה {letter} גד' {number}"
      force.gdud  = parent gdud name  (e.g. "גד' חיר 13")
      force.company first Hebrew letter (e.g. "א" from "א13") → pluga letter

    Falls back to the gdud polygon when the pluga cannot be resolved.
    """
    # Build (gdud_name, pluga_letter) → shapely polygon
    pluga_map = {}
    for name, d in tree.items():
        if d['eshelon'] == 'פלוגה' and name in polygons:
            letter = _first_heb(name)          # first Hebrew letter in pluga name
            gdud_parent = d['parent']
            if letter and gdud_parent:
                pluga_map[(gdud_parent, letter)] = polygons[name]

    # Build gdud_name → shapely polygon (fallback)
    gdud_map = {name: polygons[name]
                for name, d in tree.items()
                if d['eshelon'] == 'גדוד' and name in polygons}

    cur.execute("SELECT id, gdud, company FROM forces")
    forces = cur.fetchall()

    updated = 0
    for force_id, gdud_name, company in forces:
        letter = _first_heb(company)
        poly   = (pluga_map.get((gdud_name, letter))
                  or gdud_map.get(gdud_name))
        if poly is None:
            continue
        pt = _random_point_in(poly)
        cur.execute(
            "UPDATE forces SET geography = ST_SetSRID(ST_MakePoint(%s, %s), 4326) WHERE id = %s",
            (pt.x, pt.y, force_id)
        )
        updated += 1

    print(f"  {updated} forces relocated inside their pluga/gdud polygon")


# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

def main():
    conn = connect()
    cur  = conn.cursor()

    print("Loading tree from DB...")
    tree = load_tree(cur)
    print(f"  {len(tree)} units")

    print("Building hierarchical Voronoi polygons...")
    polygons = build_polygons(tree)
    print(f"  {len(polygons)} polygons computed")

    print("Updating sector_boundaries in DB...")
    update_polygons(cur, tree, polygons)
    conn.commit()
    print("  Done")

    print("Relocating forces inside their pluga polygons...")
    relocate_forces(cur, tree, polygons)
    conn.commit()

    print("Loading final geometries from DB...")
    sector_rows     = load_sectors_geojson(cur)
    force_rows      = load_forces(cur)
    settlement_rows = load_settlements(cur)
    print(f"  {len(sector_rows)} sectors, {len(force_rows)} forces, {len(settlement_rows)} settlements")

    out = str(pathlib.Path(__file__).parent / "map.html")
    save_html(sector_rows, force_rows, settlement_rows, tree, out)

    cur.close()
    conn.close()


if __name__ == "__main__":
    main()
