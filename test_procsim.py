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

        gen = procsim.Generator(1.0, 0.3)
        load = procsim.LoadBalancer()
        p1 = procsim.Processor()
        p2 = procsim.Processor()

        gen.add_output(load)
        load.add_output(p1)
        load.add_output(p2)

        sim.add(gen)
        sim.add(load)
        sim.add(p1)
        sim.add(p2)

        sim.run(10)


if __name__ == '__main__':
    unittest.main()
