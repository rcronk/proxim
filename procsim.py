""" Process Simulator """
import logging
import threading
import queue
import random
import uuid
import time

import numpy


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
        Run the simulation for duration seconds.
        """
        # Run each thing on a separate thread.  For how long?  Time speedups?
        # Should the run command on each thing be in the base class?  It would
        # wait for queue input and then process it, then get the next one.  The
        # messages passed could be a class with a terminate type?
        # Should the simulator be a thing too?  Nested simulators?
        for item in self._items:
            item.start()


class Item(threading.Thread):
    """
    Abstract base class for all items in the process simulation.
    """
    def __init__(self, duration):
        """
        Set up all the things.
        """
        super().__init__()
        self._end_time = time.time() + duration
        self._inputs = []
        self._input_queues = {}
        self._outputs = []
        self._keep_going = True

    @property
    def keep_going(self):
        """
        Return whether or not we should keep running.
        """
        return time.time() > self._end_time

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
        return self._input_queues

    def get_queue(self, item):
        """
        Return the queue between this item and the item passed in.
        """
        return self._input_queues[item]

    @property
    def outputs(self):
        """
        Return this thing's outputs.
        """
        return self._outputs

    def add_input(self, input_item):
        """
        Add an input object for this item.
        """
        if input_item not in self._inputs:
            self._inputs.append(input_item)
            self._input_queues[input_item] = queue.Queue()
            input_item.add_output(self)

    def add_output(self, output):
        """
        Add an output object for this item.
        """
        if output not in self._outputs:
            self._outputs.append(output)
            output.add_input(self)

    @property
    def get_total_load(self):
        """
        Returns the total load for this item - all input queue lengths summed.
        """
        return sum([x.qsize() for x in self._input_queues])

    def run(self):
        pass


class Generator(Item):
    """
    these generate outputs that will flow to processors.
    """
    def __init__(self, mean, stdev, duration):
        """
        Initializes the generator to sleep a normal distribution around mean
        seconds given a stdev.
        """
        super().__init__(duration)
        self.mean = mean
        self.stdev = stdev

    def run(self):
        while self._keep_going:
            output = random.choice(self._outputs)
            message = uuid.uuid4()
            logging.info('Sending message: %s', message)
            output.get_queue(self).put(message)
            delay = numpy.random.normal(loc=self.mean, scale=self.stdev)
            logging.info('Sleeping %f seconds...', delay)
            time.sleep(delay)


class Processor(Item):
    """
    These convert inputs into outputs.
    """
    def __init__(self, duration):
        """
        Initializes the Processor.
        """
        super().__init__(duration)

    def run(self):
        halt = False
        while self.keep_going and not halt:
            input_queue = random.choice(self._input_queues)
            try:
                message = input_queue.get_nowait()
                logging.info('Got message: %s', message)
                if message == 'HALT':
                    self.halt = True
                else:
                    logging.info('Processing message: %s', message)
                    time.sleep(0.1)
                    logging.info('Done processing message: %s', message)
            except queue.Empty:
                pass


class LoadBalancer(Item):
    """
    This directs inputs to a collection of Processors.
    """
    def __init__(self, duration):
        """
        Initializes the LoadBalancer.
        """
        super().__init__(duration)

    def run(self):
        # TODO: Get rid of this duplicated boilerplate code
        halt = False
        while self.keep_going and not halt:
            input_queue = random.choice(self._input_queues)
            try:
                message = input_queue.get_nowait()
                logging.info('Got message: %s', message)
                if message == 'HALT':
                    self.halt = True
                else:
                    output = random.choice(self._outputs)
                    logging.info('Sending message %s to %s', message, output)
                    output.put(message)
            except queue.Empty:
                pass


class Resource(Item):
    """
    We could have various locking resource types.  Like only one at a time
    access, or % slowdown per user of the resource (4 users @ 25% speed each).
    """
    def __init__(self, duration):
        """
        Initializes the Resource.
        """
        super().__init__(duration)
