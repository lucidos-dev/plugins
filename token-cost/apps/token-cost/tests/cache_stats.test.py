"""Cache policy evidence: per-call misses and historical unscored runs."""
import json
from pathlib import Path
import sqlite3
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import cache_stats
import rollup


def capture(seq, read=98_000, wrote=1_800, call=None):
    return {'id': str(seq), 'seq': seq, 'thread': 'thread', 'type': 'ContextCaptured',
            'at': f'2026-10-26T12:00:{seq:02d}Z', 'day': '2026-10-26',
            'model': 'claude-opus-5-5', 'producer': 'claude_code', 'session': 'session',
            'purpose': 'cache_keep_alive', 'api_call_id': call or str(seq),
            'usage': {'input_tokens': 100_000, 'cache_read_tokens': read,
                      'cache_creation_tokens': wrote, 'output_tokens': 1}}


class CachePolicy(unittest.TestCase):
    def test_misses_are_counted_before_aggregation(self):
        doc = cache_stats.build_cache([capture(1), capture(2, 15_000, 85_000), capture(3)])
        rows = cache_stats.call_rows(doc)
        self.assertEqual(sum(r['calls'] for r in rows), 3)
        self.assertEqual(sum(r['missed_pings'] for r in rows), 1)
        self.assertEqual(sum(r['cache_write'] for r in rows), 88_600)
        self.assertEqual(sum(r['out'] for r in rows), 3)

    def test_half_is_held_but_one_token_under_is_missed(self):
        doc = cache_stats.build_cache([capture(1, 50_000, 0), capture(2, 49_999, 0)])
        self.assertEqual(sum(r['missed_pings'] for r in cache_stats.call_rows(doc)), 1)

    def test_identical_usage_on_different_calls_is_not_a_duplicate(self):
        rows = cache_stats.call_rows(cache_stats.build_cache([capture(1), capture(2)]))
        self.assertEqual(sum(r['calls'] for r in rows), 2)

    def test_only_ended_runs_without_context_are_pre_tracking(self):
        for state, context, want in [('ended', None, True), ('ended', 0, False),
                                     ('ended', 100_000, False), ('warming', None, False)]:
            status = {'state': state, 'since': '2026-10-26T11:00:00Z',
                      'at': '2026-10-26T12:01:00Z', 'beats': 1}
            if context is not None:
                status['context_tokens'] = context
            e = {'seq': 10, 'thread': 'thread', 'at': status['at'], 'status': status}
            saving = cache_stats.build_cache([capture(1)], statuses=[e])['savings'][0]
            self.assertEqual(saving['pre_tracking'], want, (state, context))

    def test_export_selects_each_calls_final_frame(self):
        with sqlite3.connect(':memory:') as db:
            db.execute("""CREATE TABLE events(
                sequence INTEGER, thread_id TEXT, event_type TEXT, payload TEXT,
                id TEXT, created TEXT
            )""")
            frames = [
                (15, 'a', 'two', {}),
                (9, 'a', 'one', None),  # A later frame without usage cannot win.
                (8, None, 'one', {}),
                (7, 'a', '', {}),
                (6, 'a', None, {}),
                (5, 'a', '', {}),
                (4, 'a', 'one', {}),
                (3, 'a', None, {}),
                (2, 'b', 'one', {}),
                (1, 'a', 'one', {}),
                (0, None, 'one', {}),
            ]
            db.executemany(
                "INSERT INTO events VALUES (?, ?, 'ContextCaptured', ?, '', '')",
                [(seq, thread, json.dumps({'api_call_id': call, 'usage': usage}))
                 for seq, thread, call, usage in frames],
            )
            db.execute("""INSERT INTO events VALUES
                (10, 'a', 'SessionStarted', '{"api_call_id":"one"}', '', '')
            """)
            db.execute("""INSERT INTO events VALUES
                (11, 'a', 'PromptInjected', '{"origin":{"reason":{"kind":"cache_keep_alive"}}}', '', ''),
                (12, 'a', 'PromptInjected', '{}', '', ''),
                (13, 'a', 'SuccessorThreadSpawned', '{}', '', ''),
                (14, 'a', 'ContextCaptured', '{"usage":{}}', '', '')
            """)
            # Adapt projection syntax for SQLite, leaving the source, filters and order intact.
            sql = (rollup.CACHE_SQL.replace('json_build_array', 'json_array')
                   .replace(rollup.ROW_MODEL, "'model'")
                   .replace(rollup.LOCAL_DAY, 'created')
                   .replace("created AT TIME ZONE 'UTC'", 'created')
                   .replace(rollup.LONG_CUT_MARK, '200000'))
            for cast in ('::text', '::float8', '::bigint'):
                sql = sql.replace(cast, '')
            db.create_function('to_char', 2, lambda value, fmt: value)
            rows = [json.loads(row[0]) for row in db.execute(sql)]
        self.assertEqual([row[2] for row in rows], [2, 3, 4, 5, 6, 7, 8, 10, 11, 13, 14, 15])

    def test_export_avoids_a_membership_subplan_for_final_frames(self):
        self.assertNotRegex(rollup.CACHE_SQL.lower(), r'\bsequence\s+in\s*\(\s*select\b')


if __name__ == '__main__':
    unittest.main()
