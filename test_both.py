import north, south, unittest
from pathlib import Path

class Test(unittest.TestCase):
    def test_total(self):
        self.assertEqual(north.value + south.value, 3)
        self.assertEqual(Path("label.txt").read_bytes(), b"two\n")
