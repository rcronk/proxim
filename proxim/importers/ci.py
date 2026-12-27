"""CI importers (IMP-1): GitHub Actions and GitLab CI job data."""
from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import Any

from .base import MeasurementRun, ImportError_, parse_time, load_json_source


_ACTION_REF = re.compile(r"@[\w.\-/]+$")


def normalize_step_name(name: str) -> str:
    """Make one component out of a step across action versions.

    "Run actions/checkout@<sha>" -> "actions/checkout", "Post Run actions/setup-node@v4" ->
    "post actions/setup-node"; a named step ("Run the test suite") is left as written.
    """
    n = name.strip()
    post = False
    if n.startswith("Post Run "):
        post, n = True, n[len("Post Run "):]
    elif n.startswith("Run "):
        rest = n[len("Run "):]
        if "/" in rest.split(" ")[0]:  # "Run owner/action@ref", not "Run the test suite"
            n = rest
    n = _ACTION_REF.sub("", n)
    return ("post " + n) if post else n


def import_github_actions(src: Any) -> MeasurementRun:
    """Import jobs from the GitHub Actions API shape: {"jobs": [...]} or a list of jobs.

    Each completed job yields a record (duration = completed - started, wait = started - created)
    and one record per timed step named "<job>/<step>" (step names normalized across action
    versions). Gaps between distinct runs' created_at become "triggers" records of kind
    "arrival": the measured arrival process. A job that was skipped or cancelled has no duration of its own
    and is left out. The runs themselves (when each started, how many of its jobs ran and, given the API's
    {"runs": [...]} beside the jobs, its branch, event and conclusion) are kept for `replay_items(by="run")`.
    """
    data = load_json_source(src, "github_actions")
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        raise ImportError_("github_actions: expected a list of jobs or {'jobs': [...]}")
    run = MeasurementRun(source="github_actions")
    kept = skipped = carried = not_run = cancelled = 0
    run_created: dict[Any, float] = {}
    ran: dict[Any, int] = {}
    for job in jobs:
        if isinstance(job, dict) and job.get("created_at"):
            # Every triggered run is an arrival, whether or not its jobs completed.
            c = parse_time(job["created_at"])
            rid = job.get("run_id", job.get("id"))
            if c is not None:
                run_created[rid] = min(c, run_created.get(rid, c))
        if not isinstance(job, dict) or job.get("status") != "completed" or not job.get("completed_at") or not job.get("started_at"):
            skipped += 1
            continue
        if job.get("conclusion") in ("skipped", "cancelled"):
            # skipped: it never ran (start and end are the same instant). Cancelled: it ran until it was stopped,
            # which says when the run was cancelled, not how long the job takes
            if job["conclusion"] == "skipped":
                not_run += 1
            else:
                cancelled += 1
            continue
        ran[job.get("run_id", job.get("id"))] = ran.get(job.get("run_id", job.get("id")), 0) + 1
        name = str(job.get("name", "job"))
        created = parse_time(job.get("created_at"))
        started = parse_time(job["started_at"])
        completed = parse_time(job["completed_at"])
        labels = job.get("labels") or []
        attrs = {"conclusion": job.get("conclusion"), "runner": ",".join(labels) if labels else job.get("runner_name"),
                 "runner_name": job.get("runner_name"), "run_id": job.get("run_id"), "job_id": job.get("id")}
        wait = (started - created) if created is not None else None
        if wait is not None and wait < 0:
            # a job kept from an earlier attempt of a re-run: the API gives it the re-run's created_at and its
            # own, earlier, start. How long it waited for a runner is not in the record
            wait = None
            carried += 1
        run.add(name, start=started, end=completed, wait=wait, kind="job", attrs=attrs)
        kept += 1
        for step in job.get("steps") or []:
            if not step.get("started_at") or not step.get("completed_at"):
                continue
            s0, s1 = parse_time(step["started_at"]), parse_time(step["completed_at"])
            run.add(f"{name}/{normalize_step_name(str(step.get('name', 'step')))}", start=s0, end=s1, kind="step",
                    attrs={"conclusion": step.get("conclusion"), "job": name, "run_id": job.get("run_id"),
                           "step_name": step.get("name")})
    listed = {r.get("id"): r for r in (data.get("runs") or []) if isinstance(r, dict)} if isinstance(data, dict) else {}
    for rid, r in listed.items():
        c = parse_time(r["created_at"]) if r.get("created_at") else None
        if c is not None:
            run_created[rid] = min(c, run_created.get(rid, c))     # a run none of whose jobs is listed is still a push
    times = sorted(run_created.values())
    for a, b in zip(times, times[1:]):
        run.add("triggers", duration=b - a, start=a, end=b, kind="arrival")
    run.metadata.update({"jobs": kept, "skipped": skipped, "runs": len(times)})
    if not_run:
        run.metadata["jobs_skipped_by_the_workflow"] = not_run
    if cancelled:
        run.metadata["jobs_cancelled"] = cancelled
    rows = []
    for rid, at in sorted(run_created.items(), key=lambda kv: kv[1]):
        row: dict[str, Any] = {"at": at, "jobs": ran.get(rid, 0)}
        info = listed.get(rid) or {}
        for key, field in (("branch", "head_branch"), ("event", "event"), ("conclusion", "conclusion")):
            if info.get(field) is not None:
                row[key] = str(info[field])
        rows.append(row)
    run.metadata["workflow_runs"] = rows
    if carried:
        run.metadata["waits_unknown"] = carried     # jobs carried over a re-run (see above)
    if kept == 0:
        raise ImportError_("github_actions: no completed jobs found")
    return run


