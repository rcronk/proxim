import unittest
import subprocess
import queue

import procsim


class TestProcSim(unittest.TestCase):
    def test_pylint(self):
        self.assertEqual(0, subprocess.call(['pylint',
                                             '--output-format=parseable',
                                             'procsim.py']))

    def test_pycodestyle(self):
        self.assertEqual(0, subprocess.call(['pycodestyle', 'procsim.py']))

    def test_simple_process(self):
        sim = procsim.Simulator()

        duration = 10

        gen = procsim.Generator(1.0, 0.3, duration)
        load = procsim.LoadBalancer(duration)
        p1 = procsim.Processor(duration)
        p2 = procsim.Processor(duration)

        gen.add_output(load)
        load.add_output(p1)
        load.add_output(p2)

        sim.add(gen)
        sim.add(load)
        sim.add(p1)
        sim.add(p2)

        sim.run()


if __name__ == '__main__':
    unittest.main()
