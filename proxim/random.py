"""Independent, deterministic random streams (DST-4).

Each named stream is seeded from (seed, crc32(name)) so adding, removing or
reordering components never changes another component's samples. This gives
common random numbers across scenarios for paired comparison.
"""
from __future__ import annotations

import zlib

import numpy as np


class RandomStreams:
    def __init__(self, seed: int = 0):
        self.seed = int(seed)
        self._streams: dict[str, np.random.Generator] = {}

    def stream(self, name: str) -> np.random.Generator:
        gen = self._streams.get(name)
        if gen is None:
            ss = np.random.SeedSequence([self.seed, zlib.crc32(name.encode("utf-8"))])
            gen = np.random.Generator(np.random.PCG64(ss))
            self._streams[name] = gen
        return gen
