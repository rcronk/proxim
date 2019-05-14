import unittest
import subprocess

class TestProcSim(unittest.TestCase):
    def test_pylint(self):
        self.assertEqual(0, subprocess.call(['pylint', "--output-format=parseable", 'procsim.py']))

    def test_pycodestyle(self):
        self.assertEqual(0, subprocess.call(['pycodestyle', 'procsim.py']))


if __name__ == '__main__':
    unittest.main()
