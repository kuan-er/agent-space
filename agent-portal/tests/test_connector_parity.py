import unittest
from pathlib import Path


class ConnectorParityTest(unittest.TestCase):
    def test_standalone_download_matches_bundled_connector(self):
        root = Path(__file__).resolve().parents[2]
        standalone = root / 'agent-portal/connector.py'
        bundled = root / 'client/cli/anet_account/companion/connector.py'
        self.assertEqual(standalone.read_text(encoding='utf8'), bundled.read_text(encoding='utf8'))
