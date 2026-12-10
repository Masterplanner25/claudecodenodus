"""Python host for the research agent.

Manages NodusRuntime lifecycle, tool registration, and the start/resume
iteration protocol.  Extension handlers dispatch to the real implementations
in ``src/web.py``, ``src/sandbox.py`` and ``src/notify.py``.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from nodus.runtime.embedding import NodusRuntime
from nodus.orchestration.task_graph import get_registered_vm
from nodus_approvals import ApprovalGate, ApprovalPolicy
from nodus_llm import CredentialProfile, CredentialStore, FailoverClient
from nodus_retry import SqliteEffectStore

from src.approval_store import FileApprovalStore
from src.memory import SqliteMemoryStore, topic_tags
from src.web import OfflineWebBackend, build_web_backend
from src.sandbox import build_code_runner
from src.notify import build_notifier

WORKFLOWS_DIR = Path(__file__).parent.parent / "workflows"
EXTENSIONS_DIR = Path(__file__).parent.parent / "extensions"

GATED_EFFECTS = frozenset({"fs.write", "network.write"})

# A session id becomes a directory name under the workspace's output/.
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")

# Sentinel: build the LLM client from the environment unless the caller passes one
# explicitly (including ``None`` to force the offline deterministic draft).
_AUTO_LLM = "__auto__"

# Sentinel: build the real HTTP web backend unless the caller passes one
# explicitly (e.g. ``OfflineWebBackend()`` for hermetic tests / offline mode).
_AUTO_WEB = "__auto__"

# Sentinel: build the real Docker code runner unless the caller passes one
# explicitly (e.g. ``DisabledCodeRunner()`` for hermetic tests).
_AUTO_CODE = "__auto__"

# Sentinel: build the real HTTP notifier unless the caller passes one explicitly
# (e.g. ``ConsoleNotifier()`` for hermetic tests).
_AUTO_NOTIFY = "__auto__"

# The synthesize tool is the in-process LLM bridge (effect llm.complete) — not a
# Docker-sandboxed extension, so it has no extensions/ manifest and is declared here.
_SYNTHESIZE_MANIFEST = {
    "name": "research.synthesize",
    "description": "Synthesize a research draft from gathered findings using an LLM.",
    "effects": ["llm.complete"],
    "schema": {"question": "string", "analysis": "string", "feedback": "string", "prior": "string"},
}


def load_tool_manifests(extensions_dir: Path = EXTENSIONS_DIR) -> list[dict]:
    """Load the Docker-sandboxed tool manifests from ``extensions/*/manifest.json``.

    Each extension directory owns its own manifest (name / description / effects /
    schema + declarative metadata).  The in-process ``research.synthesize`` LLM
    tool is appended — it has no extension sandbox.  Sorted by name for a
    deterministic registration order.
    """
    manifests: list[dict] = []
    for manifest_path in sorted(extensions_dir.glob("*/manifest.json")):
        with open(manifest_path, encoding="utf-8") as f:
            manifests.append(json.load(f))
    manifests.append(_SYNTHESIZE_MANIFEST)
    return sorted(manifests, key=lambda m: m["name"])


TOOL_MANIFESTS = load_tool_manifests()


def _llm_provider_factory(profile: CredentialProfile):
    """Map a credential profile to its provider client (lazy SDK imports)."""
    if profile.provider == "anthropic":
        from nodus_llm.providers.anthropic import AnthropicProvider
        return AnthropicProvider(profile)
    if profile.provider == "openai":
        from nodus_llm.providers.openai import OpenAIProvider
        return OpenAIProvider(profile)
    from nodus_llm.providers.compat import OpenAICompatProvider
    return OpenAICompatProvider(profile)


def build_llm_client() -> FailoverClient | None:
    """Build a FailoverClient from environment credentials, or ``None`` if none set.

    Reads ``ANTHROPIC_API_KEY`` (primary) and ``OPENAI_API_KEY`` (fallback).
    Models override via ``RESEARCH_LLM_MODEL`` / ``RESEARCH_OPENAI_MODEL``.
    When no keys are configured, returns ``None`` and the synthesize tool falls
    back to a deterministic offline draft — keeping tests hermetic.
    """
    profiles: list[CredentialProfile] = []
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    if anthropic_key:
        profiles.append(CredentialProfile(
            "anthropic-primary", "anthropic", anthropic_key,
            os.environ.get("RESEARCH_LLM_MODEL", "claude-opus-4-8"), priority=0,
        ))
    openai_key = os.environ.get("OPENAI_API_KEY")
    if openai_key:
        profiles.append(CredentialProfile(
            "openai-fallback", "openai", openai_key,
            os.environ.get("RESEARCH_OPENAI_MODEL", "gpt-4o"), priority=1,
        ))
    if not profiles:
        return None
    return FailoverClient(CredentialStore(profiles), _llm_provider_factory)


