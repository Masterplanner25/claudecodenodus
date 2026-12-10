"""What a stranger can reach: a session id, a web page, a search result."""
from __future__ import annotations

import http.client
import json
import re
import threading
from pathlib import Path

import httpx
import pytest
from nodus.runtime.embedding import NodusRuntime
from nodus_approvals import ApprovalPolicy

from src import web
from src.approval_api import MAX_BODY_BYTES, ApprovalError, ApprovalService, serve
from src.runtime import ResearchRuntime, _ext_fetch_doc, _ext_write_file

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture()
def service(tmp_path):
    NodusRuntime.clear_shared_state()
    svc = ApprovalService(workspace=str(tmp_path / "a" / "b" / "ws"))
    yield svc
    svc.shutdown()
    NodusRuntime.clear_shared_state()


@pytest.fixture()
def call(service):
    """Send a request to a real server: ``call(method, path, body, headers)``."""
    server = serve(service, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def go(method, path, body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        headers = {k.replace("_", "-"): v.replace("{port}", str(port)) for k, v in headers.items()}
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    yield go
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


# ── a session id cannot choose where files go ───────────────────────────────

BAD_IDS = ["../../../pwned", "..", ".", "a/b", "a\\b", "/etc", "C:\\x", "a\x00b", "a\n", " ", "-a", "x" * 129, 7, ["a"]]


@pytest.mark.parametrize("session_id", BAD_IDS, ids=repr)
def test_a_session_id_must_be_a_plain_name(service, session_id):
    with pytest.raises(ApprovalError):
        service.start_research("What is x?", session_id)


def test_over_http_too_and_nothing_is_written(call, tmp_path):
    status, body = call("POST", "/research", {"question": "q", "session_id": "../../../pwned"})
    assert status == 400 and "session_id" in body["error"]
    assert not list(tmp_path.rglob("*pwned*"))


@pytest.mark.parametrize("path", [
    "../x.md", "output/../x.md", "output/../../x.md", "output", "/x.md", "C:/x.md",
    ".approvals/results/forged.json", "output/../.effects.sqlite3",
])
def test_a_tool_writes_only_under_output(tmp_path, path):
    with pytest.raises(ValueError, match="refusing to write outside"):
        _ext_write_file({"path": path, "content": "x"}, workspace=tmp_path)
    assert not list(tmp_path.rglob("*.*"))


# ── a web page cannot drive the approval API ────────────────────────────────

FOREIGN = [
    {"Origin": "https://evil.example"},                 # a page posting to us
    {"Origin": "null"},                                 # a sandboxed frame
    {"Origin": "http://127.0.0.1:1"},                   # another local service's page
    {"Host": "evil.example"},                           # DNS rebinding
    {"Host": "evil.example:{port}", "Origin": "http://evil.example:{port}"},
    {"Host": "127.0.0.1.evil.example"},
    {"Host": "[bad"},
]


@pytest.mark.parametrize("headers", FOREIGN, ids=str)
def test_a_web_page_can_neither_read_nor_approve(call, service, headers):
    run = service.start_research("What is x?", "s1")["run_id"]
    for method, path, body in (
        ("GET", "/approvals", None),
        ("GET", f"/approvals/{run}", None),
        ("POST", f"/approvals/{run}/approve", None),
        ("POST", f"/approvals/{run}/reject", {"feedback": "x"}),
        ("POST", "/research", {"question": "q", "session_id": "s2"}),
        ("GET", "/gate/pending", None),
    ):
        status, out = call(method, path, body, **headers)
        assert status == 403, (method, path, out)
    assert service.get_run(run)["status"] == "waiting"


@pytest.mark.parametrize("headers", [
    {}, {"Host": "localhost:{port}"}, {"Host": "127.0.0.1:{port}"},
    {"Origin": "http://127.0.0.1:{port}"},
], ids=str)
def test_a_local_client_still_can(call, service, headers):
    run = service.start_research("What is x?", "s1")["run_id"]
    assert call("GET", "/approvals", **headers)[0] == 200
    status, out = call("POST", f"/approvals/{run}/approve", **headers)
    assert status == 200 and out["published"] is True


@pytest.mark.parametrize("length, status", [(str(MAX_BODY_BYTES + 1), 413), ("-1", 413), ("x", 400)])
def test_a_body_has_a_size_limit(call, length, status):
    assert call("POST", "/research", None, Content_Length=length)[0] == status


@pytest.mark.parametrize("body", [[], "x", 7])
def test_a_body_must_be_an_object(call, body):
    assert call("POST", "/research", body)[0] == 400


def test_two_approvals_at_once_publish_once(service):
    run = service.start_research("What is x?", "s1")["run_id"]
    outcomes, gate = [], threading.Barrier(4)

    def approve():
        gate.wait()
        try:
            outcomes.append(service.approve(run)["status"])
        except ApprovalError as exc:
            outcomes.append(exc.status)

    threads = [threading.Thread(target=approve) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(map(str, outcomes)) == ["409", "409", "409", "published"]


# ── a search result cannot point the agent inward ───────────────────────────

def _backend(handler) -> web.HttpWebBackend:
    return web.HttpWebBackend(client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True))


def _never(request):
    raise AssertionError(f"fetched {request.url}")


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/approvals", "http://localhost/", "http://[::1]/", "http://10.0.0.1/",
    "http://192.168.1.1/", "http://172.16.0.1/", "http://169.254.169.254/latest/meta-data/",
    "http://0.0.0.0/", "http://[::ffff:127.0.0.1]/", "http://[fe80::1]/", "http://100.64.0.1/",
    "file:///etc/passwd", "ftp://example.org/x", "http:///x", "",
])
def test_fetch_refuses_what_is_not_public(url):
    with pytest.raises(web.BlockedURL):
        _backend(_never).fetch(url)


