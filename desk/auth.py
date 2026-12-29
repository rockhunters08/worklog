"""The spawn token and the origin check.

Anything that runs a command needs the token. It is minted per server start
and injected into the page, which another origin can request but never read,
so a web page you happen to have open cannot reach the spawn endpoints. A
restart in place hands it to the new process (restart.py), so open pages keep
working.
"""
import secrets

from .config import CFG

TOKEN = secrets.token_urlsafe(24)
PORT = [CFG["server"]["port"]]


def host_ok(handler):
    """The Host header names this server on loopback. Binding to 127.0.0.1 alone
    does not stop DNS rebinding: a page on an attacker's hostname that resolves
    here is same-origin with us and could read every GET, the token included."""
    host = (handler.headers.get("Host") or "").lower()
    return host in ("127.0.0.1:%d" % PORT[0], "localhost:%d" % PORT[0], "[::1]:%d" % PORT[0])


def same_origin(handler):
    origin = handler.headers.get("Origin")
    if not origin:
        return True
    return origin in ("http://127.0.0.1:%d" % PORT[0], "http://localhost:%d" % PORT[0])


def authorised(handler, qs=None):
    tok = handler.headers.get("X-WL-Token") or (qs or {}).get("token", [""])[0]
    return same_origin(handler) and secrets.compare_digest(tok or "", TOKEN)
