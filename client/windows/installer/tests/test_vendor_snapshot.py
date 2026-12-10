"""Compare sealed broker sources with the separately shipped node sources."""
import hashlib
import json
from pathlib import Path
import unittest


CLIENT = Path(__file__).resolve().parents[3]
INSTALLER = CLIENT / 'windows/installer'
PAIRS = {
    'taskd': ('cli/taskd_app/taskd', 'windows/installer/backend/broker/vendor/taskd'),
    'owned_source_product': ('cli/taskd_app/owned_source_product', 'windows/installer/backend/src/owned_source_product'),
}


def inventory(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*.py')}


def differences():
    result = {}
    for package, (node, broker) in PAIRS.items():
        a, b = inventory(CLIENT / node), inventory(CLIENT / broker)
        for path in sorted(a.keys() | b.keys()):
            if a.get(path) != b.get(path):
                result[f'{package}/{path}'] = {'node': a.get(path), 'broker': b.get(path)}
    return result


class VendorSnapshotTest(unittest.TestCase):
    def test_reviewed_differences(self):
        baseline = json.loads((INSTALLER / 'vendor-differences.json').read_text(encoding='utf8'))
        self.assertEqual(differences(), baseline['files'])