def test_a_name_that_resolves_inward_is_refused(monkeypatch):
    monkeypatch.setattr(web, "_resolve", lambda host, port: ["93.184.216.34", "10.0.0.5"])
    with pytest.raises(web.BlockedURL, match="10.0.0.5"):
        _backend(_never).fetch("https://rebind.example/")


def test_a_redirect_inward_is_refused():
    def handler(request):
        assert request.url.host == "example.org"
        return httpx.Response(302, headers={"location": "http://127.0.0.1:8000/approvals"})

    with pytest.raises(web.BlockedURL):
        _backend(handler).fetch("https://example.org/")


def test_public_redirects_are_followed_up_to_a_limit():
    def once(request):
        if request.url.path == "/a":
            return httpx.Response(301, headers={"location": "/b"})
        return httpx.Response(200, text="arrived", headers={"content-type": "text/plain"})

    assert _backend(once).fetch("https://example.org/a")["text"] == "arrived"
    with pytest.raises(web.BlockedURL, match="redirects"):
        _backend(lambda r: httpx.Response(302, headers={"location": "/again"})).fetch("https://example.org/")


def test_a_page_is_read_only_so_far(monkeypatch):
    monkeypatch.setattr(web, "MAX_PAGE_BYTES", 1000)
    sent = []

    def body():
        for _ in range(1000):
            sent.append(1)
            yield b"x" * 100

    backend = _backend(lambda r: httpx.Response(200, content=body(), headers={"content-type": "text/plain"}))
    assert len(backend.fetch("https://example.org/", max_chars=0)["text"]) == 1000
    assert len(sent) < 20


def test_a_blocked_fetch_does_not_fail_the_research():
    out = _ext_fetch_doc({"url": "http://127.0.0.1/"}, web_backend=_backend(_never))
    assert out["text"] == "" and "BlockedURL" in out["error"]


# ── the workflow itself ─────────────────────────────────────────────────────

def test_the_workflow_is_granted_no_authority(tmp_path):
    NodusRuntime.clear_shared_state()
    rt = ResearchRuntime(workspace=str(tmp_path), policy=ApprovalPolicy.allow_all())
    try:
        for module, call in (("http", 'h.get("https://example.org/")'),
                             ("subprocess", 'h.run(["echo", "x"])')):
            result = rt._runtime.run_source(f'import "std:{module}" as h\n{call}\n')
            assert not result["ok"] and result["error"]["kind"] == "sandbox", result
    finally:
        rt.shutdown()
        NodusRuntime.clear_shared_state()


def test_the_nodus_suite_tests_the_real_workflow():
    # tests/research_task_test.nd carries its own copy, which has to be kept in step.
    def workflow(path):
        text = (REPO / path).read_text(encoding="utf-8")
        return re.search(r"^workflow research_task \{.*?^\}", text, re.S | re.M).group(0)

    assert workflow("tests/research_task_test.nd") == workflow("workflows/research_task.nd")
