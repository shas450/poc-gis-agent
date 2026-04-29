# Sasos — Military GIS Assistant

An AI-powered geospatial assistant for querying military force positions, sector boundaries, and settlements using natural language in Hebrew. Backed by PostgreSQL/PostGIS and a local Ollama LLM.

## Architecture

```
              ┌─────────────────────┐
              │  Streamlit Web UI   │
              │     (app.py)        │
              └────────┬────────────┘
                       │
              ┌─────────▼──────────┐
              │   MCP Tool Server  │
              │   (mcp_server.py)  │
              └─────────┬──────────┘
                        │
         ┌──────────────┼──────────────┐
         │              │              │
    execute_query    thinking    get_postGIS_function
         │
    ┌────▼─────────────────┐
    │  PostgreSQL + PostGIS │
    │  (sasos database)     │
    └──────────────────────┘
```

## Database Schema

Three main tables:

| Table | Description | Key Columns |
|---|---|---|
| `forces` | Individual active units and spacecraft | `normalized_name`, `type`, `company`, `gdud`, `hativa`, `geography` (Point) |
| `sector_boundaries` | Organizational hierarchy (divisions → brigades → battalions → companies) | `name`, `eshelon_name`, `unit_name`, `geometry_wkt` (Polygon) |
| `settlements` | Cities and towns | `name`, `geojson_position`, `country`, `type`, `area` |

**Organizational hierarchy:** Command (`פיקוד`) → Division (`אוגדה`) → Brigade (`חטיבה`) → Battalion (`גדוד`) → Company (`פלוגה`)

**Force types:** `ח7` | `ט120` | `ט175` | `נ200` | `נ500`

## Requirements

- Python 3.12+
- PostgreSQL with PostGIS and `pg_trgm` extensions
- [Ollama](https://ollama.com) running locally with the configured model

### Python dependencies

```bash
pip install streamlit ollama python-dotenv mcp pg8000
```

## Setup

**1. Configure environment**

Copy `.env` and fill in your database credentials:

```env
PGUSER=postgres
PGPASSWORD=postgres
PGHOST=localhost
PGPORT=5432
PGDATABASE=sasos
OLLAMA_MODEL=gemma4:e2b
MAX_RETRIES=3
MAX_HISTORY=10
QUERY_ROW_LIMIT=50
```

**2. Create and seed the database**

```bash
psql -U postgres -c "CREATE DATABASE sasos;"
psql -U postgres -d sasos -f demo_db_creation/schema.sql
python demo_db_creation/seed_db.py
```

**3. Pull the Ollama model**

```bash
ollama pull gemma4:e2b
```

## Usage

### Web UI (Streamlit)

```bash
streamlit run app.py
```

Opens a Hebrew-language chat interface at `http://localhost:8501`. Ask questions about forces, sectors, or settlements and the agent will generate and execute PostGIS queries automatically.

### MCP Server (standalone)

```bash
python mcp_server.py
```

Exposes the tool server for use by other MCP-compatible clients.

## Available Tools

| Tool | Description |
|---|---|
| `execute_query(sql)` | Run a read-only SELECT/PostGIS query. Forbidden: DROP/DELETE/UPDATE/INSERT/TRUNCATE. Capped at `QUERY_ROW_LIMIT` rows. |
| `thinking(question)` | Decompose a complex multi-part question into atomic sub-questions before querying. |
| `get_postGIS_function(use_case)` | Return relevant PostGIS functions with syntax and examples for a described spatial operation. |
| `send_message_to_user(message)` | Send the final Hebrew answer to the user. |

## Benchmarking

Evaluate LLM model performance on a set of Hebrew GIS questions:

```bash
# Run benchmark
python benchmark_runner.py

# Evaluate results
python benchmark_evaluate.py
```

Questions are loaded from `benchmark_questions.csv`. Results are saved to `benchmark_results.csv` with per-question metadata: latency, tool usage, SQL success/failure, and the final answer.

## Key Query Patterns

```sql
-- Search forces by name (always use normalized_name, never name)
SELECT name FROM forces WHERE normalized_name LIKE '%מלאכי%';

-- Distance between two forces in km (::geography cast is mandatory)
SELECT ST_Distance(t1.geography::geography, t2.geography::geography) / 1000
FROM forces t1, forces t2
WHERE t1.normalized_name LIKE '%א%' AND t2.normalized_name LIKE '%ב%';

-- Forces within a sector boundary (spatial join)
SELECT f.name FROM forces f, sector_boundaries s
WHERE s.name LIKE '%גזרה%'
  AND ST_Within(f.geography::geometry, s.geometry_wkt::geometry);

-- Divisions under a command
SELECT name FROM sector_boundaries
WHERE eshelon_name = 'אוגדה' AND unit_name LIKE '%צפון%';
```
