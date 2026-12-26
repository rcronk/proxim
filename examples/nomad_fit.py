"""batches.csv -> the model's measured inputs. Usage: fit.py batches.csv [fit_up_to_chunks]"""
import csv, sys, collections, statistics as st, json
import numpy as np
R = [r for r in csv.DictReader(open(sys.argv[1])) if r["embedded"] and r["extracted"]]
R.sort(key=lambda r: float(r["embedded"]))
limit = float(sys.argv[2]) if len(sys.argv) > 2 else 1e18
t0 = min(float(r["start"]) for r in R)
cum = 0; pts = []; ext = []
for r in R:
    c = int(r["emb_chunks"] or 0)
    emb = float(r["embedded"]) - float(r["extracted"])
    if c > 0: pts.append((cum, emb, c))
    ext.append((cum, float(r["extracted"]) - float(r["start"])))
    cum += c
# time per chunk (job time, two jobs taking turns) against the amount stored: flat, then a line past a knee
B = 100_000; xs = []; ys = []
for lo in range(0, int(min(cum, limit)), B):
    b = [p for p in pts if lo <= p[0] < lo + B]
    if len(b) > 30: xs.append(lo + B / 2); ys.append(sum(p[1] for p in b) / sum(p[2] for p in b))
xs, ys = np.array(xs), np.array(ys)
best = None
for knee in np.arange(0, xs.max(), 50_000):
    flat = ys[xs <= knee].mean() if (xs <= knee).any() else ys[0]
    over = np.maximum(0, xs - knee)
    slope = float((over * (ys - flat)).sum() / (over ** 2).sum()) if over.any() else 0
    err = float(((flat + slope * over - ys) ** 2).sum())
    if best is None or err < best[0]: best = (err, knee, flat, slope)
_, knee, flat, slope = best
print(f"job s/chunk = {flat:.3f} up to {knee/1e6:.2f}M stored, then + {slope*1e6:.3f} per million more  (rms {np.sqrt(best[0]/len(xs)):.3f}, {len(xs)} bins)")
for x, y in zip(xs, ys): print(f"   {x/1e6:5.2f}M  measured {y:.3f}  fit {flat + slope*max(0, x-knee):.3f}")
ex = [(lo, st.mean(e[1] for e in ext if lo <= e[0] < lo + 200_000)) for lo in range(0, cum, 200_000)]
print("extract mean s by stored:", " ".join(f"{lo/1e6:.1f}M:{m:.1f}" for lo, m in ex))
by = collections.defaultdict(list)
for r in R: by[r["file"]].append(r)
files = []
for f, rs in by.items():
    n = len(rs); ch = sum(int(r["emb_chunks"] or 0) for r in rs)
    tot = st.mode(int(r["total_articles"]) for r in rs if r["total_articles"])
    first = min(float(r["start"]) for r in rs) - t0
    last_off = max(int(r["offset"]) for r in rs)
    fin = any(r["more"] == "false" for r in rs)
    files.append(dict(file=f, batches=n, chunks_per_batch=round(ch / n, 1), entries=tot, at=round(first), reached=last_off + 50, finished=fin))
for f in sorted(files, key=lambda f: -f["batches"])[:14]: print(f)
json.dump(dict(flat=flat, knee=float(knee), slope=slope, files=files, total_chunks=cum, span=max(float(r["embedded"]) for r in R) - t0), open("data/fit.json", "w"), indent=1)
