# How the two public CI models were built

`examples/cpython_ci.yaml` and `examples/uv_ci.yaml`, and their spec libraries under
`examples/library/`, are generated. These are the scripts that generated them, and the two that
replay uv's real pushes. The histories themselves (run times and branch names of other people's
projects) are not in the repository; fetch them again with GET requests through `gh api`:

```bash
mkdir -p ~/ci-history/uv && cd ~/ci-history/uv
python <repo>/examples/cpython_ci_fetch.py astral-sh/uv ci.yml 3 raw.json        # about half an hour
gh api repos/astral-sh/uv/contents/.github/workflows/ci.yml -H "Accept: application/vnd.github.raw" > ci.yml
proxim import github_actions raw.json --out run.json
PROXIM_LIBRARY=lib proxim propose run.json --prefix uv-ci --save --jobs-as-steps

CI_HISTORY=~/ci-history/uv uv run python examples/ci_models/build_uv.py          # writes ~/ci-history/uv/out/
CI_HISTORY=~/ci-history/uv uv run python examples/ci_models/replay_uv_monday.py all
CI_HISTORY=~/ci-history/uv uv run python examples/ci_models/replay_uv_cancel.py cancel
```

For CPython: `python/cpython build.yml`, `--prefix cpython-ci`, no workflow file, and
`build_cpython.py 40 17` (the sizes of the two macOS pools).

- The build scripts write to `$CI_HISTORY/out` unless `CI_OUT` says otherwise; `CI_OUT=examples`
  replaces the committed model and library.
- A history fetched today is not the one the committed models came from (21 to 24 December 2026),
  so the figures will differ, and so may the kinds of run: both scripts tell kinds apart by how
  many jobs ran, with thresholds read off that history (`cls` near the top of each).
- `build_uv.py` prints the measured figures it checks the model against and writes them to
  `measured.json`. `replay_uv_monday.py` replays one Monday's runs through the shared runner
  limits (`MAC=10` tries another limit); `replay_uv_cancel.py` replays every run, with `cancel`
  letting a newer push to a branch replace the run before it, and with `all` letting none.
- The header of each model is `uv_header.txt` / `cpython_header.txt`.
