import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('server', Path(__file__).with_name('aift-server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class ServerTests(unittest.TestCase):
    def call(self, args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = server.main(args)
        return code, json.loads(output.getvalue())

    def test_healthy(self):
        with patch.object(server, 'probe', side_effect=[{'ok': True, 'commit': server.DASHBOARD_SHA}, {'service': 'aift-automation', 'status': {'paused': True}}]):
            code, data = self.call(['status'])
        self.assertEqual(code, 0)
        self.assertTrue(data['worker']['queue_paused'])
        self.assertFalse(data['inference_verified'])

    def test_wrong_dashboard_commit(self):
        with patch.object(server, 'probe', side_effect=[{'ok': True, 'commit': 'wrong'}, None]):
            code, data = self.call(['status'])
        self.assertEqual(code, 1)
        self.assertFalse(data['dashboard']['healthy'])

    def test_unimplemented_is_not_success(self):
        code, data = self.call(['install'])
        self.assertEqual(code, 2)
        self.assertEqual(data['status'], 'NOT_IMPLEMENTED')

    def test_mutation_requires_explicit_confirmation(self):
        with patch.object(server, 'dashboard_action') as action, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                server.main(['stop'])
        action.assert_not_called()

    def test_modified_controller_refused(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'home', return_value=Path(tmp)), patch.object(server.subprocess, 'run') as run:
            p = Path(tmp)/'aift-tools/aift-server-control.py'
            p.parent.mkdir()
            p.write_text('print(1)')
            code, data = self.call(['start', '--component', 'dashboard', '--confirm'])
            self.assertEqual(code, 2)
            self.assertEqual(data['status'], 'BLOCKED')
            run.assert_not_called()

    def test_storage(self):
        code, data = self.call(['storage'])
        self.assertEqual(code, 0)
        self.assertGreater(data['total_bytes'], 0)
        self.assertFalse(data['files_deleted'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
