import contextlib
import io
import json
import runpy
import subprocess
import sys
from pathlib import Path
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

import server


class LookupTest(unittest.TestCase):
    def test_only_not_found_counts_as_absent(self):
        for code in (404, 503):
            error = HTTPError('http://fixture', code, '', {}, None)
            with patch.object(server, 'urlopen', side_effect=error):
                if code == 404:
                    self.assertEqual(server.hub_agent('id'), {})
                else:
                    with self.assertRaises(server.Problem):
                        server.hub_agent('id')
        with patch.object(server, 'urlopen', return_value=io.BytesIO(b'{}')):
            with self.assertRaises(server.Problem):
                server.hub_agent('id')

    def test_helper_preserves_existing_admission_and_labels(self):
        aid = 'b' + 'a' * 58
        helper = str(Path(server.__file__).with_name('hub-helper.py'))
        for entries, outcome in (([{'aid': aid, 'label': 'operator'}], 'existing'), ([], 'added')):
            result = subprocess.CompletedProcess([], 0, json.dumps({'admitted': entries}).encode())
            with patch.object(sys, 'argv', [helper, 'ensure-admitted', aid]), patch('subprocess.run', return_value=result) as run:
                output = io.StringIO()
                with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as stopped:
                    runpy.run_path(helper)
                self.assertEqual(stopped.exception.code, 0)
                self.assertEqual(output.getvalue().strip(), outcome)
                self.assertEqual(run.call_count, 1 if entries else 2)