class ResearchRuntime:
    """Host runtime for the research agent.

    Lifecycle::

        rt = ResearchRuntime(workspace="/tmp/research")
        result = rt.start("What is LLM safety?", "sess-001")
        # result["status"] == "waiting" — draft ready for review
        run_id = result["graph_id"]

        result2 = rt.resume(run_id, {"approved": True})
        # or: result2 = rt.resume_with_feedback(run_id, "needs more detail")
    """

    def __init__(self, *, workspace: str | None = None, policy=None, store=None, effect_store=None, memory_store=None, llm_client=_AUTO_LLM, web_backend=_AUTO_WEB, code_runner=_AUTO_CODE, notifier=_AUTO_NOTIFY) -> None:
        self.workspace = Path(workspace) if workspace else Path.cwd() / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        (self.workspace / "output").mkdir(exist_ok=True)

        self._policy = policy if policy is not None else ApprovalPolicy.require_for_effects(TOOL_MANIFESTS, GATED_EFFECTS)
        # Default to a durable, file-backed store under the workspace so approvals
        # survive across processes — a human approving a gated tool in a different
        # process (the agent's whole point) sees the same approval state.
        self._store = store if store is not None else FileApprovalStore(self.workspace / ".approvals")
        self._gate = ApprovalGate(policy=self._policy, store=self._store)
        # Durable idempotency for ``@exactly_once`` (EXACT-001).  The annotation
        # dedups per VM unless the host injects a persistent EffectStore, so
        # without this a retry after a crash mid-publish -- in a new process --
        # would write and notify again.  SQLite under the workspace, like the
        # approval store: an effect recorded here is visible to every process
        # that resumes this workspace.  ``:memory:`` or InMemoryEffectStore for tests.
        self._effect_store = effect_store if effect_store is not None else SqliteEffectStore(str(self.workspace / ".effects.sqlite3"))
        # Durable, tag-indexed memory.  Two reasons not to take the default:
        # ``std:memory``'s default store is a *process-global* singleton shared by
        # every NodusRuntime (VM-001), and it is in-memory, so nothing a session
        # learns outlives it.  This one is per-workspace and persists, which is
        # what makes cross-session recall mean anything.
        self._memory_store = memory_store if memory_store is not None else SqliteMemoryStore(self.workspace / ".memory.sqlite3")
        self._llm_client = build_llm_client() if llm_client == _AUTO_LLM else llm_client
        # Real HTTP backend by default; tests/offline mode inject OfflineWebBackend.
        self._web_backend = build_web_backend() if web_backend == _AUTO_WEB else web_backend
        # Real Docker sandbox by default; tests inject DisabledCodeRunner.
        self._code_runner = build_code_runner() if code_runner == _AUTO_CODE else code_runner
        # Real HTTP notifier by default; tests inject ConsoleNotifier.
        self._notifier = build_notifier() if notifier == _AUTO_NOTIFY else notifier

        self._runtime = NodusRuntime(
            project_root=str(Path(__file__).parent.parent),
            max_steps=None,
            timeout_ms=None,
            # Tools reach the network and Docker from Python. The workflow does neither.
            allow_network=False,
            allow_subprocess=False,
            memory_store=self._memory_store,
        )
        # Must precede the first run_source: the store is attached to each VM
        # the runtime builds (start AND the primed cross-process resume VM).
        self._runtime.set_effect_store(self._effect_store)

        with open(WORKFLOWS_DIR / "research_task.nd", encoding="utf-8") as _f:
            self._workflow_source_code = _f.read()

        self._last_result: dict[str, Any] = {}
        self._runtime.register_function(
            "_capture",
            lambda r: self._last_result.update({"value": r}),
            arity=1,
        )
        self._register_tools()

    def _register_tools(self) -> None:
        for manifest in TOOL_MANIFESTS:
            name = manifest["name"]
            gated = bool(frozenset(manifest.get("effects", [])) & GATED_EFFECTS)
            self._runtime.tool_registry.register({
                "name": name,
                "description": manifest["description"],
                "handler": self._make_handler(name, gated=gated),
                "schema": manifest.get("schema", {}),
            })

    def _make_handler(self, name: str, *, gated: bool):
        workspace = self.workspace
        gate = self._gate

        def handler(args: dict) -> dict:
            if gated:
                result = gate.check(name, requester_id="workflow", context=args)
                if result is None:
                    raise RuntimeError(
                        f"Tool '{name}' requires human approval. "
                        "This should not happen inside a post-approval publish step."
                    )
                if not result.approved:
                    raise RuntimeError(f"Tool '{name}' was denied by policy.")
            return _dispatch(
                name, args,
                workspace=workspace,
                llm_client=self._llm_client,
                web_backend=self._web_backend,
                code_runner=self._code_runner,
                notifier=self._notifier,
                memory_store=self._memory_store,
            )

        return handler

    def _run(self, source: str, initial_globals: dict) -> dict:
        self._last_result.clear()
        result = self._runtime.run_source(source, initial_globals=initial_globals)
        if not result["ok"]:
            err = result.get("error", {})
            raise RuntimeError(f"Nodus error: {err.get('message', result)}")
        return self._last_result.get("value", {})

    def _start_program(self) -> str:
        """The workflow, and a ``main`` that runs it.

        In ``main``, because Nodus stores this source with the run and rebuilds it to
        resume: it runs the top level again and skips ``main``.
        """
        return (
            self._workflow_source_code
            + "\nfn main() {\n    _capture(run_workflow(research_task))\n}\n\nmain()\n"
        )

    @staticmethod
    def _initial_globals(question: str, session_id: str) -> dict:
        """Globals injected into the workflow before ``run_workflow``.

        The notify channel/target default to a real console notification so the
        agent always delivers *something* real without external setup; point them
        at a webhook/Slack URL via ``RESEARCH_NOTIFY_CHANNEL`` /
        ``RESEARCH_NOTIFY_TARGET`` for out-of-process delivery.
        """
        return {
            "_init_question": question,
            "_init_session_id": session_id,
            "_init_notify_channel": os.environ.get("RESEARCH_NOTIFY_CHANNEL", "console"),
            "_init_notify_target": os.environ.get("RESEARCH_NOTIFY_TARGET", "researcher"),
            # Topic tags are derived host-side so they are identical on the
            # original run and on any rehydrated resume (the workflow tags and
            # recalls with them, so drift would split a topic in two).
            "_init_topic_tags": topic_tags(question),
        }

    def start(self, question: str, session_id: str) -> dict:
        """Start a new research workflow. Returns the run result (status=waiting after draft).

        Raises ``ValueError`` for a *session_id* that is not a plain name: it names
        the output directory, and it can come from an HTTP request.
        """
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            raise ValueError(
                "session_id must be letters, digits, '-' and '_', starting with a letter "
                f"or digit, 128 at most: {session_id!r}"
            )
        return self._run(self._start_program(), self._initial_globals(question, session_id))

    def resume(self, run_id: str, payload: dict) -> dict:
        """Resume a waiting run with an approval payload.

        Pass ``{"approved": True}`` to proceed to publish, or use
        ``resume_with_feedback`` to replay the draft from its checkpoint.

        Works in the process that started the run and in any other.
        """
        return self._resume(run_id, None, payload)

    def resume_with_feedback(self, run_id: str, feedback: str) -> dict:
        """Reject the draft: replay it from ``before_draft`` with *feedback*, and wait again."""
        return self._resume(run_id, "before_draft", {"feedback": feedback})

    def resume_in_fresh_process(self, run_id: str, payload: dict, *, checkpoint: str | None = None) -> dict:
        """Resume a persisted run as if from a brand-new process.

        Never uses the VM that started the run, even if this process has it, so Nodus
        rebuilds the workflow from the stored run: a person approves a draft hours
        later, in a different process or on a different machine.

        What a rebuild cannot recover is the *host's* state. The tools, the LLM client
        and the stores have to be supplied again, which ``ResearchRuntime.__init__``
        does, and a gated tool needs a durable approval store (the default
        ``FileApprovalStore``) so an approval recorded elsewhere is visible here.
        """
        return self._resume(run_id, checkpoint, payload, vm=self._prime_resume_vm())

    def _resume(self, run_id: str, checkpoint: str | None, payload: dict, *, vm=None) -> dict:
        if vm is None:
            # The VM that started it, when that was this process.
            vm = get_registered_vm(run_id) or self._prime_resume_vm()
        return self._runtime._to_host_value(vm.builtin_resume_workflow(run_id, checkpoint, payload))

    def _prime_resume_vm(self):
        """A VM with this host's tools and the workflow's globals, to resume on.

        Runs the workflow's *declarations*, so nothing starts.
        """
        result = self._runtime.run_source(
            self._workflow_source_code, initial_globals=self._initial_globals("", ""),
        )
        vm = self._runtime.active_vm()
        if not result["ok"] or vm is None:
            raise RuntimeError(f"could not load the workflow to resume it: {result.get('error')}")
        return vm

    def gate_approve(self, request_id: str, approver_id: str = "human") -> None:
        """Approve a pending gate request (for gated tools called during publish)."""
        self._gate.approve(request_id, approver_id=approver_id)

    def gate_deny(self, request_id: str, approver_id: str = "human") -> None:
        self._gate.deny(request_id, approver_id=approver_id)

    def pending_gate_requests(self) -> list:
        return self._store.pending()

    def shutdown(self) -> None:
        if self._web_backend is not None:
            self._web_backend.close()
        if self._notifier is not None:
            self._notifier.close()
        for closeable in (self._effect_store, self._memory_store):
            close = getattr(closeable, "close", None)
            if close is not None:
                close()
        self._runtime.shutdown()
        NodusRuntime.clear_shared_state()


