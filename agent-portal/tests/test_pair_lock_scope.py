import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from server import route_locks


class PairLockScopeTest(unittest.TestCase):
    def test_directory_can_progress_while_pairing_blocks_rotation(self):
        def enter(path, entered):
            with route_locks(path, 'POST'):
                entered.set()
        directory = threading.Event()
        rotation = threading.Event()
        with ThreadPoolExecutor(2) as pool:
            with route_locks('/api/pair/prepare', 'POST'):
                reading = pool.submit(enter, '/api/node/directory', directory)
                writing = pool.submit(enter, '/api/devices/id/pair', rotation)
                reading.result(timeout=2)
                self.assertFalse(rotation.is_set())
            writing.result(timeout=2)
            self.assertTrue(rotation.is_set())
