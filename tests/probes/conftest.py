import socket
import pytest


@pytest.fixture(autouse=True)
def prevent_network(monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail("unexpected network access")
    for name in ("connect","connect_ex","sendto"):
        monkeypatch.setattr(socket.socket, name, refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
