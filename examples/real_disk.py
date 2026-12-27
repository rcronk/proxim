#!/usr/bin/env python3
"""A real disk standing in for a modelled one (hardware in the loop).

Each simulated request becomes one real operation on a test file: a `read` item is a direct
(uncached) read of the item's size at a random place, a `write` item writes that much there and
waits until the disk says it is safely stored. The time the disk really took is the service time.

The test file is made once (PROXIM_DISK_MB, default 256) in the directory PROXIM_DISK_DIR, which
must be given: this script writes nowhere else. Writes go over the same file, so it never grows,
and stop after PROXIM_DISK_MAX_WRITE_MB (default 512) for each process, after which writes fail.

As a command it answers one JSON line per request, so one process serves one request at a time:

    PROXIM_DISK_DIR=/somewhere/with/room uv run proxim run model.yaml --duration "20 s" --realtime-factor 1 \
        --swap 'disk={command: [python3, examples/real_disk.py], overlap: true, concurrency: 16}'

`overlap: true` makes the requests side by side in real time (one process for each of the 16
slots), so the disk sees the queue depth the model gives it. From Python, `RealDisk(directory).io`
is the same thing as a callable, without a process in between.
"""
import json
import mmap
import os
import random
import sys
import threading
import time

BLOCK = 4096


class RealDisk:
    def __init__(self, directory: str, megabytes: int = 256, max_write_mb: int = 512, seed: int | None = None):
        if not os.path.isdir(directory):
            raise SystemExit(f"real_disk.py: {directory!r} is not a directory")
        self.path = os.path.join(directory, "proxim_disk_test.bin")
        self.size = megabytes * 1024 * 1024
        if not os.path.exists(self.path) or os.path.getsize(self.path) != self.size:
            self._make()
        self.fd = os.open(self.path, os.O_RDWR | os.O_DIRECT)
        self.rng = random.Random(seed)
        self.written = 0
        self._local = threading.local()
        self.max_write = max_write_mb * 1024 * 1024

    def _make(self) -> None:
        tmp = f"{self.path}.{os.getpid()}"
        chunk = os.urandom(1024 * 1024)
        with open(tmp, "wb") as f:
            for _ in range(self.size // len(chunk)):
                f.write(chunk)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)                 # several processes may start at once: the last one wins

    def _buffer(self, size: int):
        """Memory that starts on a page, as direct I/O wants; one for each size and thread, made once."""
        mine = self._local.__dict__.setdefault("buffers", {})
        if size not in mine:
            mine[size] = mmap.mmap(-1, size)
        return mine[size]

    def io(self, kind: str, size: int) -> dict:
        size = max(BLOCK, (int(size) + BLOCK - 1) // BLOCK * BLOCK)
        offset = self.rng.randrange(0, (self.size - size) // BLOCK + 1) * BLOCK
        buf = self._buffer(size)
        if kind == "write":
            if self.written + size > self.max_write:
                return {"fail": True, "attrs": {"error": "write budget used up"}}
            self.written += size
            start = time.perf_counter()
            os.pwritev(self.fd, [buf], offset)
            os.fdatasync(self.fd)
        else:
            start = time.perf_counter()
            os.preadv(self.fd, [buf], offset)
        took = time.perf_counter() - start
        return {"duration": took, "attrs": {"disk_s": took}}

    def __call__(self, item) -> dict:               # as a Python callable: the Item itself
        return self.io(item.kind, item.size or BLOCK)


def main() -> None:
    directory = os.environ.get("PROXIM_DISK_DIR")
    if not directory:
        sys.exit("real_disk.py: set PROXIM_DISK_DIR to a directory with room for the test file")
    disk = RealDisk(directory, int(os.environ.get("PROXIM_DISK_MB", "256")),
                    int(os.environ.get("PROXIM_DISK_MAX_WRITE_MB", "512")))
    for line in sys.stdin:
        if not line.strip():
            continue
        item = json.loads(line)["item"]
        print(json.dumps(disk.io(item.get("kind") or "read", item.get("size") or BLOCK)), flush=True)


if __name__ == "__main__":
    main()
