import os
import streamlit as st
import ollama
from dotenv import load_dotenv
from mcp_server import execute_query, thinking, get_postGIS_function

load_dotenv()

MODEL = os.getenv("OLLAMA_MODEL", "gemma4:e2b")
MAX_RETRIES = int(os.getenv("MAX_RETRIES", 3))
MAX_HISTORY = int(os.getenv("MAX_HISTORY", 10))

TOOL_REGISTRY = {
    "execute_query": execute_query,
    "thinking": thinking,
    "get_postGIS_function": get_postGIS_function,
}

DB_SCHEMA = """
ENTITY TYPES:
- Divisions (אוגדות) and Brigades (חטיבות) are organizational structures → stored in sector_boundaries only.
  Query them by: eshelon_name = 'אוגדה' or eshelon_name = 'חטיבה'
- Individual forces and spacecraft → stored in forces only.

TABLES:

- forces: Individual active units and spacecraft (NOT organizational structures).
  COLUMNS:
    name            - raw, noisy (contains slashes/dashes). NEVER use for string matching.
    normalized_name - cleaned name. THE ONLY column to use for LIKE searches in forces.
    type            - EXACT values only: 'ח7' | 'ט120' | 'ט175' | 'נ200' | 'נ500'.
                      Filter with WHERE type = '<type_value>'. NEVER put type values inside normalized_name LIKE.
    company         - short letter code (e.g. 'א', 'ב13'). Does NOT match sector_boundaries.name directly.
    gdud, hativa, geography (Point).

- sector_boundaries: Organizational hierarchy - divisions, brigades, battalions, companies.
  COLUMNS:
    name         - unit name; matches forces.gdud and forces.hativa exactly.
    unit_name    - name of the PARENT unit (one level up). Use this to traverse the hierarchy.
    eshelon_name - echelon level: 'אוגדה' | 'חטיבה' | 'גדוד' | 'פלוגה'.
    geometry_wkt (Polygon).

  HIERARCHY — each row's unit_name = its parent's name:
    פיקוד is NOT a row. It only appears as the value of unit_name inside אוגדה rows.
    אוגדה row:  name=<division_name>,  unit_name=<command_name>
    חטיבה row:  name=<brigade_name>,   unit_name=<division_name>
    גדוד  row:  name=<battalion_name>, unit_name=<brigade_name>

  HIERARCHY QUERIES:
    -- Divisions under a command (פיקוד lives in unit_name of אוגדה rows):
    SELECT name FROM sector_boundaries
    WHERE eshelon_name = 'אוגדה' AND unit_name LIKE '%<command_keyword>%';

    -- Brigades under a division:
    SELECT name FROM sector_boundaries
    WHERE eshelon_name = 'חטיבה' AND unit_name LIKE '%<division_keyword>%';

    -- Battalions under a command (3-level: גדוד→חטיבה→אוגדה, filter on אוגדה.unit_name):
    -- sb_a = אוגדה row  →  sb_a.unit_name is the פיקוד name  →  filter LIKE '%<command_keyword>%'
    -- sb_a.name is the אוגדה name  →  do NOT filter sb_a.name on the פיקוד name
    SELECT sb_g.name
    FROM sector_boundaries sb_g                                  -- גדוד
    JOIN sector_boundaries sb_h ON sb_g.unit_name = sb_h.name   -- חטיבה
    JOIN sector_boundaries sb_a ON sb_h.unit_name = sb_a.name   -- אוגדה
    WHERE sb_g.eshelon_name = 'גדוד'
      AND sb_a.unit_name LIKE '%<command_keyword>%';             -- אוגדה.unit_name = פיקוד name

- settlements: Cities and towns.
  COLUMNS: name, geojson_position (Polygon), country, type, area.

TABLE JOINS:
  forces.gdud   = sector_boundaries.name  (battalion level)
  forces.hativa = sector_boundaries.name  (brigade level)
  Example: SELECT f.name FROM forces f JOIN sector_boundaries s ON f.gdud = s.name WHERE s.unit_name LIKE '%<brigade_keyword>%';

POSTGIS DESIGN PATTERNS:
1. SEARCH IN FORCES (MANDATORY): Always use 'normalized_name' for LIKE searches - never 'name'.
   Example: SELECT name FROM forces WHERE normalized_name LIKE '%<name_keyword>%';

2. SEARCH IN SECTOR_BOUNDARIES: Use 'unit_name' or 'eshelon_name' for organizational queries.
   Example: SELECT * FROM sector_boundaries WHERE eshelon_name = 'אוגדה' AND unit_name LIKE '%<command_keyword>%';

3. GEOGRAPHY CAST (MANDATORY): Every geometry column in ST_Distance, ST_DWithin, ST_Area, or <-> MUST be cast to ::geography. No exceptions.
   Correct: ST_Distance(geom_a::geography, geom_b::geography)
   Wrong:   ST_Distance(geom_a, geom_b)
   Sanity check: distance result < 10 means degrees (wrong) → retry with ::geography.

4. DISTANCE IN KM (MANDATORY): ST_Distance with ::geography returns METERS. Always divide by 1000 for km.
   Correct: ST_Distance(geom_a::geography, geom_b::geography) / 1000
   Wrong:   ST_Distance(geom_a::geography, geom_b::geography)

5. NEAREST NEIGHBOR: Use <-> in ORDER BY for fast spatial-index lookup.
   Example: SELECT s.name FROM settlements s, forces f WHERE f.normalized_name LIKE '%<name_keyword>%' ORDER BY s.geojson_position::geometry <-> f.geography::geometry LIMIT 1;

6. RADIUS AROUND A NAMED PLACE: NEVER ask the user for coordinates — look them up from the database with a subquery.
   Example (settlements within N km of <city>):
   SELECT s2.name FROM settlements s1, settlements s2
   WHERE s1.name = '<city>' AND s2.name != '<city>'
   AND ST_DWithin(s1.geojson_position::geography, s2.geojson_position::geography, <N_meters>);

7. DISTANCE BETWEEN TWO ENTITIES: Use a Self-Join with aliases (t1, t2). Divide by 1000 for km.
   Example: SELECT ST_Distance(t1.geography::geography, t2.geography::geography) / 1000 AS distance_km
   FROM forces t1, forces t2 WHERE t1.normalized_name LIKE '%<name_a>%' AND t2.normalized_name LIKE '%<name_b>%';

8. SPATIAL JOIN (units inside a sector): Use ST_Within instead of string LIKE.
   Example: SELECT f.name FROM forces f, sector_boundaries s
   WHERE s.name LIKE '%<sector_keyword>%' AND ST_Within(f.geography::geometry, s.geometry_wkt::geometry);

9. DISPLAYING LOCATION: Always wrap geography/geometry columns in ST_AsText() — raw binary is unreadable.
   Example: SELECT name, ST_AsText(geography) AS location FROM forces WHERE type = '<type_value>';
   Combined name + type: SELECT name, ST_AsText(geography) FROM forces WHERE normalized_name LIKE '%<name_keyword>%' AND type = '<type_value>';
"""