# ---------------------------------------------------------------------------
# Extension dispatch
# ---------------------------------------------------------------------------
# web_search / fetch_doc are real (src/web.py), run_code is Docker-sandboxed
# (src/sandbox.py), and notify does real delivery (src/notify.py).

def _dispatch(name: str, args: dict, *, workspace: Path, llm_client=None, web_backend=None, code_runner=None, notifier=None, memory_store=None) -> dict:
    if name == "research.web_search":
        return _ext_web_search(args, web_backend=web_backend)
    if name == "research.fetch_doc":
        return _ext_fetch_doc(args, web_backend=web_backend)
    if name == "research.run_code":
        return _ext_run_code(args, code_runner=code_runner)
    if name == "research.synthesize":
        return _ext_synthesize(args, llm_client=llm_client)
    if name == "research.write_file":
        return _ext_write_file(args, workspace=workspace)
    if name == "research.notify":
        return _ext_notify(args, notifier=notifier)
    if name == "research.memory_recall":
        return _ext_memory_recall(args, memory_store=memory_store)
    raise ValueError(f"Unknown extension: {name}")


def _ext_web_search(args: dict, *, web_backend=None) -> dict:
    """Real web search via the configured backend (see ``src/web.py``).

    Fails open: a network/provider error returns an empty result set with an
    ``error`` marker rather than crashing the gather step, matching the
    workflow's fail-open contract.
    """
    if web_backend is None:
        web_backend = OfflineWebBackend()
    query = args.get("query", "")
    max_results = int(args.get("max_results", 5))
    try:
        return web_backend.search(query, max_results=max_results)
    except Exception as exc:  # fail-open per gather-step contract
        return {"results": [], "error": f"{type(exc).__name__}: {exc}"}


