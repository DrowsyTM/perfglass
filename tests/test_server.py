import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from mcp import Client

from perfglass.history import History
from perfglass.server import create_server


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejections_do_not_start_recorders_or_break_session(self):
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder))
            async with Client(create_server(history)) as client:
                for args in ({'pdi': os.getpid()}, {'pid': True}, {'frames': 'present'}, {'frames': 'invalid'}, {'seconds': 301},
                             {'interval_ms': 100}, {'pid': 4294967295}, {'target_fps': 60},
                             {'pid': os.getpid(), 'frames': 'present', 'target_fps': True},
                             {'seconds': 310, 'interval_ms': 5000, 'pid': os.getpid(), 'frames': 'display'}):
                    with self.subTest(args=args):
                        response = await client.call_tool('start_recording', args)
                        self.assertTrue(response.is_error, response)
                missing_pid = await client.call_tool('process_usage', {'threads': True})
                self.assertTrue(missing_pid.is_error)
                for ms in (499, 10001):
                    invalid = await client.call_tool('process_usage', {'window_ms': ms})
                    self.assertTrue(invalid.is_error)
                live = await client.call_tool('process_usage', {'pid': os.getpid(), 'threads': True, 'window_ms': 800})
                self.assertGreaterEqual(live.structured_content['window_ms'], 750)
                self.assertGreater(live.structured_content['logical_count'], 0)
                self.assertEqual(live.structured_content['rows'][0]['pid'], os.getpid())
                thread_usage = live.structured_content['thread_usage']
                self.assertEqual(thread_usage['pid'], os.getpid())
                self.assertGreater(thread_usage['valid_threads'], 0)
            self.assertEqual(history.recent(10)['recordings'], [])

    async def test_compare_only_selected_live_processes_in_one_window(self):
        with tempfile.TemporaryDirectory() as folder:
            async with Client(create_server(History(Path(folder)))) as client:
                pids = [os.getpid(), os.getppid()]
                pair = await client.call_tool('process_usage', {'pids': pids, 'sort_by': 'pid'})
                self.assertFalse(pair.is_error, pair)
                rows = pair.structured_content['rows']
                self.assertEqual([row['pid'] for row in rows], sorted(pids))
                self.assertTrue(all(row['cpu_pct'] is not None for row in rows))
                for args in ({'pid': pids[0]}, {'name': 'python'}, {'tree': True}, {'threads': True},
                             {'limit': 1}, {'offset': 1}, {'pids': [pids[0]] * 2},
                             {'pids': [pids[0], True]}, {'pids': [pids[0], 4294967295]}):
                    with self.subTest(args=args):
                        result = await client.call_tool('process_usage', {'pids': pids, **args})
                        self.assertTrue(result.is_error, result)

    async def test_timeline_pages_cover_a_burst_without_losing_the_next_sample(self):
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder))
            run_id = 'c' * 32
            points = [{'elapsed_ms': i * 500, 'values': {'cpu_pct': i}} for i in range(1, 52)]
            history.save({'id': run_id, 'started_at': '2026-01-01', 'scenario': 'spikes', 'target': None,
                          'elapsed_s': 25.5, 'samples': len(points), 'end_reason': 'duration', 'frames': None}, points)
            async with Client(create_server(history)) as client:
                for selector, hint in (({'at_ms': 500}, 'at_ms'), ({'compact': True}, 'compact')):
                    conflict = await client.call_tool('get_recording', {'run_id': run_id, 'offset': 1, **selector})
                    self.assertTrue(conflict.is_error)
                    self.assertIn(hint, conflict.content[0].text)
                args = {'run_id': run_id, 'limit': 40}
                first = (await client.call_tool('get_recording', args)).structured_content
                self.assertEqual(first['timeline'], points[:40])
                tail = (await client.call_tool('get_recording', {**args, 'offset': first['next_offset']})).structured_content
                self.assertEqual(tail['timeline'], points[40:])
                self.assertIsNone(tail['next_offset'])
                excessive = await client.call_tool('get_recording', {**args, 'limit': 51})
                self.assertTrue(excessive.is_error)

    async def test_single_owner_stop_and_durable_results(self):
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder))
            async with Client(create_server(history)) as client:
                started = await client.call_tool('start_recording', {'seconds': 60, 'interval_ms': 500,
                                                                     'pid': os.getpid(), 'variant': 'release',
                                                                     'devices': True})
                self.assertFalse(started.is_error, started)
                key = {'run_id': started.structured_content['id']}
                for invalid in ({**key, 'label': '  '}, {'run_id': '0' * 32, 'label': 'wrong session'}):
                    self.assertTrue((await client.call_tool('mark_recording', invalid)).is_error)
                marked = await client.call_tool('mark_recording', {**key, 'label': 'open file'})
                self.assertFalse(marked.is_error, marked)
                marker = marked.structured_content['marker']
                self.assertEqual(marker['label'], 'open file')
                self.assertGreater(marker['elapsed_ms'], 0)
                live = await client.call_tool('get_recording', key)
                self.assertEqual(live.structured_content['markers'], [marker])
                self.assertGreaterEqual(live.structured_content['elapsed_ms'], marker['elapsed_ms'])
                repeated = await client.call_tool('start_recording', {'seconds': 3})
                self.assertTrue(repeated.is_error)
                wrong = await client.call_tool('stop_recording', {'run_id': '0' * 32})
                self.assertTrue(wrong.is_error)
                async with asyncio.timeout(5):
                    while True:
                        page = await client.call_tool('get_recording', {**key, 'limit': 1})
                        self.assertFalse(page.is_error, page)
                        if page.structured_content['timeline']:
                            break
                        await asyncio.sleep(.1)
                self.assertEqual(page.structured_content['state'], 'recording')
                point = page.structured_content['timeline'][0]
                self.assertGreaterEqual(point['values']['tree_private_mib'], point['values']['target_private_mib'])
                self.assertGreater(point['thread_usage']['valid_threads'], 0)
                self.assertIn('disk', point['devices'])
                self.assertIn('interface', point['devices'])
                self.assertNotEqual((point['background']['private'] or {}).get('pid'), os.getpid())
                result = await client.call_tool('stop_recording', key)
                self.assertFalse(result.is_error, result)
                self.assertEqual(result.structured_content['end_reason'], 'stopped')
                timeline = (await client.call_tool('get_recording', {**key, 'limit': 20})).structured_content['timeline']
                self.assertAlmostEqual(result.structured_content['sample_span_ms'],
                                       timeline[-1]['elapsed_ms'] - timeline[0]['elapsed_ms'], places=4)
                self.assertTrue((await client.call_tool('mark_recording', {**key, 'label': 'late'})).is_error)
                self.assertEqual(result.structured_content['markers'], [marker])
            async with Client(create_server(history)) as next_client:
                summary = await next_client.call_tool('get_recording', key)
                self.assertEqual(summary.structured_content['markers'], [marker])
                overview = await next_client.call_tool('get_recording', {**key, 'compact': True})
                brief = overview.structured_content
                self.assertEqual(brief['markers'], [marker])
                self.assertEqual(brief['logical_count'], started.structured_content['logical_count'])
                self.assertEqual(brief['warnings'], summary.structured_content['warnings'])
                self.assertEqual(brief['metrics']['target_private_mib']['max_at_ms'],
                                 summary.structured_content['metrics']['target_private_mib']['max_at_ms'])
                self.assertGreater(brief['extra_metrics'], 0)
                self.assertIn('system_threads', summary.structured_content['metrics'])
                self.assertGreaterEqual(summary.structured_content['metrics']['tree_threads']['max'],
                                        summary.structured_content['metrics']['target_threads']['max'])
                invalid = await next_client.call_tool('get_recording', {**key, 'limit': 1, 'compact': True})
                self.assertTrue(invalid.is_error)
                saved = await next_client.call_tool('get_recording', {**key, 'limit': 1})
                self.assertGreater(saved.structured_content['timeline'][0]['values']['target_rss_mib'], 0)
                jump = await next_client.call_tool('get_recording', {**key, 'at_ms': point['elapsed_ms']})
                self.assertEqual(jump.structured_content['timeline'][0], point)
                self.assertEqual(result.structured_content['variant'], 'release')
                phase = await next_client.call_tool('inspect_window', {**key, 'start_ms': 0,
                    'end_ms': point['elapsed_ms'], 'metrics': ['target_rss_mib']})
                self.assertFalse(phase.is_error, phase)
                metrics = phase.structured_content['window']['metrics']
                self.assertEqual(list(metrics), ['target_rss_mib'])
                self.assertEqual(metrics['target_rss_mib']['mean'], point['values']['target_rss_mib'])
                invalid = await next_client.call_tool('inspect_window', {**key, 'start_ms': 0, 'end_ms': 1, 'bogus': 0})
                self.assertTrue(invalid.is_error)
                absent = await next_client.call_tool('frame_intervals', key)
                self.assertTrue(absent.is_error)

    async def test_disconnect_finishes_bounded_capture_without_waiting_full_duration(self):
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder))
            async with Client(create_server(history)) as client:
                started = await client.call_tool('start_recording', {'seconds': 30})
                self.assertFalse(started.is_error, started)
            saved = history.get(started.structured_content['id'])
            self.assertEqual(saved['end_reason'], 'stopped')
            self.assertLess(saved['elapsed_s'], 5)
