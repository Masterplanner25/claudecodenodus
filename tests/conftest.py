import ipaddress
import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _is_loopback(address) -> bool:
    if not isinstance(address, tuple):      # a Unix socket path
        return True
    try:
        return ipaddress.ip_address(address[0]).is_loopback
    except ValueError:
        return address[0] == "localhost"


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """No test reaches the network, Docker or a model, whatever it forgot to inject.

    Two fixtures once built a runtime with the real web backend, so those suites
    searched Wikipedia. Now a runtime's defaults are the offline ones, and a
    connection to anything but this machine fails.
    """
    from src import runtime, web

    monkeypatch.setattr(runtime, "build_web_backend", web.OfflineWebBackend)
    monkeypatch.setattr(runtime, "build_llm_client", lambda: None)

    # Names resolve to a public address, so `fetch` gets as far as its (mock) client.
    def resolve(host, port):
        try:
            return [str(ipaddress.ip_address(host))]
        except ValueError:
            return ["127.0.0.1"] if host == "localhost" else ["93.184.216.34"]

    monkeypatch.setattr(web, "_resolve", resolve)

    real = socket.socket.connect

    def connect(self, address):
        if not _is_loopback(address):
            raise AssertionError(f"a test tried to connect to {address}")
        return real(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture(autouse=True)
def no_docker(monkeypatch):
    from src import runtime
    from src.sandbox import DisabledCodeRunner

    monkeypatch.setattr(runtime, "build_code_runner", DisabledCodeRunner)