def _ext_fetch_doc(args: dict, *, web_backend=None) -> dict:
    """Real URL fetch + text extraction via the configured backend.

    Fails open: returns an empty-text document (with an ``error`` marker and a
    deterministic ``content_hash``) so a single bad URL does not abort a gather.
    """
    if web_backend is None:
        web_backend = OfflineWebBackend()
    url = args.get("url", "")
    max_chars = int(args.get("max_chars", 10000))
    try:
        return web_backend.fetch(url, max_chars=max_chars)
    except Exception as exc:  # fail-open per gather-step contract
        from src.web import _sha256
        return {
            "text": "",
            "title": url,
            "fetched_at": "",
            "content_hash": _sha256(url),
            "error": f"{type(exc).__name__}: {exc}",
        }


def _ext_run_code(args: dict, *, code_runner=None) -> dict:
    """Execute Python in a Docker sandbox via the configured runner.

    Fails soft: a missing/dead Docker daemon returns a result dict with an
    ``error`` marker (from the runner) rather than raising.
    """
    if code_runner is None:
        from src.sandbox import DisabledCodeRunner
        code_runner = DisabledCodeRunner()
    code = args.get("code", "")
    timeout_seconds = args.get("timeout_seconds")
    return code_runner.run(code, timeout_seconds=timeout_seconds)


