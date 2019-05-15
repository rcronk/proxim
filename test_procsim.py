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
        sim = procsim.Simulator()
        sim.add(procsim.Generator())
        sim.add(procsim.LoadBalancer(generator))
        sim.add(procsim.Processor(load))
        sim.add(procsim.Processor(load))
        sim.run()


if __name__ == '__main__':
    unittest.main()
