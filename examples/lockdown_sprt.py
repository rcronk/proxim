"""The match at the end of a chess net's generation, as a sequential test played pair by pair.

Checks the formula the model uses against six logged matches, writes the weights of a pair's five
scores for any true gain, and runs examples/lockdown_generation.yaml to say how often a match of a
given length decides, and where a generation's hours go as the corpus grows.

    uv run python examples/lockdown_sprt.py                 # about six minutes
    uv run python examples/lockdown_sprt.py generations     # the hours by stage only
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

from proxim import analysis
from proxim.model import Model

HERE = Path(__file__).parent
SCORES = [0.0, 0.25, 0.5, 0.75, 1.0]            # a pair's score as a share: both lost ... both won
# pairs by score, and the log-likelihood ratio the match's own program printed (generations 8 to 11)
LOGGED = {"generation 8": ([32, 425, 1156, 493, 43], 3.00), "generation 9": ([19, 242, 693, 292, 33], 2.97),
          "generation 10": ([50, 612, 1616, 646, 76], 2.10), "11 seeded v normal": ([49, 578, 1684, 630, 59], 1.52),
          "11 seeded v shipped": ([20, 244, 803, 301, 29], 2.98), "11 normal v shipped": ([45, 559, 1737, 596, 63], 1.63)}
ELO0, ELO1, BOUND = 0.0, 5.0, 2.94


def expected(elo: float) -> float:
    return 1.0 / (1.0 + 10 ** (-elo / 400.0))


def moments(counts) -> tuple[float, float]:
    n = sum(counts)
    mu = sum(x * c for x, c in zip(SCORES, counts)) / n
    return mu, sum((x - mu) ** 2 * c for x, c in zip(SCORES, counts)) / n


POOLED = [sum(c[i] for c, _ in LOGGED.values()) for i in range(5)]
VAR = moments(POOLED)[1]                        # the spread of a pair's score, all six matches together


def llr(counts, var: float | None = None) -> float:
    """The ratio after these pairs: n (s1 - s0) (2 mean - s0 - s1) / (2 variance)."""
    mu, v = moments(counts)
    s0, s1 = expected(ELO0), expected(ELO1)
    return sum(counts) * (s1 - s0) * (2 * mu - s0 - s1) / (2 * (var or v))


def increments() -> list[float]:
    """What one pair of each score adds to the ratio, with the pooled spread."""
    s0, s1 = expected(ELO0), expected(ELO1)
    return [round((s1 - s0) * (2 * x - s0 - s1) / (2 * VAR), 6) for x in SCORES]


def weights(elo: float) -> list[float]:
    """How often each score comes up at a true gain of `elo`: the pooled shape, tilted until its mean is right."""
    target, lo, hi = expected(elo), -20.0, 20.0
    for _ in range(80):
        t = (lo + hi) / 2
        w = [c * math.exp(t * x) for c, x in zip(POOLED, SCORES)]
        if sum(x * v for x, v in zip(SCORES, w)) / sum(w) < target:
            lo = t
        else:
            hi = t
    return [round(v / sum(w), 6) for v in w]


def match_study(elo: float, cap: int, matches: int = 400, seed: int = 1) -> dict:
    """Play `matches` matches at a true gain of `elo`, stopped undecided after `cap` pairs."""
    m = Model.load(HERE / "lockdown_generation.yaml").with_overrides({
        "generations.count": matches, "play_pair.add.llr.weights": weights(elo), "levels.cap": cap,
        "selfplay.delay": 0, "selfplay.add.positions": 0, "merge.delay": 0, "train.delay": 0})
    r = m.run(seed=seed)
    done = {k: r.components[k]["in_count"] for k in ("shipped", "rejected", "not_decided")}
    pairs = r.components["play_pair"]["out_count"] / matches
    return {"elo": elo, "cap": cap, "ship": done["shipped"] / matches, "reject": done["rejected"] / matches,
            "undecided": done["not_decided"] / matches, "pairs": pairs, "minutes": pairs * 1.13 / 60}


def generations(n: int = 6, seed: int = 1) -> list[dict]:
    """Where the hours of each of the next `n` generations go, the corpus growing by 56.8M positions each."""
    out = []
    m = Model.load(HERE / "lockdown_generation.yaml")
    for k in range(n):
        one = m.with_overrides({"generations.count": 1, "levels.positions": 531 + 56.8 * k})
        r = one.run(seed=seed + k)
        stages = {st["stage"]: st["mean_in"] / 3600 for st in analysis.latency_breakdown(r)["generation"]["stages"]}
        out.append({"generation": 12 + k, "positions": 531 + 56.8 * (k + 1), "total": r.end_time / 3600,
                    **{s: stages.get(s, 0.0) for s in ("selfplay", "merge", "train", "play_pair")}})
    return out


def main(argv: list[str]) -> int:
    print("The formula against the six logged matches (pairs, logged, formula):")
    for name, (counts, logged) in LOGGED.items():
        print(f"  {name:22s} {sum(counts):5d}  {logged:5.2f}  {llr(counts):5.2f}")
    print(f"\nA pair adds {increments()} (pooled spread of a pair's score {VAR:.5f})")
    print("\nMatches at a true gain, stopped undecided at a cap (400 matches each):")
    print("  gain  cap(games)  ship  reject  undecided  games  minutes")
    for elo in () if "generations" in argv else (0, 2.5, 5, 7.5, 10):
        for cap in (3000, 6000, 12000):
            s = match_study(elo, cap)
            print(f"  {elo:4.1f}  {2 * cap:10d}  {s['ship']:4.0%}  {s['reject']:6.0%}  {s['undecided']:9.0%}  "
                  f"{2 * s['pairs']:5.0f}  {s['minutes']:7.0f}")
    print("\nThe next generations, hours by stage (match at +5 Elo, 6,000 games at most):")
    print("  gen  positions  self-play  merge  train  match  total")
    for g in generations():
        print(f"  {g['generation']:3d}  {g['positions']:8.0f}M  {g['selfplay']:9.2f}  {g['merge']:5.2f}  {g['train']:5.2f}  "
              f"{g['play_pair']:5.2f}  {g['total']:5.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