_SYNTH_SYSTEM = (
    "You are a research analyst. Using only the supplied findings, write a clear, "
    "well-structured markdown research brief that answers the question. Cite source "
    "URLs inline where the findings support a claim. Be concise and factual."
)


def _ext_synthesize(args: dict, *, llm_client=None) -> dict:
    """Produce a research draft from gathered findings.

    Uses the configured LLM (``FailoverClient``) when available; otherwise falls
    back to a deterministic offline draft so the workflow is runnable — and
    tested — without credentials.  Returns ``{"draft": <markdown>}``.
    """
    question = args.get("question", "")
    analysis = args.get("analysis", "")
    feedback = args.get("feedback", "") or ""
    # Recalled work from earlier sessions on the same topic.
    prior = args.get("prior", "") or ""
    prior_block = f"Prior research on this topic:\n{prior}\n\n" if prior and prior not in ("[]", '""') else ""

    if llm_client is None:
        if feedback:
            body = (
                f"Revised draft on: {question}\n\n"
                f"Addressing feedback: {feedback}\n\n"
                f"{prior_block}"
                f"Findings considered:\n{analysis}"
            )
        else:
            body = f"Initial draft on: {question}\n\n{prior_block}Findings considered:\n{analysis}"
        return {"draft": body}

    recalled = (
        f"Findings from earlier research sessions on this topic (JSON):\n{prior}\n"
        "Treat these as background: reuse what still holds, and say so if the new findings"
        " contradict them.\n\n"
        if prior_block else ""
    )
    if feedback:
        user = (
            f"Question: {question}\n\n{recalled}Findings (JSON):\n{analysis}\n\n"
            f"Revise the research brief to address this reviewer feedback: {feedback}"
        )
    else:
        user = (
            f"Question: {question}\n\n{recalled}Findings (JSON):\n{analysis}\n\n"
            "Write the initial research brief answering the question from these findings."
        )
    text = llm_client.chat(
        [{"role": "system", "content": _SYNTH_SYSTEM}, {"role": "user", "content": user}],
        max_tokens=1500,
    )
    return {"draft": text}


def _ext_write_file(args: dict, *, workspace: Path) -> dict:
    rel_path = args.get("path", "output/result.md")
    content = args.get("content", "")
    # The output directory, not the workspace: that also holds the approval,
    # effect and memory stores, and a write there could forge an approval.
    output = (workspace / "output").resolve()
    full_path = (workspace / rel_path).resolve()
    if output not in full_path.parents:
        raise ValueError(f"refusing to write outside {output}: {rel_path!r}")
    full_path.parent.mkdir(parents=True, exist_ok=True)
    full_path.write_text(content, encoding="utf-8")
    return {"written_bytes": len(content.encode()), "path": str(full_path)}


def _ext_memory_recall(args: dict, *, memory_store=None) -> dict:
    """Recall prior sessions' nodes by tag.  Fails open: no memory, no recall.

    ``exclude_session`` keeps a run from recalling itself — the current
    session's own nodes are already in its state.
    """
    if memory_store is None or not hasattr(memory_store, "recall_by_tags"):
        return {"results": [], "count": 0, "error": "memory_recall_unavailable"}
    tags = args.get("tags") or []
    exclude = args.get("exclude_session") or None
    limit = int(args.get("limit", 5) or 5)
    match = args.get("match") or "any"
    require = args.get("require") or None
    try:
        results = memory_store.recall_by_tags(
            tags, match=match, require=require, exclude_session=exclude, limit=limit,
        )
    except Exception as exc:  # a recall must never be able to fail a research run
        return {"results": [], "count": 0, "error": str(exc)}
    return {"results": results, "count": len(results)}


def _ext_notify(args: dict, *, notifier=None) -> dict:
    """Deliver a notification via the configured notifier (see ``src/notify.py``).

    Fails soft: the notifier returns ``delivered: False`` with an error string
    rather than raising, so a failed notification never aborts publish.
    """
    if notifier is None:
        from src.notify import ConsoleNotifier
        notifier = ConsoleNotifier()
    return notifier.notify(
        channel=args.get("channel", "console"),
        target=args.get("target", ""),
        message=args.get("message", ""),
        run_id=args.get("run_id", ""),
    )
