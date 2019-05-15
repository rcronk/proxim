""" Process Simulator """
import queue


class Item():
    """
    Abstract base class for all items in the process simulation.
    """
    def __init__(self):
        """
        Set up all the things.
        """
        self._output = queue.Queue()

    @property
    def output(self):
        """
        Return this thing's output queue.
        """
        return self._output


class Generator(Item):
    """
    These generate outputs that will flow to Processors.
    """
    def __init__(self):
        """
        Set up the generator.
        """
        super()


class Processor():
    """
    These convert inputs into outputs.
    """
    def __init__(self, input):
        """
        Set up the processor.
        """
        super()
        self.input = input


class LoadBalancer():
    """
    This directs inputs to a collection of Processors.
    """
    def __init__(self, input):
        """
        Set up the LoadBalancer.
        """
        super()
        self.input = input

# Could we define the process as a graph with nodes being generators or
# processors and edges being queues?
