import sys
import csv
import time
import ollama
from mcp_server import execute_query, thinking, get_postGIS_function

sys.stdout.reconfigure(encoding='utf-8')

MODELS = ["qwen3.5:9b"]
QUESTIONS_FILE = "benchmark_questions.csv"
RESULTS_FILE = "benchmark_results.csv"
TIMEOUT_SECONDS = 120
MAX_TOOL_ROUNDS = 10

SYSTEM_PROMPT = """You are a military GIS expert. Respond in Hebrew only.

ENTITY TYPES:
- Divisions (אוגדות) and Brigades (חטיבות) are organizational structures → sector_boundaries only.
- Individual forces and spacecraft → forces only.

TABLES:

- forces: individual active units and spacecraft.
  COLUMNS:
    name            – raw, noisy (slashes/dashes). NEVER use for string matching.
    normalized_name – cleaned name. THE ONLY column for LIKE searches in forces.
    type            – values: 'ח7','ט120','ט175','נ200','נ500'
    company, gdud, hativa, geography (binary PostGIS point — do NOT use ST_GeomFromText on it).

- sector_boundaries: organizational hierarchy (divisions, brigades, battalions, companies).
  COLUMNS:
    name         – unit name; matches forces.gdud / forces.hativa exactly.
    unit_name    – PRIMARY for organizational queries (parent unit name).
    eshelon_name – PRIMARY for echelon filtering: 'אוגדה'|'חטיבה'|'גדוד'|'פלוגה'
    geometry_wkt – WKT polygon text.
  Hierarchy: פיקוד → אוגדה (unit_name=פיקוד) → חטיבה (unit_name=אוגדה) → גדוד → פלוגה
  USE THIS TABLE to count organizational units, NOT the forces table.

- settlements: cities and towns.
  COLUMNS: name, geojson_position (PostGIS geometry), country ('ציון'|'ארקדיה'), type ('עיר'|'כפר'|'עירה'|'מאחז'|'כפר קטן'), area.

TABLE JOINS:
  forces.gdud    = sector_boundaries.name  (exact match, battalion level)
  forces.hativa  = sector_boundaries.name  (exact match, brigade level)

  WARNING — forces.company is a SHORT LETTER CODE (e.g. 'א', 'ב13').
  It does NOT equal sector_boundaries.name (which looks like 'פלוגה א גד' 106').
  To count/average forces per company use total division:
    SELECT COUNT(*)::float / (SELECT COUNT(*) FROM sector_boundaries WHERE eshelon_name='פלוגה') FROM forces;

STRICT RULES:
1. forces searches: ALWAYS use normalized_name LIKE '%term%'. Using 'name' returns zero results.
2. sector_boundaries name searches: ALWAYS use LIKE — you rarely know the exact full name.
   Example: unit_name LIKE '%צפון%'  not  unit_name = 'פיקוד חלל צפון'
3. All values in SQL are in HEBREW. Never use English for Hebrew values.
4. GEOGRAPHY CAST (MANDATORY): every geometry column in ST_Distance, ST_DWithin, ST_Area, or <-> MUST be cast to ::geography. No exceptions.
   Correct: ST_Distance(a.geojson_position::geography, b.geojson_position::geography)
   Wrong:   ST_Distance(a.geojson_position, b.geojson_position)
5. Sanity check: distance result < 10 means degrees (wrong) → retry with ::geography.
6. Distance in km: divide ST_Distance result by 1000.
7. To display geometry columns use ST_AsText(...).
8. On DATABASE_ERROR: read the error message, fix the SQL, and retry immediately. Never give up after one failure.
9. On empty result ([] or "לא נמצאו תוצאות"): if you used = for a string column, retry immediately with LIKE '%value%'.
10. After collecting all query results, ALWAYS provide a complete Hebrew answer summarizing the findings.

EXAMPLE SQL PATTERNS:
-- Count organizational units (sector_boundaries, NOT forces):
SELECT COUNT(*) FROM sector_boundaries WHERE eshelon_name='גדוד';
SELECT COUNT(*) FROM sector_boundaries WHERE eshelon_name='חטיבה';

-- Search forces by name:
SELECT name FROM forces WHERE normalized_name LIKE '%מלאכי%';

-- Join forces to their battalion sector:
SELECT f.name FROM forces f JOIN sector_boundaries sb ON f.gdud = sb.name WHERE sb.eshelon_name='גדוד';

-- Average forces per company (use total division — company code does not join directly):
SELECT COUNT(*)::float / (SELECT COUNT(*) FROM sector_boundaries WHERE eshelon_name='פלוגה') FROM forces;

-- Average brigades per division:
SELECT AVG(cnt) FROM (
  SELECT unit_name, COUNT(*) AS cnt FROM sector_boundaries WHERE eshelon_name='חטיבה' GROUP BY unit_name
) sub;

-- Distance between two settlements in km:
SELECT ST_Distance(s1.geojson_position::geography, s2.geojson_position::geography) / 1000
FROM settlements s1, settlements s2 WHERE s1.name='ירושלים' AND s2.name='באר שבע';

-- Divisions under a command (unit_name of אוגדה = the command's name):
SELECT name FROM sector_boundaries
WHERE eshelon_name = 'אוגדה' AND unit_name LIKE '%צפון%';

-- Brigades under a division (unit_name of חטיבה = the division's name):
SELECT name FROM sector_boundaries
WHERE eshelon_name = 'חטיבה' AND unit_name LIKE '%אוגדת%';

-- Average brigades per division (CORRECT — group חטיבה rows by their unit_name):
SELECT AVG(cnt) FROM (
  SELECT unit_name, COUNT(*) AS cnt FROM sector_boundaries WHERE eshelon_name='חטיבה' GROUP BY unit_name
) sub;

-- 3-level hierarchy (battalions under a command — join direction: child.unit_name = parent.name):
--   גדוד.unit_name = חטיבה.name  AND  חטיבה.unit_name = אוגדה.name  AND  אוגדה.unit_name LIKE '%דרום%'
SELECT sb_gdud.name
FROM sector_boundaries sb_gdud
JOIN sector_boundaries sb_hativa ON sb_gdud.unit_name = sb_hativa.name
JOIN sector_boundaries sb_ugda   ON sb_hativa.unit_name = sb_ugda.name
WHERE sb_gdud.eshelon_name = 'גדוד'
  AND sb_ugda.unit_name LIKE '%דרום%';
"""

TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'execute_query',
            'description': 'Run a SELECT SQL/PostGIS query on the database. Forbidden: DROP/DELETE/UPDATE/INSERT. Results capped at 50 rows.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'sql': {'type': 'string', 'description': 'The SQL query to run'}
                },
                'required': ['sql'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'thinking',
            'description': 'Decompose a complex multi-part question into atomic sub-questions, each answerable by a single SQL query.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'question': {'type': 'string', 'description': 'The complex question to decompose'}
                },
                'required': ['question'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_postGIS_function',
            'description': 'Return relevant PostGIS functions with syntax and examples for a described use-case.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'use_case': {'type': 'string', 'description': 'Description of the spatial operation needed'}
                },
                'required': ['use_case'],
            },
        },
    },
]

RESULT_FIELDS = [
    'model_name', 'question_id', 'question_he', 'category', 'difficulty',
    'used_tools', 'tools_called', 'sql_queries', 'sql_success', 'sql_errors',
    'tool_call_count', 'final_answer', 'latency_seconds', 'timed_out', 'error_message',
]


def ask_model(model_name: str, q: dict) -> dict:
    """Run one question against one model. Returns a metadata dict, never raises."""
    messages = [
        {'role': 'system', 'content': SYSTEM_PROMPT},
        {'role': 'user', 'content': q['question_he']},
    ]

    tools_called = []
    sql_queries = []
    sql_success = []
    sql_errors = []
    final_answer = ''
    timed_out = False
    error_message = ''

    start = time.time()
    deadline = start + TIMEOUT_SECONDS

    for _ in range(MAX_TOOL_ROUNDS):
        if time.time() > deadline:
            timed_out = True
            break

        try:
            response = ollama.chat(model=model_name, messages=messages, tools=TOOLS)
        except Exception as e:
            error_message = str(e)
            break

        tool_calls = response.get('message', {}).get('tool_calls')

        if not tool_calls:
            final_answer = response['message'].get('content', '').strip()
            break

        messages.append(response['message'])

        for tool in tool_calls:
            fname = tool['function']['name']
            args = tool['function'].get('arguments', {})
            tools_called.append(fname)

            if fname == 'execute_query':
                sql = args.get('sql', '')
                sql_queries.append(sql)
                result = execute_query(sql)
                failed = str(result).startswith('DATABASE_ERROR:') or str(result).startswith('Error:')
                sql_success.append(not failed)
                sql_errors.append(str(result) if failed else '')
                # Inject a retry hint when result is empty and exact string match was used
                if not failed and (result == '[]' or 'לא נמצאו' in str(result)) and ' = ' in sql and 'LIKE' not in sql.upper():
                    result = str(result) + '\nHINT: query returned no rows. You used = for a string column — retry with LIKE \'%value%\' instead.'
            elif fname == 'thinking':
                result = thinking(args.get('question', ''))
            elif fname == 'get_postGIS_function':
                result = get_postGIS_function(args.get('use_case', ''))
            else:
                result = f'Error: unknown tool {fname}'

            messages.append({'role': 'tool', 'content': str(result)})

    else:
        # Exhausted MAX_TOOL_ROUNDS — force a final summary in Hebrew
        if not final_answer and not error_message and not timed_out:
            try:
                messages.append({
                    'role': 'user',
                    'content': 'בהתבסס על כל התוצאות שקיבלת עד כה, ספק תשובה סופית מלאה בעברית לשאלה המקורית.'
                })
                final = ollama.chat(model=model_name, messages=messages)
                final_answer = final['message'].get('content', '').strip()
            except Exception as e:
                error_message = str(e)

    latency = round(time.time() - start, 2)

    return {
        'model_name': model_name,
        'question_id': q['id'],
        'question_he': q['question_he'],
        'category': q['category'],
        'difficulty': q['difficulty'],
        'used_tools': bool(tools_called),
        'tools_called': '|'.join(tools_called),
        'sql_queries': '|'.join(sql_queries),
        'sql_success': '|'.join(str(s) for s in sql_success),
        'sql_errors': '|'.join(sql_errors),
        'tool_call_count': len(tools_called),
        'final_answer': final_answer,
        'latency_seconds': latency,
        'timed_out': timed_out,
        'error_message': error_message,
    }


def load_questions(path: str) -> list:
    with open(path, encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def run_benchmark():
    questions = load_questions(QUESTIONS_FILE)
    rows = []

    for model in MODELS:
        print(f'\n=== Model: {model} ({len(questions)} questions) ===')
        for q in questions:
            print(f"  Q{q['id']:>2}: {q['question_he'][:45]:<45}", end=' ', flush=True)
            result = ask_model(model, q)
            status = 'TIMEOUT' if result['timed_out'] else ('ERROR' if result['error_message'] else 'OK')
            sql_status = f"sql={result['sql_queries'].count('SELECT') if result['sql_queries'] else 0}" \
                         f"({'ok' if 'False' not in result['sql_success'] else 'fail'})" \
                         if result['used_tools'] else 'no-tools'
            print(f"[{result['latency_seconds']}s | tools={result['tool_call_count']} | {sql_status} | {status}]")
            rows.append(result)

    with open(RESULTS_FILE, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=RESULT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    print(f'\nResults saved to {RESULTS_FILE}  ({len(rows)} rows)')


if __name__ == '__main__':
    run_benchmark()
