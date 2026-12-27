"""IMP-1: jobs fetched from a GitHub or GitLab server. The network is stubbed: what is asked for, how pages are
followed and how a refusal is said are what is tested."""
import io
import json
import urllib.error

import pytest

from proxim.importers import fetch_github_actions, fetch_gitlab_ci, import_github_actions, import_gitlab_ci
from proxim.importers.base import ImportError_


class Answer(io.BytesIO):
    def __init__(self, body, headers=None):
        super().__init__(json.dumps(body).encode())
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def gl_job(i, ref="main"):
    return {"id": i, "name": "test" if i % 2 else "build", "stage": "test", "status": "success", "ref": ref,
            "created_at": "2026-12-01T10:00:00Z", "started_at": "2026-12-01T10:00:05Z",
            "finished_at": "2026-12-01T10:02:05Z", "duration": 120.0, "queued_duration": 5.0,
            "pipeline": {"id": 7}, "runner": {"description": "shared"}}


def test_imp1_gitlab_jobs_are_fetched_page_by_page(monkeypatch):
    asked = []

    def urlopen(req, timeout=None):
        asked.append((req.full_url, dict(req.header_items())))
        page = int(req.full_url.split("&page=")[1].split("&")[0])
        jobs = [gl_job(100 * page + i, "main" if i % 4 else "dev") for i in range(100)] if page <= 2 else []
        return Answer(jobs, {"X-Next-Page": str(page + 1) if page < 2 else ""})

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    jobs = fetch_gitlab_ci("group/sub/name", limit=150, token="t0k")
    assert len(jobs) == 150 and len(asked) == 2
    assert asked[0][0].startswith("https://gitlab.com/api/v4/projects/group%2Fsub%2Fname/jobs?per_page=100&page=1")
    run = import_gitlab_ci(jobs)
    assert sorted(run.components()) == ["build", "test"] and run.metadata["jobs"] == 150
    asked.clear()
    main = fetch_gitlab_ci("group/name", token="t0k", host="https://gitlab.example.org/", ref="main", limit=1000)
    assert len(main) == 150 and all(j["ref"] == "main" for j in main), "three in four of 200, and the pages ran out"
    assert asked[0][0].startswith("https://gitlab.example.org/api/v4/projects/group%2Fname/jobs")
    assert {k.lower(): v for k, v in asked[0][1].items()}["private-token"] == "t0k"
    with pytest.raises(ImportError_, match="must start with https://"):
        fetch_gitlab_ci("group/name", host="http://gitlab.example.org")


def test_imp1_github_runs_and_their_jobs_are_fetched(monkeypatch):
    asked = []

    def urlopen(req, timeout=None):
        asked.append(req.full_url)
        if "/jobs" in req.full_url:
            run = req.full_url.split("/runs/")[1].split("/")[0]
            return Answer({"jobs": [{"id": int(run) * 10, "name": "build", "status": "completed", "conclusion": "success",
                                     "created_at": "2026-12-01T10:00:00Z", "started_at": "2026-12-01T10:00:03Z",
                                     "completed_at": "2026-12-01T10:01:03Z", "run_id": int(run), "steps": []}]})
        return Answer({"workflow_runs": [{"id": 1}, {"id": 2}, {"id": 3}]})

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    jobs = fetch_github_actions("owner/name", limit=2, branch="main")
    assert len(jobs) == 2
    assert asked[0] == "https://api.github.com/repos/owner/name/actions/runs?per_page=2&status=completed&branch=main"
    assert asked[1:] == [f"https://api.github.com/repos/owner/name/actions/runs/{i}/jobs?per_page=100" for i in (1, 2)]
    assert import_github_actions({"jobs": jobs}).metadata


@pytest.mark.parametrize("code, said", [(404, "no such project, or it is private and needs a token"),
                                        (403, "rate limit"), (401, "wants a token even for a public project")])
def test_imp1_a_refusal_is_said_in_words(monkeypatch, code, said):
    def urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, code, "nope", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(ImportError_, match=f"gitlab_ci group/name: the server answered {code}.*{said}"):
        fetch_gitlab_ci("group/name")
    with pytest.raises(ImportError_, match=f"github_actions owner/name: the server answered {code}"):
        fetch_github_actions("owner/name")
    if code == 401:
        with pytest.raises(ImportError_, match="the token was refused"):
            fetch_gitlab_ci("group/name", token="wrong")


def test_imp1_the_command_line_fetches_a_project_that_is_not_a_file(monkeypatch, capsys, tmp_path):
    from proxim.cli import main
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: Answer([gl_job(i) for i in range(6)]))
    out = tmp_path / "run.json"
    monkeypatch.setenv("GITLAB_TOKEN", "t0k")
    assert main(["import", "gitlab_ci", "group/name", "--limit", "5", "--out", str(out)]) == 0
    said = capsys.readouterr()
    assert "fetched group/name from the server" in said.err
    assert json.loads(out.read_text())["source"] == "gitlab_ci" and len(json.loads(out.read_text())["records"]) == 5


def test_imp1_without_a_token_gitlab_jobs_come_pipeline_by_pipeline(monkeypatch):
    """Found on five public servers (2026-12-26): the list of a project's jobs answers 401 without a token even
    when the project is public; its pipelines and each pipeline's jobs answer."""
    asked = []

    def urlopen(req, timeout=None):
        asked.append((req.full_url, dict(req.header_items())))
        if "/pipelines/" in req.full_url:
            n = int(req.full_url.split("/pipelines/")[1].split("/")[0])
            return Answer([gl_job(10 * n + i) for i in range(3)] + [{**gl_job(10 * n + 9), "status": "canceled"}])
        return Answer([{"id": 1, "status": "success"}, {"id": 2, "status": "running"}, {"id": 3, "status": "failed"}],
                      {"X-Next-Page": ""})

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    jobs = fetch_gitlab_ci("group/name", ref="main")
    assert [j["id"] for j in jobs] == [10, 11, 12, 30, 31, 32], "finished pipelines only, finished jobs only"
    assert asked[0][0] == "https://gitlab.com/api/v4/projects/group%2Fname/pipelines?per_page=100&page=1&ref=main"
    assert [u for u, _ in asked[1:]] == [f"https://gitlab.com/api/v4/projects/group%2Fname/pipelines/{n}/jobs?per_page=100" for n in (1, 3)]
    assert not any(k.lower() == "private-token" for _, h in asked for k in h), "no token is sent when none is given"
    assert len(fetch_gitlab_ci("group/name", limit=4)) == 4
