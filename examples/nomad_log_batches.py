"""admin.log -> batches.csv: one row per embedding batch of a ZIM. Two jobs run at once, and some lines do not name
their file, so: an 'Extracted' line goes to the oldest open job still extracting, a 'Successfully embedded N' line to the
open job that extracted N chunks (else the oldest extracted), and pacing/dispatch lines to the job just embedded.
Usage: batches.py admin.log out.csv"""
import csv, json, re, sys
rows, open_, last_emb = [], [], None
for line in open(sys.argv[1], errors="replace"):
    try: d = json.loads(line)
    except Exception: continue
    t, m = d["time"] / 1000, str(d.get("msg", ""))
    if m.startswith("[EmbedFileJob] Starting embedding process for: "):
        x = re.match(r".*for: (\S+\.zim)(?: \(batch offset: (\d+)\))?", m)
        if not x: continue
        open_ = [j for j in open_ if j["file"] != x.group(1)]      # a job of this file that never reported is given up
        j = {"file": x.group(1), "offset": int(x.group(2) or 0), "start": t, "running": len(open_) + 1}
        rows.append(j); open_.append(j)
    elif m.startswith("[RAG] Extracted "):
        x = re.match(r"\[RAG\] Extracted (\d+) chunks .*totalArticles=(\d+)", m)
        for j in open_:
            if "extracted" not in j:
                j["extracted"] = t; j["chunks"] = int(x.group(1)); j["total_articles"] = int(x.group(2)); break
    elif m.startswith("[RAG] Successfully embedded "):
        x = re.match(r"\[RAG\] Successfully embedded (\d+) total chunks from (\d+)/(\d+) articles \(hasMore: (\w+)\)", m)
        c = [j for j in open_ if "extracted" in j and "embedded" not in j]
        j = next((j for j in c if j["chunks"] == int(x.group(1))), c[0] if c else None)
        if j is None: continue
        j["embedded"] = t; j["emb_chunks"] = int(x.group(1)); j["articles"] = int(x.group(3)); j["more"] = x.group(4)
        last_emb = j
        if x.group(4) == "false": open_.remove(j)
    elif "pacing" in m and last_emb is not None: last_emb["pace_ms"] = int(re.search(r"pacing (\d+)ms", m).group(1))
    elif m.startswith("[EmbedFileJob] Dispatched embedding job for file: ") and "continuation" in m:
        f = re.match(r".*for file: (\S+\.zim)", m).group(1)
        for j in open_:
            if j["file"] == f and "embedded" in j: j["dispatched"] = t; open_.remove(j); break
    elif "falling back" in m or m.startswith("[RAG] Error embedding text"):
        k = "fallbacks" if "falling back" in m else "errors"
        for j in open_:
            if "extracted" in j and "embedded" not in j: j[k] = j.get(k, 0) + 1
cols = ["file", "offset", "start", "running", "extracted", "chunks", "total_articles", "embedded", "emb_chunks", "articles", "more", "pace_ms", "dispatched", "fallbacks", "errors"]
with open(sys.argv[2], "w", newline="") as f:
    w = csv.DictWriter(f, cols); w.writeheader(); w.writerows(rows)
print(len(rows), "batches;", sum("dispatched" in r or r.get("more") == "false" for r in rows), "closed")
