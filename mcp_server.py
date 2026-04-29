import os
import ollama
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
import pg8000.dbapi as pg8000

load_dotenv()

mcp = FastMCP("Sasos_Military_GIS")

DB_PARAMS = {
    "host": os.getenv("PGHOST"),
    "database": os.getenv("PGDATABASE"),
    "user": os.getenv("PGUSER"),
    "password": os.getenv("PGPASSWORD"),
    "port": int(os.getenv("PGPORT")),
}

OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma4:e2b")
QUERY_ROW_LIMIT = int(os.getenv("QUERY_ROW_LIMIT", 50))
FORBIDDEN_KEYWORDS = ["DROP", "DELETE", "UPDATE", "INSERT", "TRUNCATE"]

POSTGIS_DOCS = {
    "distance": """\
ST_Distance(geomA::geography, geomB::geography)
  מחזיר מרחק במטרים. חלק ב-1000 לקילומטרים.
  דוגמה: SELECT ST_Distance(t1.geography::geography, t2.geography::geography) / 1000
          FROM forces t1, forces t2
          WHERE t1.normalized_name LIKE '%<name_a>%' AND t2.normalized_name LIKE '%<name_b>%';""",

    "nearest": """\
<-> operator  (K-Nearest Neighbor - מנצל אינדקס מרחבי)
  מחזיר את הגיאומטריה הקרובה ביותר.
  דוגמה: SELECT s.name FROM settlements s, forces f
          WHERE f.normalized_name LIKE '%<name_keyword>%'
          ORDER BY s.geojson_position::geometry <-> f.geography::geometry LIMIT 1;""",

    "within": """\
ST_Within(geomA, geomB)
  מחזיר TRUE אם geomA נמצא לחלוטין בתוך geomB.
  דוגמה: SELECT name FROM forces
          WHERE ST_Within(geography::geometry,
            (SELECT geometry_wkt::geometry FROM sector_boundaries WHERE name LIKE '%<sector_keyword>%'));

ST_DWithin(geomA::geography, geomB::geography, distance_meters)
  מחזיר TRUE אם המרחק קטן מ-distance_meters.
  דוגמה: SELECT s2.name FROM settlements s1, settlements s2
          WHERE s1.name = '<city>' AND ST_DWithin(s1.geojson_position::geography, s2.geojson_position::geography, <N_meters>);""",

    "contains": """\
ST_Contains(geomA, geomB)
  מחזיר TRUE אם geomA מכיל לחלוטין את geomB.
  דוגמה: SELECT name FROM sector_boundaries
          WHERE ST_Contains(geometry_wkt::geometry,
            (SELECT geography::geometry FROM forces WHERE normalized_name LIKE '%<name_keyword>%'));""",

    "intersects": """\
ST_Intersects(geomA, geomB)
  מחזיר TRUE אם שתי הגיאומטריות חולקות שטח משותף.
  דוגמה: SELECT s.name FROM settlements s, sector_boundaries b
          WHERE ST_Intersects(s.geojson_position::geometry, b.geometry_wkt::geometry)
            AND b.name LIKE '%<sector_keyword>%';""",

    "centroid": """\
ST_Centroid(geom)
  מחזיר את מרכז הכובד של פוליגון.
  דוגמה: SELECT name, ST_AsText(ST_Centroid(geojson_position::geometry)) AS center
          FROM settlements;""",

    "astext": """\
ST_AsText(geom)
  ממיר גיאומטריה למחרוזת WKT קריאה.
  דוגמה: SELECT name, ST_AsText(geography::geometry) AS location FROM forces;""",

    "geomfromtext": """\
ST_GeomFromText(wkt_string)
  ממיר מחרוזת WKT לגיאומטריה.
  דוגמה: SELECT ST_GeomFromText(geometry_wkt) FROM sector_boundaries WHERE name LIKE '%<sector_keyword>%';""",
}

POSTGIS_KEYWORD_MAP = {
    "distance":     ["distance", "מרחק", "far", "close", "רחוק", "קרוב", "km", "ק\"מ", "meter", "מטר"],
    "nearest":      ["nearest", "closest", "הקרוב", "קרוב ביותר", "neighbor", "השכן"],
    "within":       ["within", "inside", "בתוך", "dwithin", "radius", "רדיוס", "טווח"],
    "contains":     ["contains", "contain", "מכיל", "כולל"],
    "intersects":   ["intersects", "overlap", "חותך", "חפיפה"],
    "area":         ["area", "שטח", "size", "גודל"],
    "centroid":     ["centroid", "center", "מרכז"],
    "astext":       ["astext", "as text", "להציג", "קריא", "location", "מיקום"],
    "geomfromtext": ["wkt", "geomfromtext", "well-known", "polygon text"],
}


def _connect():
    return pg8000.connect(**DB_PARAMS)


def _rows_from_cursor(cur):
    if not cur.description:
        return []
    columns = [desc[0] for desc in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


@mcp.tool()
def execute_query(sql: str) -> str:
    """Executes a SELECT SQL/PostGIS query on the database.
    Forbidden operations (DROP, DELETE, UPDATE, INSERT, TRUNCATE) are blocked.
    Results are automatically capped at QUERY_ROW_LIMIT rows."""
    if any(k in sql.upper() for k in FORBIDDEN_KEYWORDS):
        return "שגיאה: רק פקודות SELECT מותרות."

    if "LIMIT" not in sql.upper():
        sql = sql.rstrip().rstrip(";") + f" LIMIT {QUERY_ROW_LIMIT}"

    conn = None
    try:
        conn = _connect()
        cur = conn.cursor()
        cur.execute(sql)
        results = _rows_from_cursor(cur)
        conn.commit()
        if not results:
            return "לא נמצאו תוצאות. אם מחפשים לפי שם, נסה עם LIKE '%שם%'."
        return str(results)
    except Exception as e:
        return f"DATABASE_ERROR: {str(e)}"
    finally:
        if conn:
            conn.close()


@mcp.tool()
def send_message_to_user(message: str) -> dict:
    """Sends the final Hebrew response to the user and signals the end of the reasoning loop.
    Always call this tool last, once you have a complete answer."""
    return {"final_answer": message, "done": True}


@mcp.tool()
def thinking(question: str) -> str:
    """Decomposes a complex multi-part question into a numbered list of atomic sub-questions,
    each answerable by a single SQL/PostGIS query. Use this before writing complex queries
    that require JOINs or multi-step spatial reasoning."""
    try:
        response = ollama.chat(
            model=OLLAMA_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a GIS query planner. Break the given complex question into a numbered list of "
                        "simple, atomic sub-questions where each can be answered by a single PostGIS SQL query. "
                        "Output ONLY the numbered list in Hebrew. No explanations."
                    ),
                },
                {"role": "user", "content": question},
            ],
        )
        return response["message"]["content"]
    except Exception as e:
        return f"1. {question}\n(שגיאה בפירוק: {e})"


@mcp.tool()
def get_postGIS_function(use_case: str) -> str:
    """Returns relevant PostGIS functions with syntax and usage examples based on a described use-case."""
    use_lower = use_case.lower()
    matched = [
        POSTGIS_DOCS[key]
        for key, keywords in POSTGIS_KEYWORD_MAP.items()
        if any(kw in use_lower for kw in keywords)
    ]
    return "\n\n".join(matched) if matched else "\n\n".join(POSTGIS_DOCS.values())


if __name__ == "__main__":
    mcp.run()
