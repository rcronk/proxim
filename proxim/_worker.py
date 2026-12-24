"""A worker process for experiment runs: `python -m proxim._worker`.

Reads pickled jobs from standard input and writes pickled results to standard output, each
preceded by its length. The experiment runner starts these in place of forking when the parent
process has threads (a server, a live view), where a forked child can inherit a lock nobody
will release, and where fork does not exist.
"""
from __future__ import annotations

import pickle
import struct
import sys


def main() -> None:
    inp, out = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr                     # anything a run prints must not land in the channel
    from proxim.experiments import _run_one
    while True:
        head = inp.read(8)
        if len(head) < 8:
            return
        try:
            job = pickle.loads(inp.read(struct.unpack("<Q", head)[0]))
            answer = ("ok", _run_one(*job))
        except BaseException as e:              # the parent runs the job again itself and reports the error
            answer = ("error", f"{type(e).__name__}: {e}")
        data = pickle.dumps(answer)
        out.write(struct.pack("<Q", len(data)) + data)
        out.flush()


if __name__ == "__main__":
    main()
