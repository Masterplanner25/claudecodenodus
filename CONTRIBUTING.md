# Contributing to claudecodenodus

This is an evaluation project, not a package: nothing is released, so there is no version
and no changelog.

## Setup

Python 3.11 or newer.

```bash
git clone https://github.com/Masterplanner25/claudecodenodus.git
cd claudecodenodus
pip install -r requirements.txt ruff==0.17.6
```

## Testing

```bash
PYTHONPATH=. python -m pytest tests -q
NODUS_WORKFLOW_STORE_BACKEND=sqlite nodus test tests/
nodus check workflows/research_task.nd
ruff check --select E4,E7,E9,F src tests probes
```

In PowerShell, set `$env:PYTHONPATH='.'` and `$env:NODUS_WORKFLOW_STORE_BACKEND='sqlite'`
first. No test needs a key, Docker or the network, and one that tries the network fails.

## Rules worth knowing first

- **Nodus decides what happens next; Python decides whether it may, and does it.** Keep
  control flow in `workflows/`, and tools and checks in `src/`.
- **Nothing publishes without a person approving the draft.** That is the project's one
  promise, so a way around it is a security bug ([SECURITY.md](SECURITY.md)).
- **`tests/research_task_test.nd` carries its own copy of the workflow.** Change both.
- **Do not cap nodus-lang.** CI finds a release that breaks this.
- **Found a Nodus bug?** Report it upstream, and note it in `docs/upstream-handoff.md`.

## Submitting changes

`master` is protected: every change, the maintainer's included, goes through a pull
request, and nothing merges until the `test` check passes on a branch up to date with
`master`.

1. Create a branch from `master` (or from a fork).
2. Add a test for any new behaviour.
3. Run everything above.
4. Open a pull request saying what changes and why.
