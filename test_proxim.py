import unittest
import subprocess
import queue

import proxim

class TestProxim(unittest.TestCase):
    def test_pylint(self):
        self.assertEqual(0, subprocess.call(['pylint', "--output-format=parseable", 'proxim.py']))

    def test_pycodestyle(self):
        self.assertEqual(0, subprocess.call(['pycodestyle', 'proxim.py']))

    def test_simple_process(self):
        sim = proxim.Simulator()

        gen = proxim.Generator(1.0, 0.3)
        load = proxim.LoadBalancer()
        p1 = proxim.Processor()
        p2 = proxim.Processor()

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
