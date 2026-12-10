# claudecodenodus

An autonomous research agent on **Nodus** (`nodus-lang`; floor in `requirements.txt`), and a
testbed for Claude Code working in Nodus. What it is, how it is laid out and how to run it are
in `README.md`; design in `docs/plan.md`; the rules for changes in `CONTRIBUTING.md`.

```bash
pip install -r requirements.txt
PYTHONPATH=. python -m pytest tests -q
nodus test tests/
```

For the language, use the Nodus skill or
https://github.com/Masterplanner25/Nodus/tree/main/skills. Do not copy language rules into
this file: the last set was for 5.14.0, and several had stopped being true.

## Before you change something

- **`tests/research_task_test.nd` carries its own copy of the workflow.** Change both; a
  Python test compares them.
- **`tool.call()` fails soft.** An unregistered tool or a bad argument comes back as a value
  with `type(r) == "error"`. A step with a side effect has to check, or it reports a success
  it did not have.
- **A host's state is not rebuilt on resume.** A resuming process re-supplies the tools, the
  LLM client and the stores; `ResearchRuntime.__init__` does. All the `_init_*` globals have
  to be supplied by `start()` and by `_prime_resume_vm()`.
- **Start the workflow from `fn main()`**, as `_start_program()` does. A resume runs the rest of
  the program again, and Nodus refuses one that would repeat a host call.
- **The draft is part of the `@exactly_once` publish key**, so whatever feeds it has to come
  out the same in another process.
- **Three things come from strangers**: a session id and the request it came in (HTTP), and
  the URLs in search results. `tests/test_security.py` covers what each may not do.
- **Put nothing in a test that needs the network.** `tests/conftest.py` makes a connection to
  anything but this machine fail.