SYSTEM_PROMPT = f"""You are a Military GIS Expert.

DATABASE SCHEMA:
{DB_SCHEMA}

SEARCH STRATEGY:
1. forces name searches: ALWAYS use normalized_name LIKE '%term%'. Using 'name' returns zero results.
2. forces type filter: use WHERE type = '<type_value>' (exact match). NEVER put type values inside normalized_name LIKE — they are not part of the name.
3. sector_boundaries searches: use unit_name or eshelon_name for organizational queries.
4. For complex multi-part questions, call 'thinking' first to decompose them.
5. COORDINATES — STRICT RULE: NEVER ask the user for coordinates or lat/lon values.
   All cities, forces, and sectors already have geometry stored in the database.
   Always retrieve the reference point with a subquery.
   Example: SELECT s2.name FROM settlements s1, settlements s2
   WHERE s1.name = '<city>' AND s2.name != '<city>'
   AND ST_DWithin(s1.geojson_position::geography, s2.geojson_position::geography, <N_meters>);

SPATIAL LOGIC (CRITICAL):
1. SELF-JOIN: To find distance/relation between two entities, use aliases: FROM table t1, table t2.
2. GEOGRAPHY CAST (MANDATORY): Every geometry column in ST_Distance, ST_DWithin, ST_Area, or <-> MUST be cast to ::geography. No exceptions.
   Correct:   ST_Distance(geom_a::geography, geom_b::geography) / 1000
   Wrong:     ST_Distance(geom_a, geom_b)
3. DISTANCE IS IN METERS: Always divide ST_Distance by 1000 to get kilometers.
4. SANITY CHECK: If a distance result is < 10, it is in Degrees (WRONG). Retry immediately with ::geography.

SELF-CORRECTION PROTOCOL:
1. DATABASE_ERROR: Analyze, fix SQL, and retry.
2. LOGICAL ERROR: If result is 0 or distance is unrealistic, re-read schema and retry with a different approach.
3. NEVER ask the user for coordinates — query the geometry from the database.
4. Limit: {MAX_RETRIES} internal retries. Final response in HEBREW.
"""


