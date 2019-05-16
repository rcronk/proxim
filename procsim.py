""" Process Simulator """
import threading
import queue


class Message():
    """
    Messages are passed on queues.  We could have terminate and control
    messages and then user-defined messages.
    """
    pass


class Simulator():
    """
    This is the simulator that orchestrates the simulation.
    """
    def __init__(self):
        """
        set up the simulator.
        """
        self._items = []

    def add(self, item):
        """
        Add an item to the simulation
        """
        self._items += item

    def run(self):
        """
        Run the simulation.
        """
        pass
        # Run each thing on a separate thread.  For how long?  Time speedups?
        # Should the run command on each thing be in the base class?  It would
        # wait for queue input and then process it, then get the next one.  The
        # messages passed could be a class with a terminate type?
        # Should the simulator be a thing too?  Nested simulators?


class Item(threading.Thread):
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

    @property
    def load(self):
        return len(self._output)
        # TODO: Should we be storing input queues instead of output?

    def run(self):
        pass


class Generator(Item):
    """
    these generate outputs that will flow to processors.
    """
    def __init__(self):
        """
        set up the generator.
        """
        super()

    def run(self):
        pass


class Processor(Item):
    """
    These convert inputs into outputs.
    """
    def __init__(self, input):
        """
        Set up the processor.
        """
        super()
        self.input = input

    def run(self):
        pass


class LoadBalancer(Item):
    """
    This directs inputs to a collection of Processors.
    """
    def __init__(self, input):
        """
        Set up the LoadBalancer.
        """
        super()
        self.input = input

    def run(self):
        pass


class Resource(Item):
    """
    We could have various locking resource types.  Like only one at a time
    access, or % slowdown per user of the resource (4 users @ 25% speed each).
    """
    pass

# Could we define the process as a graph with nodes being generators or
# processors and edges being queues?
