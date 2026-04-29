import sys
import re
import csv
import datetime
import numpy as np
from mcp_server import execute_query

sys.stdout.reconfigure(encoding='utf-8')

QUESTIONS_FILE = "benchmark_questions.csv"
RESULTS_FILE = "benchmark_results.csv"
_timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
EVAL_FILE = f"benchmark_evaluation_{_timestamp}.csv"

DETAIL_FIELDS = [
    'model_name', 'question_id', 'question_he', 'category', 'difficulty',
    'expected_answer',
    'used_tools', 'tools_called', 'sql_queries', 'sql_success', 'sql_errors',
    'tool_call_count', 'final_answer', 'latency_seconds', 'timed_out', 'error_message',
    'correct',
]

SUMMARY_FIELDS = [
    'model_name', 'total_questions', 'correct_count', 'accuracy_pct',
    'accuracy_factual', 'accuracy_spatial', 'accuracy_reasoning',
    'accuracy_easy', 'accuracy_medium', 'accuracy_hard',
    'tool_use_rate_pct', 'avg_tool_calls', 'avg_sql_per_question',
    'sql_success_rate_pct', 'timeout_count', 'error_count',
    'avg_latency_seconds', 'p90_latency_seconds',
]


def resolve_expected(q: dict) -> str:
    """Return expected_answer from CSV, or run expected_sql against DB if answer is empty."""
    if q['expected_answer'].strip():
        return q['expected_answer'].strip()
    sql = q.get('expected_sql', '').strip()
    if not sql:
        return ''
    result = execute_query(sql)
    if str(result).startswith('DATABASE_ERROR:') or str(result).startswith('Error:'):
        return ''
    return str(result)


_HEBREW = re.compile(r'[֐-׿]+')
_DB_COL_KEYS = {'name', 'count', 'id', 'type', 'area', 'gdud', 'hativa', 'cnt', 'round', 'avg', 'eshelon_name', 'unit_name'}


def _hebrew_tokens(text: str) -> list:
    return _HEBREW.findall(text)


def is_correct(expected: str, model_answer: str) -> bool:
    if not expected:
        return False
    if not model_answer or model_answer.startswith('ERROR') or model_answer == 'TIMEOUT':
        return False

    exp = expected.strip()
    ans = model_answer.strip()

    # Tier 1: substring match — use word-boundary for short pure-numeric expected
    # to avoid '8' matching inside '288'
    if re.fullmatch(r'\d+', exp):
        if re.search(r'(?<!\d)' + re.escape(exp) + r'(?!\d)', ans):
            return True
    elif exp.lower() in ans.lower():
        return True

    # Tier 2: numeric intersection (non-trivial numbers, length ≥ 2)
    exp_nums = set(re.findall(r'\d+', exp))
    ans_nums = set(re.findall(r'\d+', ans))
    if exp_nums and exp_nums & ans_nums:
        return True

    # Tier 3: comma-separated expected items — 60% must appear in answer
    if ',' in exp:
        items = [i.strip() for i in exp.split(',')]
        hits = sum(1 for item in items if item.lower() in ans.lower())
        if len(items) > 0 and hits / len(items) >= 0.6:
            return True

    # Tier 4: extract Hebrew values from DB result dict format (e.g. [{'name': 'ירושלים'}])
    # and check if they appear in the model's prose answer
    exp_heb = [w for w in _hebrew_tokens(exp) if w.lower() not in _DB_COL_KEYS]
    if exp_heb:
        ans_text = ans.lower()
        hits = sum(1 for w in exp_heb if w in ans_text)
        threshold = 1 if len(exp_heb) == 1 else max(1, round(len(exp_heb) * 0.6))
        if hits >= threshold:
            return True

    return False


def pct(values: list) -> float:
    return round(sum(values) / len(values) * 100, 1) if values else 0.0


