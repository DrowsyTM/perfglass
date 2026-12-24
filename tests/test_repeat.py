import os
from pathlib import Path
import tempfile
import unittest

from mcp import Client

from perfglass.history import History
from perfglass.recording import Recording
from perfglass.server import create_server


def baseline():
    return {'id': 'a' * 32, 'seconds': 20, 'interval_ms': 500, 'target': {'name': 'renderer.exe', 'pid': 123},
            'scenario': 'warm flythrough', 'variant': 'old', 'end_reason': 'duration', 'samples': 40,
            'frames': {'mode': 'present'}, 'target_fps': 59.94, 'budget_tolerance_ms': .2,
            'environment': {'devices': True}, 'warnings': []}


class RepeatTests(unittest.TestCase):
    def test_inherit_only_acquisition_parameters_not_build_or_pid(self):
        run = Recording(History(), None, None, 982, None, None, reference=baseline())
        self.assertEqual((run.seconds, run.interval_ms, run.pid, run.frames), (20, 500, 982, 'present'))
        self.assertEqual((run.target_fps, run.tolerance, run.devices), (59.94, .2, True))
        self.assertEqual((run.scenario, run.variant), ('warm flythrough', ''))

    def test_reject_ambiguous_or_incomplete_repeats(self):
        for change in ({'end_reason': 'stopped'}, {'samples': 0}):
            with self.assertRaisesRegex(ValueError, 'completed'):
                Recording(History(), None, None, 321, None, None, reference={**baseline(), **change})
        for settings in ({'seconds': 60}, {'frames': 'display'}, {'interval_ms': 1000}, {'devices': False},
                         {'scenario': 'cold'}, {'target_fps': 60}, {'budget_tolerance_ms': 1}):
            values = {'seconds': None, 'interval_ms': None, 'pid': 321, 'frames': None, 'scenario': None}
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, 'inherit'):
                Recording(History(), reference=baseline(), **{**values, **settings})
        with self.assertRaisesRegex(ValueError, 'pid'):
            Recording(History(), None, None, None, None, None, reference=baseline())
        with self.assertRaisesRegex(ValueError, 'pid'):
            Recording(History(), None, None, 321, None, None, reference={**baseline(), 'target': None, 'frames': None})


class ClientRepeatTests(unittest.IsolatedAsyncioTestCase):
    async def test_changed_environment_or_executable_stops_before_capture(self):
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder))
            run = Recording(history, 6, 500, os.getpid(), None, 'capture')
            run.stop.set()
            template = run.run()
            template.update(end_reason='duration', samples=12)
            for i, (key, value, expected) in enumerate([('target', {'name': 'wrong.exe'}, 'executable'),
                    ('environment', {**template['environment'], 'power_plan': 'different'}, 'power_plan'),
                    ('environment', {**template['environment'], 'nvidia_driver': 'different'}, 'nvidia_driver'),
                    ('environment', {**template['environment'], 'obsolete_device': 5}, 'obsolete_device')]):
                ref_id = str(i) * 32
                history.save({**template, 'id': ref_id, key: value}, [])
                async with Client(create_server(history)) as client:
                    reply = await client.call_tool('start_recording', {'repeat_from': ref_id, 'pid': os.getpid()})
                    self.assertTrue(reply.is_error, reply)
                    self.assertIn(expected, str(reply.content[0]))
            self.assertEqual(len(history.recent(10)['recordings']), 5)
