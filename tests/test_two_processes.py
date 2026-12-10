"""Research in one process, decide in another. Real processes, not a second runtime in this one."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

# Each step of a run, in a process of its own. Offline, so nothing leaves the machine.
WORKER = """
import json, sys
from nodus_approvals import ApprovalPolicy
from src.notify import ConsoleNotifier
from src.runtime import ResearchRuntime
from src.sandbox import DisabledCodeRunner
from src.web import OfflineWebBackend

workspace, action, run_id, text = sys.argv[1:5]
rt = ResearchRuntime(
    workspace=workspace, policy=ApprovalPolicy.allow_all(), llm_client=None,
    web_backend=OfflineWebBackend(), code_runner=DisabledCodeRunner(), notifier=ConsoleNotifier(),
)
try:
    if action == "start":
        r = rt.start(text, "two-proc")
    elif action == "reject":
        r = rt.resume_with_feedback(run_id, text)
    else:
        r = rt.resume(run_id, {"approved": True})
    print("RESULT " + json.dumps({
        "run_id": r.get("graph_id"), "status": r.get("status"), "ok": r.get("ok"),
        "draft": (r.get("state") or {}).get("draft"),
        "publish": (r.get("steps") or {}).get("publish"), "sent": len(rt._notifier.sent),
    }))
finally:
    rt.shutdown()
"""


@pytest.fixture()
def step(tmp_path):
    def go(action, run_id="", text=""):
        proc = subprocess.run(
            [sys.executable, "-c", WORKER, str(tmp_path / "ws"), action, run_id, text],
            cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=120,
            env={**os.environ, "PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8"},
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        [line] = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")]
        return json.loads(line.removeprefix("RESULT "))

    return go


def test_a_draft_is_rejected_then_approved_elsewhere(step, tmp_path):
    first = step("start", text="What is durable approval?")
    assert first["status"] == "waiting"

    revised = step("reject", first["run_id"], "add citations")
    assert revised["status"] == "waiting"
    assert "add citations" in revised["draft"] and revised["draft"] != first["draft"]
    assert revised["publish"] is None and revised["sent"] == 0   # a rejection publishes nothing

    done = step("approve", first["run_id"])
    assert done["publish"]["published"] is True
    assert done["sent"] == 1
    final = tmp_path / "ws" / "output" / "two-proc" / "final.md"
    assert final.read_text(encoding="utf-8") == revised["draft"]


def test_replaying_a_published_draft_elsewhere_publishes_nothing_new(step, tmp_path):
    run = step("start", text="What is durable approval?")
    assert step("approve", run["run_id"])["sent"] == 1
    written = (tmp_path / "ws" / "output" / "two-proc" / "final.md").stat().st_mtime_ns

    again = step("reject", run["run_id"], "")
    assert again["status"] == "waiting" and again["draft"] == run["draft"]
    done = step("approve", run["run_id"])
    assert done["publish"]["published"] is True and done["sent"] == 0
    assert (tmp_path / "ws" / "output" / "two-proc" / "final.md").stat().st_mtime_ns == written