def _get_json(url: str, headers: dict, what: str):
    """GET a JSON document; a refusal is said in words (what was asked, the status, what usually causes it)."""
    import urllib.error
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - https API hosts only
            return json.loads(resp.read().decode("utf-8")), dict(resp.headers)
    except urllib.error.HTTPError as e:
        sent = any(k.lower() in ("authorization", "private-token") for k in headers)
        why = {401: "the token was refused" if sent else
               "this server wants a token even for a public project: set GITHUB_TOKEN or GITLAB_TOKEN", 403: "not allowed, or the rate limit for requests is used up",
               404: "no such project, or it is private and needs a token",
               429: "too many requests: wait and try again"}.get(e.code, e.reason)
        raise ImportError_(f"{what}: the server answered {e.code} ({why})") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ImportError_(f"{what}: could not reach the server ({getattr(e, 'reason', e)})") from None


def fetch_github_actions(repo: str, token: str | None = None, limit: int = 100, workflow_id: str | int | None = None,
                         branch: str | None = None) -> list[dict]:
    """Fetch recent workflow runs' jobs from the GitHub API (needs network; token from GITHUB_TOKEN)."""
    token = token or os.environ.get("GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "proxim"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    base = f"https://api.github.com/repos/{repo}/actions"
    runs_url = f"{base}/workflows/{workflow_id}/runs" if workflow_id else f"{base}/runs"
    runs_url += f"?per_page={min(limit, 100)}&status=completed" + (f"&branch={branch}" if branch else "")
    jobs: list[dict] = []
    what = f"github_actions {repo}"
    for r in _get_json(runs_url, headers, what)[0].get("workflow_runs", [])[:limit]:
        jobs.extend(_get_json(f"{base}/runs/{r['id']}/jobs?per_page=100", headers, what)[0].get("jobs", []))
    return jobs


def fetch_gitlab_ci(project: str, token: str | None = None, limit: int = 100, host: str = "https://gitlab.com",
                    ref: str | None = None) -> list[dict]:
    """Fetch a project's most recent finished jobs from a GitLab server's API (needs network; a public project
    needs no token, a private one takes it from GITLAB_TOKEN). `project` is its path (group/name) or its number;
    `ref` keeps the jobs of one branch or tag."""
    import urllib.parse
    if not host.startswith("https://"):
        raise ImportError_(f"gitlab_ci: host {host!r} must start with https://")
    token = token or os.environ.get("GITLAB_TOKEN")
    headers = {"Accept": "application/json", "User-Agent": "proxim"}
    if token:
        headers["PRIVATE-TOKEN"] = token
    root = f"{host.rstrip('/')}/api/v4/projects/{urllib.parse.quote(str(project), safe='')}"
    base = f"{root}/jobs"
    jobs: list[dict] = []
    page, what = 1, f"gitlab_ci {project}"
    if not token:
        # the list of a project's jobs wants a token even when the project is public; its pipelines and each
        # pipeline's jobs do not, so without a token the jobs are gathered pipeline by pipeline
        done = {"success", "failed"}
        while len(jobs) < limit and page <= 50:
            got, head = _get_json(f"{root}/pipelines?per_page=100&page={page}"
                                  + (f"&ref={urllib.parse.quote(ref, safe='')}" if ref else ""), headers, what)
            if not isinstance(got, list):
                raise ImportError_(f"{what}: expected a list of pipelines from the server")
            for p in got:
                if len(jobs) >= limit:
                    break
                if p.get("status") not in done:
                    continue
                more, _ = _get_json(f"{root}/pipelines/{p['id']}/jobs?per_page=100", headers, what)
                jobs.extend(j for j in more if isinstance(j, dict) and j.get("status") in done)
            nxt = {k.lower(): v for k, v in head.items()}.get("x-next-page")
            if not got or not nxt:
                break
            page = int(nxt)
        return jobs[:limit]
    while len(jobs) < limit and page <= 50:
        got, head = _get_json(f"{base}?per_page=100&page={page}&scope[]=success&scope[]=failed", headers, what)
        if not isinstance(got, list):
            raise ImportError_(f"{what}: expected a list of jobs from the server")
        jobs.extend(j for j in got if ref is None or j.get("ref") == ref)
        nxt = {k.lower(): v for k, v in head.items()}.get("x-next-page")
        if not got or not nxt:
            break
        page = int(nxt)
    return jobs[:limit]


def import_gitlab_ci(src: Any) -> MeasurementRun:
    """Import GitLab CI jobs (GET /projects/:id/jobs) from a JSON list."""
    data = load_json_source(src, "gitlab_ci")
    jobs = data.get("jobs", data) if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        raise ImportError_("gitlab_ci: expected a list of jobs")
    run = MeasurementRun(source="gitlab_ci")
    kept = skipped = 0
    for job in jobs:
        if not isinstance(job, dict) or not job.get("finished_at") or not job.get("started_at"):
            skipped += 1
            continue
        name = str(job.get("name", "job"))
        started, finished = parse_time(job["started_at"]), parse_time(job["finished_at"])
        duration = float(job["duration"]) if job.get("duration") is not None else finished - started
        if job.get("queued_duration") is not None:
            wait = float(job["queued_duration"])
        else:
            created = parse_time(job.get("created_at"))
            wait = (started - created) if created is not None else None
        runner = (job.get("runner") or {}).get("description") if isinstance(job.get("runner"), dict) else None
        run.add(name, duration=duration, start=started, end=finished, wait=wait, kind="job",
                attrs={"status": job.get("status"), "stage": job.get("stage"), "runner": runner,
                       "pipeline_id": (job.get("pipeline") or {}).get("id") if isinstance(job.get("pipeline"), dict) else None,
                       "job_id": job.get("id")})
        kept += 1
    run.metadata.update({"jobs": kept, "skipped": skipped})
    if kept == 0:
        raise ImportError_("gitlab_ci: no finished jobs found")
    return run