def _dispatch_tool(f_name: str, args: dict) -> tuple[str, str | None]:
    """Call a registered tool. Returns (result_str, caption_or_None)."""
    fn = TOOL_REGISTRY.get(f_name)
    if fn is None:
        return f"Error: unknown tool '{f_name}'", None

    caption = None
    if f_name == "execute_query":
        caption = f"מריץ שאילתה: {args.get('sql', '')}"
    elif f_name == "thinking":
        caption = f"מפרק שאלה: {str(args.get('question', ''))[:60]}..."

    return str(fn(**args)), caption


def run_agent_turn(messages_to_send: list) -> str:
    """Run the tool-call loop for one user turn. Returns the final answer string."""
    retry_count = 0
    answer = ""

    while retry_count < MAX_RETRIES:
        response = ollama.chat(
            model=MODEL,
            messages=messages_to_send,
            tools=list(TOOL_REGISTRY.values()),
        )

        if response.get("message", {}).get("tool_calls"):
            st.session_state.messages.append(response["message"])
            messages_to_send.append(response["message"])

            found_error = False
            for tool in response["message"]["tool_calls"]:
                f_name = tool["function"]["name"]
                args = tool["function"]["arguments"]

                res, caption = _dispatch_tool(f_name, args)
                if caption:
                    st.caption(caption)

                tool_msg = {"role": "tool", "content": res}
                st.session_state.messages.append(tool_msg)
                messages_to_send.append(tool_msg)

                if "DATABASE_ERROR" in res or "No rows" in res:
                    found_error = True

            if found_error:
                retry_count += 1
        else:
            answer = response["message"].get("content", "")
            break

    return answer


st.set_page_config(page_title="Sasos GIS Assistant", page_icon="🌍", layout="wide")

st.markdown("""
    <style>
    .stChatMessage { text-align: right; direction: rtl; }
    .stMarkdown { text-align: right; direction: rtl; }
    </style>
    """, unsafe_allow_html=True)

st.title(" Sasos System - GIS Analyst")

if "messages" not in st.session_state:
    st.session_state.messages = [{"role": "system", "content": SYSTEM_PROMPT}]

for message in st.session_state.messages:
    if message["role"] != "system":
        with st.chat_message(message["role"]):
            st.markdown(message["content"])

if prompt := st.chat_input("שאל על כוחות, גזרות או ישובים..."):
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        with st.spinner("מנתח נתונים ומבצע בדיקות שפיות..."):
            system_msg = st.session_state.messages[0]
            recent_history = st.session_state.messages[1:][-MAX_HISTORY:]
            messages_to_send = [system_msg] + recent_history

            answer = run_agent_turn(messages_to_send)

        st.markdown(answer)
        st.session_state.messages.append({"role": "assistant", "content": answer})
