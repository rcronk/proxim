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
        self._items.append(item)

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
        super().__init__()
        self._inputs = []
        self._queues = {}
        self._outputs = []

    @property
    def inputs(self):
        """
        Return this thing's inputs.
        """
        return self._inputs

    @property
    def queues(self):
        """
        Return all of this item's input queues.
        """
        return self._queues

    def get_queue(self, item):
        """
        Return the queue between this item and the item passed in.
        """
        return self._queues[item]

    @property
    def outputs(self):
        """
        Return this thing's outputs.
        """
        return self._outputs

    def add_input(self, input):
        """
        Add an input object for this item.
        """
        if input not in self._inputs:
            self._inputs.append(input)
            self._queues[input] = queue.Queue()
            input.add_output(self)

    def add_output(self, output):
        """
        Add an output object for this item.
        """
        if output not in self._outputs:
            self._outputs.append(output)
            output.add_input(self)

    @property
    def get_total_load(self):
        return sum([len(x) for x in self._queues])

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
        super().__init__()

    def run(self):
        pass


class Processor(Item):
    """
    These convert inputs into outputs.
    """
    def __init__(self):
        """
        Set up the processor.
        """
        super().__init__()

    def run(self):
        pass


class LoadBalancer(Item):
    """
    This directs inputs to a collection of Processors.
    """
    def __init__(self):
        """
        Set up the LoadBalancer.
        """
        super().__init__()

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
