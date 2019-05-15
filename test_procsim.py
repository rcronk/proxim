import unittest
import subprocess
import queue

import procsim

class TestProcSim(unittest.TestCase):
    def test_pylint(self):
        self.assertEqual(0, subprocess.call(['pylint', "--output-format=parseable", 'procsim.py']))

    def test_pycodestyle(self):
        self.assertEqual(0, subprocess.call(['pycodestyle', 'procsim.py']))

    def test_simple_process(self):
        generator = procsim.Generator()
        load = procsim.LoadBalancer(generator)
        proc_one = procsim.Processor(load)
        proc_two = procsim.Processor(load)


if __name__ == '__main__':
    unittest.main()
