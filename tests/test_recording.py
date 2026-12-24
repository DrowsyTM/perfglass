import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from perfglass.history import History
from perfglass.recording import Recording


class RecordingTests(unittest.TestCase):
    def test_stop_during_startup_does_not_save_sub_tick_rates(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = History(Path(tmp))
            run = Recording(history, 10, 500, os.getpid(), None, 'early stop')
            run.stop.set()
            report = run.run()
            self.assertEqual(report['end_reason'], 'stopped')
            self.assertEqual(history.get(run.id)['metrics'], {})
            self.assertEqual(report['samples'], 0)

    def test_default_history_is_independent_of_inherited_appdata(self):
        expected = History().path
        with patch.dict(os.environ, {'LOCALAPPDATA': 'redirected'}):
            self.assertEqual(History().path, expected)

    def test_limit_is_per_completed_run_not_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = History(Path(tmp))
            for i in range(51):
                history.save({'id': str(i), 'started_at': '2026-01-01', 'scenario': 'same', 'target': None,
                              'elapsed_s': 1, 'samples': 1, 'end_reason': 'duration', 'frames': None},
                             [{'values': {'cpu_pct': i}}])
            with self.assertRaises(ValueError):
                history.get('0')
            self.assertEqual(history.get('1', limit=1)['timeline'][0]['values']['cpu_pct'], 1)
            self.assertEqual(history.recent(2)['recordings'][0]['id'], '50')