def load_csv(path: str) -> list:
    with open(path, encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def evaluate():
    questions = {q['id']: q for q in load_csv(QUESTIONS_FILE)}
    results = load_csv(RESULTS_FILE)

    # Resolve expected answers (run SQL for empty ones)
    print('Resolving expected answers...')
    for q in questions.values():
        q['_resolved'] = resolve_expected(q)

    # Group results by model
    models = {}
    for row in results:
        models.setdefault(row['model_name'], []).append(row)

    detail_rows = []
    summary_rows = []

    for model_name, model_results in models.items():
        cats = {'factual': [], 'spatial': [], 'reasoning': []}
        diffs = {'easy': [], 'medium': [], 'hard': []}
        all_correct = []
        latencies = []
        tool_use = []
        tool_counts = []
        sql_counts = []
        all_sql_success = []
        timeout_count = 0
        error_count = 0

        for row in model_results:
            q = questions.get(row['question_id'])
            if q is None:
                continue

            expected = q['_resolved']
            correct = is_correct(expected, row['final_answer'])

            detail_rows.append({
                'model_name': model_name,
                'question_id': row['question_id'],
                'question_he': row['question_he'],
                'category': row['category'],
                'difficulty': row['difficulty'],
                'expected_answer': expected,
                'used_tools': row['used_tools'],
                'tools_called': row['tools_called'],
                'sql_queries': row['sql_queries'],
                'sql_success': row['sql_success'],
                'sql_errors': row['sql_errors'],
                'tool_call_count': row['tool_call_count'],
                'final_answer': row['final_answer'],
                'latency_seconds': row['latency_seconds'],
                'timed_out': row['timed_out'],
                'error_message': row['error_message'],
                'correct': 'yes' if correct else 'no',
            })

            all_correct.append(correct)
            cats[row['category']].append(correct)
            diffs[row['difficulty']].append(correct)

            latencies.append(float(row['latency_seconds']))
            used = row['used_tools'] == 'True'
            tool_use.append(used)
            tool_counts.append(int(row['tool_call_count']))

            sqls = [s for s in row['sql_queries'].split('|') if s]
            sql_counts.append(len(sqls))

            for s in row['sql_success'].split('|'):
                if s:
                    all_sql_success.append(s == 'True')

            if row['timed_out'] == 'True':
                timeout_count += 1
            if row['error_message']:
                error_count += 1

        p90 = round(float(np.percentile(latencies, 90)), 2) if latencies else 0.0

        summary_rows.append({
            'model_name': model_name,
            'total_questions': len(all_correct),
            'correct_count': sum(all_correct),
            'accuracy_pct': pct(all_correct),
            'accuracy_factual': pct(cats['factual']),
            'accuracy_spatial': pct(cats['spatial']),
            'accuracy_reasoning': pct(cats['reasoning']),
            'accuracy_easy': pct(diffs['easy']),
            'accuracy_medium': pct(diffs['medium']),
            'accuracy_hard': pct(diffs['hard']),
            'tool_use_rate_pct': pct(tool_use),
            'avg_tool_calls': round(sum(tool_counts) / len(tool_counts), 2) if tool_counts else 0,
            'avg_sql_per_question': round(sum(sql_counts) / len(sql_counts), 2) if sql_counts else 0,
            'sql_success_rate_pct': pct(all_sql_success),
            'timeout_count': timeout_count,
            'error_count': error_count,
            'avg_latency_seconds': round(sum(latencies) / len(latencies), 2) if latencies else 0,
            'p90_latency_seconds': p90,
        })

    with open(EVAL_FILE, 'w', encoding='utf-8-sig', newline='') as f:
        w1 = csv.DictWriter(f, fieldnames=DETAIL_FIELDS)
        w1.writeheader()
        w1.writerows(detail_rows)

        f.write('\n')

        w2 = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        w2.writeheader()
        w2.writerows(summary_rows)

    print(f'\nEvaluation saved to {EVAL_FILE}')
    print()
    for row in summary_rows:
        print(f"Model: {row['model_name']}")
        print(f"  Accuracy:      {row['accuracy_pct']}%  ({row['correct_count']}/{row['total_questions']})")
        print(f"  By category:   factual={row['accuracy_factual']}%  spatial={row['accuracy_spatial']}%  reasoning={row['accuracy_reasoning']}%")
        print(f"  By difficulty: easy={row['accuracy_easy']}%  medium={row['accuracy_medium']}%  hard={row['accuracy_hard']}%")
        print(f"  Tool use:      {row['tool_use_rate_pct']}% of questions  avg_calls={row['avg_tool_calls']}  avg_sql={row['avg_sql_per_question']}")
        print(f"  SQL success:   {row['sql_success_rate_pct']}%")
        print(f"  Latency:       avg={row['avg_latency_seconds']}s  p90={row['p90_latency_seconds']}s")
        print(f"  Failures:      timeouts={row['timeout_count']}  errors={row['error_count']}")
        print()


if __name__ == '__main__':
    evaluate()
