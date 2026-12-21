"""The network gate: what a fenced agent may reach, and what it is told.

Everything here is on this machine. The "internet" is a TCP server on
127.0.0.1 that echoes, the forge is an `http.server` that writes down what
it was sent, and the gate is the real one on a real unix socket - so what is
tested is the bytes on the wire, in both directions, and not a model of
them.

Loopback is exactly what the gate refuses by default, which is why every
upstream below is let through the way a person would let one through: by
listing the address, or by naming it as the upstream of a git host.

The one test that needs more than python is the last: a real `git clone`
and `git push` through the forwarder, the gate and the relay to a real
`git http-backend`. It skips itself where git is not installed.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import http.server
import json
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

import pytest

import sticky_chat.netgate as ng
from conftest import ROOT

# ----------------------------------------------------------- the far side --

class Echo:
    """A TCP server that sends back what it gets and, when the client says
    it has finished, says `|done` and hangs up - so a test can tell a
    half-close that was carried from one that closed everything."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._echo, args=(conn,),
                             daemon=True).start()

    def _echo(self, conn):
        with conn:
            try:
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    conn.sendall(data)
                conn.sendall(b"|done")
            except OSError:
                pass

    def close(self):
        self.sock.close()


def read_body(handler) -> bytes:
    """A request body, whichever way it was framed."""
    if "chunked" in handler.headers.get("Transfer-Encoding", "").lower():
        body = b""
        while True:
            size = int(handler.rfile.readline().split(b";")[0].strip(), 16)
            if size == 0:
                while handler.rfile.readline().strip():
                    pass
                return body
            body += handler.rfile.read(size)
            handler.rfile.readline()
    return handler.rfile.read(int(handler.headers.get("Content-Length", 0)))


class Forge(http.server.ThreadingHTTPServer):
    """An HTTP server that records each request and answers with whatever
    `reply` says: `(status, headers, body)`."""

    daemon_threads = True

    def __init__(self):
        self.seen = []
        self.reply = lambda request: (200, {}, b"ok " + request["body"][:20])
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.port = self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            request = {"method": self.command, "path": self.path,
                       "headers": {k.lower(): v
                                   for k, v in self.headers.items()},
                       "body": read_body(self)}
            self.server.seen.append(request)
            status, headers, body = self.server.reply(request)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        do_POST = do_GET


# -------------------------------------------------------------- fixtures --

@pytest.fixture
def short_tmp():
    """A directory with a short name. A unix socket's path has to fit in
    about a hundred bytes, and pytest's own tmp_path on a Mac does not
    leave room for a file name."""
    path = tempfile.mkdtemp(prefix="ng-", dir="/tmp")
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def echo():
    server = Echo()
    yield server
    server.close()


@pytest.fixture
def forge():
    server = Forge()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def paths(short_tmp):
    class Paths:
        sock = os.path.join(short_tmp, "gate.sock")
        allow = os.path.join(short_tmp, "allow.json")
        denied = os.path.join(short_tmp, "denied.jsonl")

    return Paths


@pytest.fixture
def start(paths):
    """Start a gate on the test's own socket; stopped when the test ends."""
    gates = []

    def go(**options):
        gate = ng.NetGate(paths.sock, paths.allow, paths.denied, **options)
        gate.start()
        gates.append(gate)
        return gate

    yield go
    for gate in gates:
        gate.stop()


def no_lookups(host, port):
    raise AssertionError(f"looked up {host}")


def dial(path: str) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(path)
    return sock


def head_of(sock) -> bytes:
    """Read up to the blank line and no further."""
    data = b""
    while not data.endswith(b"\r\n\r\n"):
        piece = sock.recv(1)
        if not piece:
            break
        data += piece
    return data


def connect(path: str, target: str):
    """CONNECT through the gate: the socket and the status line."""
    sock = dial(path)
    sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n"
                 .encode())
    return sock, head_of(sock).split(b"\r\n")[0].decode()


def refused(path: str, target: str):
    """CONNECT that is expected to fail: status and the body's text."""
    sock = dial(path)
    sock.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
    response = http.client.HTTPResponse(sock)
    response.begin()
    body = response.read().decode()
    sock.close()
    return response.status, body


def ask(path: str, method: str, url: str, headers=None, body=b""):
    """One plain-HTTP request through the gate, as a proxy client sends
    it. `body` may be bytes, or a list of bytes to send chunked."""
    headers = dict(headers or {})
    if isinstance(body, list):
        headers["Transfer-Encoding"] = "chunked"
        body = b"".join(b"%x\r\n%s\r\n" % (len(part), part)
                        for part in body) + b"0\r\n\r\n"
    elif body:
        headers["Content-Length"] = str(len(body))
    lines = [f"{method} {url} HTTP/1.1"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    sock = dial(path)
    sock.sendall("\r\n".join(lines).encode() + b"\r\n\r\n" + body)
    response = http.client.HTTPResponse(sock, method=method)
    response.begin()
    text = response.read()
    sock.close()
    return response, text


def denied_lines(path: str) -> list:
    if not os.path.exists(path):
        return []
    with open(path) as handle:
        return [json.loads(line) for line in handle]


# ------------------------------------------------------------- the list --

@pytest.mark.parametrize("pattern, host, expected", [
    ("api.anthropic.com", "api.anthropic.com", True),
    ("api.anthropic.com", "API.Anthropic.COM", True),
    ("API.anthropic.com", "api.anthropic.com.", True),
    ("api.anthropic.com", "anthropic.com", False),
    ("api.anthropic.com", "evilapi.anthropic.com", False),
    ("*.example.org", "a.example.org", True),
    ("*.example.org", "a.b.Example.org", True),
    ("*.example.org", "example.org", False),
    ("*.example.org", "badexample.org", False),
    ("*.example.org", "example.org.evil.com", False),
    ("*.0.1", "127.0.0.1", False),
    ("127.0.0.1", "127.0.0.1", True),
    ("127.0.0.1", "::ffff:127.0.0.1", True),
    ("::1", "[::1]", True),
    ("*", "anything.com", False),
])
def test_one_pattern_against_one_host(pattern, host, expected):
    assert ng.host_matches(pattern, host) is expected


def test_an_entry_without_a_port_is_the_web_and_with_one_is_that_port():
    hosts = ["example.com", "db.example.com:5432", "*.cdn.net:8443"]
    assert ng.host_allowed(hosts, "example.com", 443)
    assert ng.host_allowed(hosts, "example.com", 80)
    assert not ng.host_allowed(hosts, "example.com", 22)
    assert ng.host_allowed(hosts, "db.example.com", 5432)
    assert not ng.host_allowed(hosts, "db.example.com", 443)
    assert ng.host_allowed(hosts, "a.cdn.net", 8443)
    assert not ng.host_allowed(hosts, "a.cdn.net", 443)
    assert not ng.host_allowed(["nonsense entry", 7, None], "x.com", 443)


def test_an_exact_entry_is_preferred_to_the_wildcard_that_also_matches():
    hosts = ["*.corp.example", "wiki.corp.example"]
    assert ng.match_host(hosts, "wiki.corp.example", 443) == hosts[1]
    assert ng.match_host(hosts, "other.corp.example", 443) == hosts[0]


def test_addresses_are_sorted_into_three_kinds():
    import ipaddress

    def kind(text):
        return ng.address_class(ipaddress.ip_address(text))

    for local in ("127.0.0.1", "169.254.169.254", "0.0.0.0", "::1",
                  "fe80::1", "::ffff:127.0.0.1", "224.0.0.1"):
        assert kind(local) == "local", local
    for private in ("10.1.2.3", "192.168.1.1", "172.16.0.9", "fd00::1",
                    "100.64.0.1"):
        assert kind(private) == "private", private
    assert kind("93.184.216.34") == "public"
    assert kind("2606:4700::1111") == "public"


def test_a_number_is_not_a_name():
    """The C library reads these as 127.0.0.1; they must never reach it."""
    for sly in ("2130706433", "0x7f.0.0.1", "127.1", "0x7f000001", "a..b",
                "-a.com", "a b.com", ""):
        assert not ng.valid_name(sly), sly
    assert ng.valid_name("api.anthropic.com")
    assert ng.valid_name("localhost")


def test_repositories_match_by_host_and_path_and_writing_is_separate():
    repos = [{"host": "github.com", "path": "Owner/Name", "write": False},
             {"host": "github.com", "path": "owner/mine", "write": True}]
    assert ng.repo_allowed(repos, "github.com", "owner/name")
    assert ng.repo_allowed(repos, "GitHub.com", "owner/name.git")
    assert not ng.repo_allowed(repos, "github.com", "owner/name", write=True)
    assert ng.repo_allowed(repos, "github.com", "owner/mine", write=True)
    assert not ng.repo_allowed(repos, "gitlab.com", "owner/name")
    assert not ng.repo_allowed(repos, "github.com", "owner/name/../mine")
    assert not ng.repo_allowed(repos, "github.com", "owner")


def test_the_list_is_edited_by_helpers_and_survives_a_bad_file(paths):
    assert ng.load_allowlist(paths.allow) == {"hosts": [], "repos": []}
    assert ng.add_host(paths.allow, "API.Anthropic.com")
    assert not ng.add_host(paths.allow, "api.anthropic.com")
    assert ng.add_host(paths.allow, "*.example.org")
    assert ng.add_repo(paths.allow, "github.com", "owner/name.git")
    assert not ng.add_repo(paths.allow, "github.com", "owner/name")
    assert ng.add_repo(paths.allow, "github.com", "owner/name", write=True)
    with open(paths.allow) as handle:
        assert json.load(handle) == {
            "hosts": ["api.anthropic.com", "*.example.org"],
            "repos": [{"host": "github.com", "path": "owner/name",
                       "write": True}]}
    assert ng.remove_host(paths.allow, "*.example.org")
    assert not ng.remove_host(paths.allow, "*.example.org")
    assert ng.remove_repo(paths.allow, "github.com", "owner/name")
    assert ng.load_allowlist(paths.allow) == {
        "hosts": ["api.anthropic.com"], "repos": []}
    with pytest.raises(ValueError):
        ng.add_host(paths.allow, "not a host")
    with pytest.raises(ValueError):
        ng.add_repo(paths.allow, "github.com", "../etc")
    # No temporary file is left beside it.
    left = set(os.listdir(os.path.dirname(paths.allow)))
    assert left == {"allow.json", "allow.json.lock"}

    with open(paths.allow, "w") as handle:
        handle.write("{ not json")
    assert ng.load_allowlist(paths.allow) == {"hosts": [], "repos": []}
    with open(paths.allow, "w") as handle:
        json.dump({"hosts": "api.anthropic.com", "repos": [3, {"host": 1}]},
                  handle)
    assert ng.load_allowlist(paths.allow)["repos"] == []


def test_what_a_git_request_asks_for():
    parse = ng.parse_git_request
    read = parse("GET", "/github.com/owner/name/info/refs",
                 "service=git-upload-pack")
    assert read == ("github.com", "owner/name", False,
                    "info/refs?service=git-upload-pack")
    push = parse("GET", "/github.com/Owner/Name.git/info/refs",
                 "service=git-receive-pack")
    assert push.write and push.repo == "owner/name"
    assert parse("POST", "/github.com/o/n.git/git-upload-pack").write is False
    assert parse("POST", "/github.com/o/n/git-receive-pack").write is True
    deep = parse("POST", "/gitlab.com/group/sub/repo/git-upload-pack")
    assert deep.repo == "group/sub/repo"

    for method, path, query in [
            ("GET", "/github.com/o/n/info/refs", ""),          # dumb protocol
            ("GET", "/github.com/o/n/info/refs", "service=git-upload-archive"),
            ("GET", "/github.com/o/n/info/refs",
             "service=git-upload-pack&x=1"),
            ("GET", "/github.com/o/n/objects/info/packs", ""),
            ("GET", "/github.com/o/n/git-upload-pack", ""),    # wrong method
            ("POST", "/github.com/o/n/info/refs", "service=git-upload-pack"),
            ("POST", "/github.com/o/../n/git-upload-pack", ""),
            ("POST", "/github.com/o/%2e%2e/n/git-upload-pack", ""),
            ("POST", "/github.com//n/git-upload-pack", ""),
            ("POST", "/127.0.0.1/o/n/git-upload-pack", ""),
            ("POST", "/github.com/git-upload-pack", ""),
            ("GET", "/api.github.com/user", "")]:
        assert parse(method, path, query) is None, (method, path, query)


def test_what_the_sandbox_is_told(tmp_path):
    env = ng.proxy_env(4000)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert env[name] == "http://127.0.0.1:4000"
    assert "127.0.0.1" in env["NO_PROXY"] and "sticky" not in env["NO_PROXY"]
    assert ng.proxy_env()["http_proxy"].endswith(f":{ng.FORWARDER_PORT}")

    text = ng.git_config(["github.com"], port=4000)
    assert '[url "http://git.sticky/github.com/"]' in text
    assert "insteadOf = https://github.com/" in text
    assert "insteadOf = git@github.com:" in text
    if shutil.which("git"):
        config = tmp_path / "gitconfig"
        config.write_text(text)
        out = subprocess.run(
            ["git", "config", "-f", str(config), "--get-all",
             "url.http://git.sticky/github.com/.insteadOf"],
            capture_output=True, text=True, check=True).stdout.split()
        assert out == ["https://github.com/", "git@github.com:",
                       "ssh://git@github.com/"]


# ------------------------------------------------------------ the proxy --

def test_an_allowed_connect_pipes_both_ways_and_carries_a_half_close(
        paths, start, echo):
    ng.add_host(paths.allow, f"127.0.0.1:{echo.port}")
    start()
    sock, status = connect(paths.sock, f"127.0.0.1:{echo.port}")
    assert " 200 " in status
    sock.sendall(b"hello")
    assert sock.recv(5) == b"hello"
    big = os.urandom(300_000)
    threading.Thread(target=sock.sendall, args=(big,), daemon=True).start()
    got = b""
    while len(got) < len(big):
        got += sock.recv(65536)
    assert got == big
    # "I am done" reaches the far side, and its last word still comes back.
    sock.shutdown(socket.SHUT_WR)
    tail = b""
    while True:
        piece = sock.recv(100)
        if not piece:
            break
        tail += piece
    assert tail == b"|done"
    sock.close()


def test_a_refused_connect_is_a_403_with_no_lookup_and_no_connection(
        paths, start, echo):
    ng.add_host(paths.allow, "api.anthropic.com")
    start(resolver=no_lookups)
    status, body = refused(paths.sock, "evil.example.com:443")
    assert status == 403
    assert body.count("\n") == 1
    assert "evil.example.com" in body
    assert "sticky-request --net evil.example.com" in body
    # The right host on a port nobody approved is as refused as a wrong one.
    status, body = refused(paths.sock, "api.anthropic.com:22")
    assert status == 403 and "--net api.anthropic.com:22" in body
    assert echo.connections == 0

    lines = denied_lines(paths.denied)
    assert [(d["kind"], d["target"], d["write"]) for d in lines] == [
        ("host", "evil.example.com", False),
        ("host", "api.anthropic.com:22", False)]
    assert abs(lines[0]["time"] - time.time()) < 30


def test_the_same_refusal_is_logged_once_and_read_back_distinct(
        paths, start):
    start(resolver=no_lookups)
    for _ in range(3):
        assert refused(paths.sock, "a.example.com:443")[0] == 403
    assert refused(paths.sock, "b.example.com:443")[0] == 403
    assert len(denied_lines(paths.denied)) == 2

    # A second gate has no memory of the first, so the file can hold the
    # same thing twice; reading it back still says it once, newest first.
    with open(paths.denied, "a") as handle:
        handle.write(json.dumps({"time": time.time() + 1, "kind": "host",
                                 "target": "a.example.com",
                                 "write": False}) + "\n")
        handle.write("not json\n")
        handle.write(json.dumps({"time": time.time() - 7200, "kind": "host",
                                 "target": "old.example.com",
                                 "write": False}) + "\n")
    recent = ng.recent_denials(paths.denied)
    assert [d["target"] for d in recent] == ["a.example.com",
                                             "b.example.com"]
    # What has been approved since is no longer something to decide.
    ng.add_host(paths.allow, "a.example.com")
    left = ng.recent_denials(paths.denied,
                             allowlist=ng.load_allowlist(paths.allow))
    assert [d["target"] for d in left] == ["b.example.com"]
    assert ng.recent_denials(paths.denied + ".missing") == []


def test_an_approval_takes_effect_without_a_restart(paths, start, echo):
    target = f"127.0.0.1:{echo.port}"
    start()
    assert refused(paths.sock, target)[0] == 403
    ng.add_host(paths.allow, target)
    sock, status = connect(paths.sock, target)
    assert " 200 " in status
    sock.sendall(b"x")
    assert sock.recv(1) == b"x"
    sock.close()
    ng.remove_host(paths.allow, target)
    assert refused(paths.sock, target)[0] == 403
    assert echo.connections == 1


def test_an_address_is_reached_only_by_listing_that_address(
        paths, start, echo):
    """Wildcards and names do not open loopback; the address itself does."""
    ng.save_allowlist(paths.allow, {"hosts": [
        "*.0.1", "*.example.org", "rebind.example.org", "localhost"]})
    start(resolver=lambda host, port: ["127.0.0.1"])
    for target in (f"127.0.0.1:{echo.port}", "127.0.0.1:443", "[::1]:443",
                   "10.0.0.1:443", "169.254.169.254:80",
                   "[::ffff:127.0.0.1]:443"):
        status, body = refused(paths.sock, target)
        assert status == 403, target
        assert "sticky-request --net" in body
    # Spellings the C library would read as 127.0.0.1 are not hosts at all.
    for sly in ("2130706433:443", "0x7f.1:443", "127.1:443"):
        assert refused(paths.sock, sly)[0] in (400, 403), sly
    # A name on the list that turns out to be this machine.
    for name in ("rebind.example.org:443", "x.example.org:443",
                 "localhost:443"):
        status, body = refused(paths.sock, name)
        assert status == 403 and "resolves to a local address" in body
    assert echo.connections == 0
    reasons = {d["target"]: d["reason"] for d in denied_lines(paths.denied)}
    assert reasons["rebind.example.org"] == "resolves-local"
    assert reasons["10.0.0.1"] == "not-listed"


def test_a_wildcard_cannot_be_steered_into_private_space(paths, start):
    ng.save_allowlist(paths.allow, {"hosts": ["*.example.org"]})
    start(resolver=lambda host, port: ["192.168.1.1"])
    status, body = refused(paths.sock, "router.example.org:443")
    assert status == 403 and "private address" in body


def test_a_name_is_connected_at_the_address_that_was_checked(
        paths, start, echo, monkeypatch):
    """The lookup happens once, and its answer is what is dialled. The
    answer here is loopback, which no name may have, so for this one test
    loopback is declared public."""
    monkeypatch.setattr(ng, "address_class", lambda ip: "public")
    looked_up = []

    def resolver(host, port):
        looked_up.append(host)
        return ["127.0.0.1"]

    ng.add_host(paths.allow, f"upstream.test:{echo.port}")
    start(resolver=resolver)
    sock, status = connect(paths.sock, f"Upstream.Test:{echo.port}")
    assert " 200 " in status
    sock.sendall(b"ping")
    assert sock.recv(4) == b"ping"
    sock.close()
    assert looked_up == ["upstream.test"]


def test_many_tunnels_stay_open_at_once(paths, start, echo):
    ng.add_host(paths.allow, f"127.0.0.1:{echo.port}")
    start()
    socks = [connect(paths.sock, f"127.0.0.1:{echo.port}")[0]
             for _ in range(40)]
    for index, sock in enumerate(socks):
        sock.sendall(b"%03d" % index)
    for index, sock in enumerate(reversed(socks)):
        assert sock.recv(3) == b"%03d" % (39 - index)
    for sock in socks:
        sock.close()


def test_plain_http_is_forwarded_as_an_origin_request(paths, start, forge):
    ng.add_host(paths.allow, f"127.0.0.1:{forge.port}")
    start()
    response, text = ask(
        paths.sock, "POST", f"http://127.0.0.1:{forge.port}/a/b?c=d",
        headers={"Proxy-Authorization": "Basic c2VjcmV0",
                 "Proxy-Connection": "keep-alive", "X-Mine": "kept"},
        body=b"payload")
    assert response.status == 200 and text == b"ok payload"
    seen = forge.seen[0]
    assert seen["path"] == "/a/b?c=d"
    assert seen["headers"]["host"] == f"127.0.0.1:{forge.port}"
    assert seen["headers"]["x-mine"] == "kept"
    assert not [k for k in seen["headers"] if k.startswith("proxy-")]

    response, text = ask(paths.sock, "GET", "http://other.example.com/")
    assert response.status == 403
    assert b"sticky-request --net other.example.com" in text
    # Not a proxy request at all.
    assert ask(paths.sock, "GET", "/etc/passwd")[0].status == 400
    assert len(forge.seen) == 1


# ------------------------------------------------------------ the relay --

@pytest.fixture
def relay(paths, start, forge):
    """A gate whose `github.com` is the local forge, with one repository
    to read and one to write, and a credential that is only on this side."""
    ng.add_repo(paths.allow, "github.com", "owner/readonly")
    ng.add_repo(paths.allow, "github.com", "owner/mine", write=True)
    asked = []

    def credential(host, path):
        asked.append((host, path))
        return ("hostuser", "s3cret-token")

    gate = start(upstreams={"github.com": f"http://127.0.0.1:{forge.port}"},
                 credential=credential, resolver=no_lookups)
    gate.asked = asked
    return gate


BASIC = "Basic " + base64.b64encode(b"hostuser:s3cret-token").decode()


def test_the_relay_reads_a_listed_repository(paths, relay, forge):
    forge.reply = lambda request: (
        200, {"Content-Type": "application/x-git-upload-pack-advertisement"},
        b"001e# service=git-upload-pack\n0000")
    response, text = ask(
        paths.sock, "GET",
        "http://git.sticky/github.com/Owner/ReadOnly/info/refs"
        "?service=git-upload-pack", headers={"Git-Protocol": "version=2"})
    assert response.status == 200
    assert text == b"001e# service=git-upload-pack\n0000"
    assert (response.getheader("Content-Type")
            == "application/x-git-upload-pack-advertisement")
    seen = forge.seen[0]
    assert seen["path"] == ("/owner/readonly.git/info/refs"
                            "?service=git-upload-pack")
    assert seen["headers"]["git-protocol"] == "version=2"
    assert seen["headers"]["host"] == f"127.0.0.1:{forge.port}"

    forge.reply = lambda request: (200, {}, b"ok " + request["body"])
    response, text = ask(
        paths.sock, "POST",
        "http://git.sticky/github.com/owner/readonly.git/git-upload-pack",
        headers={"Content-Type": "application/x-git-upload-pack-request"},
        body=b"0032want 0123")
    assert response.status == 200 and text == b"ok 0032want 0123"
    assert forge.seen[1]["path"] == "/owner/readonly.git/git-upload-pack"
    assert denied_lines(paths.denied) == []


def test_the_relay_refuses_a_push_to_a_repository_listed_for_reading(
        paths, relay, forge):
    for method, tail, body in [
            ("GET", "info/refs?service=git-receive-pack", b""),
            ("POST", "git-receive-pack", b"0000PACK")]:
        response, text = ask(
            paths.sock, method,
            f"http://git.sticky/github.com/owner/readonly/{tail}", body=body)
        assert response.status == 403
        assert b"reading only" in text
        assert b"github.com/owner/readonly" in text
    assert forge.seen == []
    assert relay.asked == []               # nor was a credential fetched
    assert [(d["kind"], d["target"], d["write"])
            for d in denied_lines(paths.denied)] == [
        ("repo", "github.com/owner/readonly", True)]

    # The one listed for writing takes the same request.
    response, _ = ask(
        paths.sock, "POST",
        "http://git.sticky/github.com/owner/mine/git-receive-pack",
        body=b"0000PACK")
    assert response.status == 200
    assert forge.seen[0]["path"] == "/owner/mine.git/git-receive-pack"


def test_the_relay_refuses_what_is_not_listed_and_what_is_not_git(
        paths, relay, forge):
    response, text = ask(
        paths.sock, "GET",
        "http://git.sticky/github.com/owner/secret/info/refs"
        "?service=git-upload-pack")
    assert response.status == 403 and b"not an approved repository" in text
    response, _ = ask(
        paths.sock, "GET",
        "http://git.sticky/gitlab.com/owner/readonly/info/refs"
        "?service=git-upload-pack")
    assert response.status == 403
    for method, path in [
            ("GET", "/github.com/owner/readonly/info/refs"),
            ("GET", "/github.com/owner/readonly/objects/info/packs"),
            ("GET", "/github.com/owner/readonly/../mine/info/refs"
                    "?service=git-upload-pack"),
            ("GET", "/api.github.com/user"),
            ("GET", "/")]:
        response, _ = ask(paths.sock, method, "http://git.sticky" + path)
        assert response.status == 404, path
    # And it is not a host to tunnel to.
    assert refused(paths.sock, "git.sticky:443")[0] == 403
    assert forge.seen == []
    assert [(d["kind"], d["target"], d["write"])
            for d in denied_lines(paths.denied)] == [
        ("repo", "github.com/owner/secret", False),
        ("repo", "gitlab.com/owner/readonly", False)]


def test_the_credential_is_the_hosts_and_the_client_never_sees_it(
        paths, relay, forge):
    """What the client sends as a login is dropped, what the host has is
    added, and an upstream that echoes its request back still gives the
    client nothing."""
    forge.reply = lambda request: (
        200, {"X-Echo": request["headers"].get("authorization", ""),
              "Set-Cookie": "session=abc",
              "WWW-Authenticate": 'Basic realm="x"'},
        b"refs")
    url = ("http://git.sticky/github.com/owner/readonly/info/refs"
           "?service=git-upload-pack")
    for _ in range(2):
        response, text = ask(paths.sock, "GET", url, headers={
            "Authorization": "Basic YWdlbnQ6Z3Vlc3M=",
            "Cookie": "mine=1", "X-Forwarded-For": "1.2.3.4",
            "Proxy-Authorization": "Basic YWdlbnQ6Z3Vlc3M="})
        assert response.status == 200 and text == b"refs"
        assert response.getheader("Set-Cookie") is None
        assert response.getheader("WWW-Authenticate") is None
    for seen in forge.seen:
        assert seen["headers"]["authorization"] == BASIC
        assert "cookie" not in seen["headers"]
        assert "x-forwarded-for" not in seen["headers"]
        assert "proxy-authorization" not in seen["headers"]
    # Asked for once, with what `git credential` wants to know.
    assert relay.asked == [("github.com", "owner/readonly.git")]
    # The upstream reflected the header, so this is the one place the
    # secret could be seen - and the header was the upstream's to send.
    # Nothing of ours carries it: not our own refusals, and not the log.
    response, text = ask(paths.sock, "GET",
                         "http://git.sticky/github.com/owner/nope/info/refs"
                         "?service=git-upload-pack")
    assert b"s3cret" not in text and BASIC.encode() not in text
    with open(paths.denied) as handle:
        assert "s3cret" not in handle.read()


def test_no_credential_is_forwarded_anonymously(paths, start, forge):
    ng.add_repo(paths.allow, "github.com", "owner/public")
    start(upstreams={"github.com": f"http://127.0.0.1:{forge.port}"},
          credential=lambda host, path: None)
    response, _ = ask(
        paths.sock, "GET",
        "http://git.sticky/github.com/owner/public/info/refs"
        "?service=git-upload-pack",
        headers={"Authorization": "Bearer agent-made-this-up"})
    assert response.status == 200
    assert "authorization" not in forge.seen[0]["headers"]


def test_a_login_challenge_becomes_a_refusal_and_forgets_the_credential(
        paths, relay, forge):
    forge.reply = lambda request: (
        401, {"WWW-Authenticate": 'Basic realm="GitHub"'}, b"no")
    url = ("http://git.sticky/github.com/owner/readonly/info/refs"
           "?service=git-upload-pack")
    response, text = ask(paths.sock, "GET", url)
    assert response.status == 403
    assert response.getheader("WWW-Authenticate") is None
    assert b"refused the host's credential" in text
    assert b"s3cret" not in text
    ask(paths.sock, "GET", url)
    assert len(relay.asked) == 2           # asked again after the 401


def test_a_redirect_is_handed_back_and_not_followed(paths, relay, forge):
    forge.reply = lambda request: (
        302, {"Location": "https://elsewhere.example.com/x.git/info/refs"},
        b"")
    response, _ = ask(
        paths.sock, "GET",
        "http://git.sticky/github.com/owner/readonly/info/refs"
        "?service=git-upload-pack")
    assert response.status == 302
    assert response.getheader("Location").startswith(
        "https://elsewhere.example.com/")
    assert len(forge.seen) == 1


def test_a_chunked_gzipped_body_arrives_intact(paths, relay, forge):
    # A compressed push cannot be read, so it goes only where every push
    # goes; that is tested further down, and this is about the bytes.
    ng.allow_all(paths.allow, "github.com", "owner/mine")
    forge.reply = lambda request: (200, {}, b"got %d" % len(request["body"]))
    packed = gzip.compress(os.urandom(200_000))
    parts = [packed[i:i + 7001] for i in range(0, len(packed), 7001)]
    response, text = ask(
        paths.sock, "POST",
        "http://git.sticky/github.com/owner/mine/git-receive-pack",
        headers={"Content-Encoding": "gzip", "Expect": "100-continue",
                 "Content-Type": "application/x-git-receive-pack-request"},
        body=parts)
    # http.client reads past the interim 100 on its own.
    assert response.status == 200 and text == b"got %d" % len(packed)
    seen = forge.seen[0]
    assert seen["body"] == packed
    assert seen["headers"]["content-encoding"] == "gzip"
    assert seen["headers"]["transfer-encoding"] == "chunked"

    # The same with a length instead.
    response, text = ask(
        paths.sock, "POST",
        "http://git.sticky/github.com/owner/mine/git-receive-pack",
        body=packed)
    assert text == b"got %d" % len(packed)
    assert forge.seen[1]["body"] == packed
    assert forge.seen[1]["headers"]["content-length"] == str(len(packed))

    # Both at once is how a request is smuggled past a proxy.
    response, _ = ask(
        paths.sock, "POST",
        "http://git.sticky/github.com/owner/mine/git-receive-pack",
        headers={"Content-Length": "5"}, body=[b"hello"])
    assert response.status == 400
    assert len(forge.seen) == 2


def test_a_response_with_no_length_is_streamed_whole(paths, start):
    """An upstream that just writes and hangs up, which is how
    `git http-backend` behind a simple wrapper answers."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    payload = os.urandom(150_000)

    def answer():
        conn, _ = listener.accept()
        head_of(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: x/y\r\n\r\n")
        conn.sendall(payload)
        conn.close()

    threading.Thread(target=answer, daemon=True).start()
    ng.add_repo(paths.allow, "github.com", "o/n")
    port = listener.getsockname()[1]
    start(upstreams={"github.com": f"http://127.0.0.1:{port}/base/"},
          credential=lambda host, path: None)
    response, text = ask(
        paths.sock, "GET",
        "http://git.sticky/github.com/o/n/info/refs?service=git-upload-pack")
    assert response.getheader("Transfer-Encoding") == "chunked"
    assert text == payload
    listener.close()


# --------------------------------------------------------------- pushes --

Z, A, B = "0" * 40, "a" * 40, "b" * 40
CAPS = "report-status side-band-64k agent=git/2.39"
PACK = b"PACK" + os.urandom(5000)


def pkt(payload) -> bytes:
    if isinstance(payload, str):
        payload = payload.encode()
    return b"%04x%s" % (len(payload) + 4, payload)


def push_body(commands, caps=CAPS, pack=PACK) -> bytes:
    """A receive-pack request as git writes one: the first command carries
    the capabilities after a NUL, a flush ends the list, the pack
    follows."""
    out = b""
    for index, (old, new, ref) in enumerate(commands):
        extra = "\0" + caps if index == 0 else ""
        out += pkt(f"{old} {new} {ref}{extra}\n")
    return out + b"0000" + pack


def report(*lines, band=True) -> bytes:
    """What receive-pack answers: `unpack ok`, then a line for each ref."""
    inner = b"".join(pkt(line + "\n") for line in ("unpack ok", *lines))
    inner += b"0000"
    if not band:
        return inner
    return pkt(b"\x02Resolving deltas\n") + pkt(b"\x01" + inner) + b"0000"


def test_the_commands_of_a_push_are_read_and_nothing_after_them():
    body = push_body([(Z, A, "refs/heads/new"), (A, B, "refs/heads/main"),
                      (B, Z, "refs/tags/v1")])
    head = ng.parse_push_head(body)
    assert head.commands == [(Z, A, "refs/heads/new"),
                             (A, B, "refs/heads/main"),
                             (B, Z, "refs/tags/v1")]
    assert [ng.push_action(c) for c in head.commands] == [
        "create", "update", "delete"]
    assert "side-band-64k" in head.capabilities
    assert "report-status" in head.capabilities
    assert body[head.length:] == PACK
    # Not there yet, at every length short of the flush.
    for cut in range(head.length):
        assert ng.parse_push_head(body[:cut]) is None, cut
    assert ng.parse_push_head(body[:head.length]) == head

    # A push of nothing, which git sends first to see if it will be let in.
    assert ng.parse_push_head(b"0000") == ([], frozenset(), 4)
    # No capabilities, no newline, sha256, and a shallow line in front.
    long = "c" * 64
    odd = (pkt(f"shallow {A}\n") + pkt(f"{'0' * 64} {long} refs/heads/x")
           + b"0000")
    assert ng.parse_push_head(odd).commands == [
        ("0" * 64, long, "refs/heads/x")]
    # Push options come after the flush and are not ours to read.
    options = push_body([(Z, A, "refs/heads/x")], caps=CAPS + " push-options",
                        pack=pkt("ci.skip") + b"0000" + PACK)
    head = ng.parse_push_head(options)
    assert "push-options" in head.capabilities and len(head.commands) == 1


@pytest.mark.parametrize("body", [
    b"PACK\x00\x00\x00\x02",                          # no commands at all
    b"zzzz",
    b"0001",                                           # a v2 delimiter
    pkt("push-cert\0report-status\n") + b"0000",      # a signed push
    pkt(f"{Z} {A}\n") + b"0000",                       # no ref
    pkt(f"{Z} {A} refs/heads/a b\n") + b"0000",        # a space in the ref
    pkt(f"{Z} {A} refs/heads/a\x07\n") + b"0000",      # a control character
    pkt(f"{Z} {Z} refs/heads/a\n") + b"0000",          # neither old nor new
    pkt(f"{Z} {'a' * 39} refs/heads/a\n") + b"0000",   # not an object id
    pkt(f"{Z} {'c' * 64} refs/heads/a\n") + b"0000",   # two hash lengths
    pkt(f"{Z} {A} refs/heads/a\n")
    + pkt(f"{Z} {A} refs/heads/b\0report-status\n") + b"0000",
    pkt(f"{Z} {A} refs/heads/a\n") + pkt(f"shallow {A}\n") + b"0000",
    pkt(b"\xff\xfe " + A.encode() + b" refs/heads/a\n") + b"0000",
])
def test_a_push_that_is_not_one_is_an_error_and_not_a_guess(body):
    with pytest.raises(ValueError):
        ng.parse_push_head(body)


def test_which_refs_a_pattern_covers():
    assert ng.ref_matches("refs/heads/main", "refs/heads/main")
    assert not ng.ref_matches("refs/heads/main", "refs/heads/Main")
    assert not ng.ref_matches("refs/heads/main", "refs/heads/main2")
    assert ng.ref_matches("refs/tags/*", "refs/tags/v1/rc")
    assert not ng.ref_matches("refs/tags/*", "refs/tags")
    assert ng.ref_matches("refs/heads/release-*", "refs/heads/release-2")
    assert not ng.ref_matches("refs/heads/release-*", "refs/heads/main")
    for good in ("refs/heads/main", "refs/tags/*", "refs/heads/rel-*",
                 "refs/*"):
        assert ng.valid_ref_pattern(good), good
    for bad in ("main", "*", "refs/*/main", "refs/heads/a b", "", None,
                "refs/heads/a..b", "heads/main"):
        assert not ng.valid_ref_pattern(bad), bad


PLAIN = {"host": "h", "path": "o/n", "write": True}


@pytest.mark.parametrize("entry, created, command, held", [
    # A new branch is the agent's own from the start.
    (PLAIN, [], (Z, A, "refs/heads/work"), None),
    # A branch that was there is not: moving it, deleting it.
    (PLAIN, [], (A, B, "refs/heads/main"), "update"),
    (PLAIN, [], (A, Z, "refs/heads/main"), "delete"),
    # One this relay made can be moved and deleted.
    (PLAIN, ["refs/heads/work"], (A, B, "refs/heads/work"), None),
    (PLAIN, ["refs/heads/work"], (A, Z, "refs/heads/work"), None),
    (PLAIN, ["refs/heads/work"], (A, B, "refs/heads/work2"), "update"),
    # Tags and every other namespace, whatever is done to them.
    (PLAIN, [], (Z, A, "refs/tags/v1"), "create"),
    (PLAIN, [], (A, B, "refs/tags/v1"), "update"),
    (PLAIN, [], (A, Z, "refs/tags/v1"), "delete"),
    (PLAIN, [], (Z, A, "refs/notes/commits"), "create"),
    (PLAIN, [], (Z, A, "refs/pull/1/head"), "create"),
    (PLAIN, [], (Z, A, "HEAD"), "create"),
    # "Created" is a list of branches; a tag does not get in by being on it.
    (PLAIN, ["refs/tags/v1"], (A, B, "refs/tags/v1"), "update"),
    # What the user approved, by name and by pattern.
    ({**PLAIN, "refs": ["refs/heads/main"]}, [],
     (A, B, "refs/heads/main"), None),
    ({**PLAIN, "refs": ["refs/heads/main"]}, [],
     (A, Z, "refs/heads/main"), None),
    ({**PLAIN, "refs": ["refs/heads/main"]}, [],
     (A, B, "refs/heads/dev"), "update"),
    ({**PLAIN, "refs": ["refs/tags/*"]}, [], (Z, A, "refs/tags/v1"), None),
    ({**PLAIN, "refs": ["refs/tags/*"]}, [],
     (A, B, "refs/heads/main"), "update"),
    ({**PLAIN, "all": True}, [], (A, Z, "refs/heads/main"), None),
    ({**PLAIN, "all": True}, [], (Z, A, "refs/anything/at/all"), None),
    (None, [], (A, B, "refs/heads/main"), "update"),
])
def test_what_a_push_may_do_without_asking(entry, created, command, held):
    got = ng.push_held(entry, created, [ng.PushCommand(*command)])
    assert got == ([(command[2], held)] if held else [])


def test_one_held_ref_does_not_hide_behind_the_others():
    commands = [ng.PushCommand(Z, A, "refs/heads/work"),
                ng.PushCommand(A, B, "refs/heads/main"),
                ng.PushCommand(Z, A, "refs/tags/v1")]
    assert ng.push_held(PLAIN, [], commands) == [
        ("refs/heads/main", "update"), ("refs/tags/v1", "create")]
    lines = ng.push_refusal("h/o/n", ng.push_held(PLAIN, [], commands))
    text = "\n".join(lines)
    assert "update refs/heads/main" in text
    assert "create tag refs/tags/v1" in text
    assert "sticky-request --push-ref h/o/n:refs/heads/main" in text
    assert "sticky-request --push-ref h/o/n:refs/tags/v1" in text
    assert "sticky-request --push-all h/o/n" in text
    assert "refs/heads/work" not in text


def test_the_answer_to_a_push_is_read_ref_by_ref():
    answer = report("ok refs/heads/a", "ng refs/heads/b hook declined",
                    "ok refs/heads/c")
    assert ng.parse_push_report(answer, True) == {"refs/heads/a",
                                                  "refs/heads/c"}
    plain = report("ok refs/heads/a", band=False)
    assert ng.parse_push_report(plain, False) == {"refs/heads/a"}
    # A ref the far end stored under another name is not the one asked for.
    renamed = report("ok refs/for/main", "option refname refs/pull/1/head",
                     "ok refs/heads/a", band=False)
    assert ng.parse_push_report(renamed, False) == {"refs/heads/a"}
    failed = (pkt("unpack index-pack failed\n")
              + pkt("ok refs/heads/a\n") + b"0000")
    assert ng.parse_push_report(failed, False) == set()
    for junk in (b"", b"<html>", answer[:-9], plain[:7]):
        assert ng.parse_push_report(junk, True) == set()
        assert ng.parse_push_report(junk, False) == set()

    # And ours is one git would read the same way.
    head = ng.parse_push_head(push_body([(A, B, "refs/heads/main"),
                                         (Z, A, "refs/heads/x")]))
    ours = ng.push_report(head, [("refs/heads/main", "update")], ["sticky"])
    assert ng.parse_push_report(ours, True) == set()
    assert b"ng refs/heads/main held for approval\n" in ours
    assert b"ng refs/heads/x not pushed" in ours
    assert pkt(b"\x02sticky\n") in ours


def test_approved_refs_are_kept_by_everything_that_edits_the_list(paths):
    # A list from before there were such things still reads the same.
    old = {"hosts": [], "repos": [{"host": "github.com", "path": "o/n",
                                   "write": True}]}
    ng.save_allowlist(paths.allow, old)
    assert ng.load_allowlist(paths.allow) == old

    assert ng.allow_ref(paths.allow, "github.com", "O/N.git",
                        "refs/heads/main")
    assert not ng.allow_ref(paths.allow, "github.com", "o/n",
                            "refs/heads/main")
    assert ng.allow_ref(paths.allow, "github.com", "o/n", "refs/tags/*")
    assert ng.allow_all(paths.allow, "github.com", "o/n")
    assert not ng.allow_all(paths.allow, "github.com", "o/n")
    # Editing something else leaves them alone.
    ng.add_host(paths.allow, "example.com")
    assert not ng.add_repo(paths.allow, "github.com", "o/n", write=True)
    ng.add_repo(paths.allow, "github.com", "other/one")
    with open(paths.allow) as handle:
        assert json.load(handle)["repos"] == [
            {"host": "github.com", "path": "o/n", "write": True,
             "refs": ["refs/heads/main", "refs/tags/*"], "all": True},
            {"host": "github.com", "path": "other/one", "write": False}]

    assert ng.allow_all(paths.allow, "github.com", "o/n", on=False)
    assert not ng.allow_all(paths.allow, "github.com", "o/n", on=False)
    assert ng.disallow_ref(paths.allow, "github.com", "o/n", "refs/tags/*")
    assert not ng.disallow_ref(paths.allow, "github.com", "o/n", "refs/x")
    assert ng.load_allowlist(paths.allow)["repos"][0] == {
        "host": "github.com", "path": "o/n", "write": True,
        "refs": ["refs/heads/main"]}

    # Approving a push to a repository lists it, writable.
    assert ng.allow_ref(paths.allow, "gitlab.com", "g/r", "refs/heads/dev")
    assert ng.repo_allowed(ng.load_allowlist(paths.allow)["repos"],
                           "gitlab.com", "g/r", write=True)
    assert ng.allow_all(paths.allow, "github.com", "other/one")
    assert ng.find_repo(ng.load_allowlist(paths.allow)["repos"],
                        "github.com", "other/one")["write"] is True
    with pytest.raises(ValueError):
        ng.allow_ref(paths.allow, "github.com", "o/n", "main")
    # What is not a pattern is dropped on reading, not trusted.
    ng.save_allowlist(paths.allow, {"repos": [{
        "host": "h.example", "path": "o/n", "write": True, "all": "yes",
        "refs": ["refs/heads/ok", "*", 7, "refs/a b", "refs/heads/ok"]}]})
    assert ng.load_allowlist(paths.allow)["repos"] == [{
        "host": "h.example", "path": "o/n", "write": True,
        "refs": ["refs/heads/ok"]}]


def test_the_branches_the_relay_made_are_kept_in_a_file(paths):
    state = paths.allow + ".created"
    assert ng.created_refs(state, "github.com", "o/n") == set()
    ng.update_created(state, "GitHub.com", "O/N.git",
                      add=["refs/heads/b", "refs/heads/a"])
    ng.update_created(state, "github.com", "other/r", add=["refs/heads/z"])
    assert ng.created_refs(state, "github.com", "o/n") == {
        "refs/heads/a", "refs/heads/b"}
    ng.update_created(state, "github.com", "o/n", remove=["refs/heads/a"])
    ng.update_created(state, "github.com", "other/r",
                      remove=["refs/heads/z"])
    with open(state) as handle:
        assert json.load(handle) == {"github.com/o/n": ["refs/heads/b"]}
    with open(state, "w") as handle:
        handle.write("[1, 2")
    assert ng.created_refs(state, "github.com", "o/n") == set()


PUSH_URL = "http://git.sticky/github.com/owner/mine/git-receive-pack"


def ref_denials(path):
    return [(d["target"], d["action"], d["reason"])
            for d in denied_lines(path) if d["kind"] == "ref"]


def test_a_held_push_is_answered_as_git_would_and_never_sent(
        paths, relay, forge):
    body = push_body([(Z, A, "refs/heads/work"), (A, B, "refs/heads/main"),
                      (Z, B, "refs/tags/v1")])
    for sent in (body, [body[i:i + 97] for i in range(0, len(body), 97)]):
        response, text = ask(paths.sock, "POST", PUSH_URL, body=sent)
        assert response.status == 200
        assert (response.getheader("Content-Type")
                == "application/x-git-receive-pack-result")
        assert ng.parse_push_report(text, True) == set()
        for line in (b"ng refs/heads/main held for approval\n",
                     b"ng refs/tags/v1 held for approval\n",
                     b"ng refs/heads/work not pushed",
                     b"\x02sticky:   update refs/heads/main\n",
                     b"\x02sticky:   create tag refs/tags/v1\n",
                     b"sticky-request --push-ref "
                     b"github.com/owner/mine:refs/heads/main\n",
                     b"sticky-request --push-all github.com/owner/mine\n"):
            assert line in text, line
    assert forge.seen == [] and relay.asked == []
    assert ref_denials(paths.denied) == [
        ("github.com/owner/mine:refs/heads/main", "update", "not-approved"),
        ("github.com/owner/mine:refs/tags/v1", "create", "not-approved")]
    assert all(d["write"] for d in denied_lines(paths.denied))

    # Approval is read back out of the log: one ref, then everything.
    def left():
        return [d["target"].rpartition(":")[2] for d in ng.recent_denials(
            paths.denied, allowlist=ng.load_allowlist(paths.allow))]

    assert sorted(left()) == ["refs/heads/main", "refs/tags/v1"]
    ng.allow_ref(paths.allow, "github.com", "owner/mine", "refs/heads/main")
    assert left() == ["refs/tags/v1"]
    ng.allow_all(paths.allow, "github.com", "owner/mine")
    assert left() == []


def test_a_client_that_did_not_ask_for_a_report_gets_a_403(
        paths, relay, forge):
    body = push_body([(A, Z, "refs/heads/main")], caps="delete-refs")
    response, text = ask(paths.sock, "POST", PUSH_URL, body=body)
    assert response.status == 403
    assert text.count(b"\n") == 1
    assert b"delete refs/heads/main" in text
    assert b"--push-ref github.com/owner/mine:refs/heads/main" in text
    assert forge.seen == []
    assert ref_denials(paths.denied)[0][1] == "delete"


def test_an_allowed_push_goes_on_whole_and_its_new_branch_is_remembered(
        paths, relay, forge):
    """The part that was read to decide is sent on with the rest, byte for
    byte, however the body was cut up on the way in."""
    state = paths.allow + ".created"
    forge.reply = lambda request: (200, {}, report("ok refs/heads/work"))
    body = push_body([(Z, A, "refs/heads/work")],
                     pack=b"PACK" + os.urandom(150_000))
    response, text = ask(paths.sock, "POST", PUSH_URL,
                         body=[body[i:i + 13] for i in range(0, 299, 13)]
                         + [body[299:]])
    assert response.status == 200 and text == report("ok refs/heads/work")
    assert forge.seen[0]["body"] == body
    assert forge.seen[0]["headers"]["authorization"] == BASIC
    assert ng.created_refs(state, "github.com", "owner/mine") == {
        "refs/heads/work"}

    # Its own branch now: moved (forced or not - there is no telling).
    update = push_body([(A, B, "refs/heads/work")])
    response, _ = ask(paths.sock, "POST", PUSH_URL, body=update)
    assert response.status == 200 and forge.seen[1]["body"] == update
    assert len(forge.seen[1]["headers"]["content-length"]) > 0

    # The far end said no: a branch that was not made is not remembered.
    forge.reply = lambda request: (
        200, {}, report("ng refs/heads/other already exists"))
    ask(paths.sock, "POST", PUSH_URL,
        body=push_body([(Z, A, "refs/heads/other")]))
    forge.reply = lambda request: (500, {}, report("ok refs/heads/third"))
    ask(paths.sock, "POST", PUSH_URL,
        body=push_body([(Z, A, "refs/heads/third")]))
    assert ng.created_refs(state, "github.com", "owner/mine") == {
        "refs/heads/work"}
    _, text = ask(paths.sock, "POST", PUSH_URL,
                  body=push_body([(A, B, "refs/heads/other")]))
    assert b"ng refs/heads/other held for approval" in text
    assert len(forge.seen) == 4

    # Deleted, and so no longer anybody's.
    forge.reply = lambda request: (200, {}, report("ok refs/heads/work"))
    ask(paths.sock, "POST", PUSH_URL,
        body=push_body([(B, Z, "refs/heads/work")]))
    assert len(forge.seen) == 5
    assert ng.created_refs(state, "github.com", "owner/mine") == set()
    assert not os.path.exists(paths.denied) or ref_denials(paths.denied) == [
        ("github.com/owner/mine:refs/heads/other", "update", "not-approved")]


def test_what_the_relay_made_is_still_known_after_a_restart(
        paths, relay, forge, start):
    forge.reply = lambda request: (200, {}, report("ok refs/heads/work"))
    ask(paths.sock, "POST", PUSH_URL,
        body=push_body([(Z, A, "refs/heads/work")]))
    relay.stop()
    start(upstreams={"github.com": f"http://127.0.0.1:{forge.port}"},
          credential=lambda host, path: None)
    response, _ = ask(paths.sock, "POST", PUSH_URL,
                      body=push_body([(A, Z, "refs/heads/work")]))
    assert response.status == 200 and len(forge.seen) == 2
    assert ref_denials(paths.denied) == []


def test_a_push_that_cannot_be_read_goes_only_where_everything_goes(
        paths, relay, forge):
    plain = push_body([(Z, A, "refs/heads/work")])
    cases = [
        ({"Content-Encoding": "gzip"}, gzip.compress(plain), b"compressed"),
        ({}, b"this is not a push", b"packet format"),
        ({}, pkt("push-cert\0report-status\n") + b"0000", b"signed push"),
        ({}, plain[:60], b"ends before"),
        ({}, b"".join(pkt(f"{Z} {A} refs/heads/b{n:07d}\n")
                      for n in range(11_000)), b"too many refs"),
    ]
    for headers, body, why in cases:
        response, text = ask(paths.sock, "POST", PUSH_URL, headers=headers,
                             body=body)
        assert response.status == 403, why
        assert why in text and b"cannot check it" in text
        assert b"sticky-request --push-all github.com/owner/mine" in text
    # Push options are readable, and are still not a change to a ref.
    response, text = ask(
        paths.sock, "POST", PUSH_URL,
        body=push_body([(Z, A, "refs/heads/work")],
                       caps=CAPS + " push-options",
                       pack=pkt("merge_request.create") + b"0000" + PACK))
    assert response.status == 200
    assert b"push options" in text
    assert b"ng refs/heads/work held for approval" in text
    assert forge.seen == []
    assert set(ref_denials(paths.denied)) == {
        ("github.com/owner/mine:*", "update", "unreadable-push")}

    ng.allow_all(paths.allow, "github.com", "owner/mine")
    assert ng.recent_denials(
        paths.denied, allowlist=ng.load_allowlist(paths.allow)) == []
    for headers, body, _ in cases[:3]:
        response, _ = ask(paths.sock, "POST", PUSH_URL, headers=headers,
                          body=body)
        assert response.status == 200
        assert forge.seen[-1]["body"] == body
    assert len(forge.seen) == 3


# ----------------------------------------- the forwarder and the server --

@pytest.fixture
def forwarder(paths, short_tmp):
    """The in-container script, run as the file it will be, on a port the
    system picks."""
    script = os.path.join(short_tmp, "sticky-netfwd")
    with open(script, "w") as handle:
        handle.write(ng.FORWARDER_SCRIPT)
    process = subprocess.Popen([sys.executable, script, paths.sock, "0"],
                               stdout=subprocess.PIPE, text=True)
    line = process.stdout.readline()
    assert line.startswith("listening on 127.0.0.1:"), line
    yield int(line.rsplit(":", 1)[1])
    process.terminate()
    assert process.wait(timeout=5) == 0
    process.stdout.close()


def test_the_forwarder_script_is_python_any_container_has():
    compile(ng.FORWARDER_SCRIPT, "sticky-netfwd", "exec")
    assert ng.FORWARDER_SCRIPT.startswith("#!/usr/bin/env python3\n")
    assert "sticky_chat" not in ng.FORWARDER_SCRIPT.replace(
        "sticky-chat", "")


def test_the_forwarder_carries_tcp_to_the_socket_end_to_end(
        paths, start, echo, forwarder):
    ng.add_host(paths.allow, f"127.0.0.1:{echo.port}")
    start()
    sock = socket.create_connection(("127.0.0.1", forwarder), timeout=10)
    sock.sendall(f"CONNECT 127.0.0.1:{echo.port} HTTP/1.1\r\n\r\n".encode())
    assert b" 200 " in head_of(sock)
    sock.sendall(b"through three hops")
    got = b""
    while len(got) < 18:
        got += sock.recv(100)
    assert got == b"through three hops"
    sock.shutdown(socket.SHUT_WR)
    tail = b""
    while True:
        piece = sock.recv(100)
        if not piece:
            break
        tail += piece
    assert tail == b"|done"
    sock.close()

    # A refusal comes back through it whole, too.
    sock = socket.create_connection(("127.0.0.1", forwarder), timeout=10)
    sock.sendall(b"CONNECT nope.example.com:443 HTTP/1.1\r\n\r\n")
    response = http.client.HTTPResponse(sock)
    response.begin()
    assert response.status == 403
    assert b"sticky-request --net nope.example.com" in response.read()
    sock.close()


def wait_for(condition, seconds=10.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_serve_takes_over_a_dead_socket_is_private_and_stops_on_sigterm(
        paths, echo):
    # What a gate that was killed leaves behind: a socket nobody answers.
    dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead.bind(paths.sock)
    dead.close()
    assert os.path.exists(paths.sock)
    ng.add_host(paths.allow, f"127.0.0.1:{echo.port}")

    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    process = subprocess.Popen(
        [sys.executable, "-m", "sticky_chat.netgate",
         paths.sock, paths.allow, paths.denied],
        env=env, stderr=subprocess.PIPE, text=True)
    try:
        def answering():
            try:
                dial(paths.sock).close()
                return True
            except OSError:
                return False

        assert wait_for(answering), "the gate never came up"
        assert stat.S_IMODE(os.lstat(paths.sock).st_mode) == 0o600
        sock, status = connect(paths.sock, f"127.0.0.1:{echo.port}")
        assert " 200 " in status
        assert refused(paths.sock, "x.example.com:443")[0] == 403

        # A second gate on the same socket says so and leaves it alone.
        second = subprocess.run(
            [sys.executable, "-m", "sticky_chat.netgate",
             paths.sock, paths.allow], env=env, capture_output=True,
            text=True, timeout=20)
        assert second.returncode == 1
        assert "already listening" in second.stderr
        assert answering()

        # SIGTERM with a tunnel still open: out cleanly, socket removed.
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 0
        assert not os.path.exists(paths.sock)
        sock.close()
    finally:
        if process.poll() is None:
            process.kill()
        process.stderr.close()
    assert denied_lines(paths.denied)[0]["target"] == "x.example.com"


def test_a_file_that_is_not_a_socket_is_not_removed(paths):
    with open(paths.sock, "w") as handle:
        handle.write("precious")
    with pytest.raises(OSError):
        ng.listen_unix(paths.sock)
    with open(paths.sock) as handle:
        assert handle.read() == "precious"


# ------------------------------------------------------------- real git --

class Backend(http.server.ThreadingHTTPServer):
    """`git http-backend` behind the smallest CGI wrapper that will do:
    the request becomes an environment and a stdin, and what the program
    prints is the answer."""

    daemon_threads = True

    def __init__(self, root):
        self.root = root
        self.authorizations = []
        self.pushes = 0
        self.chunked = 0
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.port = self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.server.authorizations.append(
                self.headers.get("Authorization"))
            body = read_body(self)
            # A lone flush is git knocking, not a push.
            if (self.path.endswith("/git-receive-pack")
                    and body != b"0000"):
                self.server.pushes += 1
                self.server.chunked += "chunked" in self.headers.get(
                    "Transfer-Encoding", "")
            path, _, query = self.path.partition("?")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "GIT_PROJECT_ROOT": self.server.root,
                "GIT_HTTP_EXPORT_ALL": "1",
                "GIT_CONFIG_NOSYSTEM": "1",
                "HOME": self.server.root,
                "REQUEST_METHOD": self.command,
                "PATH_INFO": path,
                "QUERY_STRING": query,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(body)),
                "REMOTE_ADDR": "127.0.0.1",
                "GATEWAY_INTERFACE": "CGI/1.1",
            }
            for name in ("Content-Encoding", "Git-Protocol"):
                if self.headers.get(name):
                    env["HTTP_" + name.upper().replace("-", "_")] = (
                        self.headers[name])
            done = subprocess.run(["git", "http-backend"], input=body,
                                  env=env, capture_output=True)
            head, _, out = done.stdout.partition(b"\r\n\r\n")
            status = 200
            headers = []
            for line in head.decode("latin-1").split("\r\n"):
                name, _, value = line.partition(":")
                if name.lower() == "status":
                    status = int(value.split()[0])
                elif name:
                    headers.append((name, value.strip()))
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(out)
            self.close_connection = True

        do_POST = do_GET


def git_works() -> bool:
    if shutil.which("git") is None:
        return False
    done = subprocess.run(["git", "http-backend"], capture_output=True,
                          env={"PATH": os.environ.get("PATH", ""),
                               "REQUEST_METHOD": "GET",
                               "GIT_PROJECT_ROOT": "/nonexistent",
                               "PATH_INFO": "/x/info/refs"})
    return b"Status:" in done.stdout


@pytest.mark.skipif(not git_works(),
                    reason="needs git with its http-backend")
def test_a_real_clone_and_real_pushes_through_everything(
        paths, start, forwarder, tmp_path):
    """git -> the forwarder's TCP port -> the unix socket -> the relay ->
    `git http-backend`. The sandbox's git is given nothing but what
    `git_config` and `proxy_env` say, and asks for an ordinary
    https://github.com URL.

    Then the pushes, in the order an agent would meet them: its own new
    branch goes, and goes again forced; the branch that was there before
    it, and a tag, are held until somebody says yes."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        ng.git_config(["github.com"])
        + "[user]\n\tname = Test\n\temail = test@example.invalid\n"
        # Above this size git sends the pack chunked instead of with a
        # length; small, so the push below is one that does.
        + "[http]\n\tpostBuffer = 65536\n[init]\n\tdefaultBranch = main\n")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           **ng.proxy_env(forwarder)}

    def git(*args, cwd=None, check=True):
        done = subprocess.run(["git", *args], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=120)
        if check and done.returncode != 0:
            raise AssertionError(f"git {args}: {done.stderr}")
        return done

    root = tmp_path / "root"
    bare = root / "owner" / "name.git"
    bare.mkdir(parents=True)
    git("init", "--bare", "-q", str(bare))
    git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
    git("config", "http.receivepack", "true", cwd=bare)
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", cwd=seed)
    git("checkout", "-q", "-b", "main", cwd=seed, check=False)
    (seed / "README").write_text("hello from the forge\n")
    git("add", "README", cwd=seed)
    git("commit", "-q", "-m", "first", cwd=seed)
    git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=seed)
    first = git("rev-parse", "refs/heads/main", cwd=bare).stdout.strip()

    backend = Backend(str(root))
    options = {"upstreams": {"github.com":
                             f"http://127.0.0.1:{backend.port}"},
               "credential": lambda host, path: ("hostuser", "s3cret-token"),
               "resolver": no_lookups}
    gate = start(**options)
    target = "github.com/owner/name"

    def at(ref):
        done = git("rev-parse", "-q", "--verify", ref, cwd=bare, check=False)
        return done.stdout.strip()

    def held(*args):
        """A push that must be held: nothing reaches the forge, and git
        says so in words. Returns what git printed."""
        before = backend.pushes
        done = git("push", *args, cwd=clone, check=False)
        assert done.returncode != 0, done.stderr
        assert backend.pushes == before
        assert "is held for the user's approval" in done.stderr
        assert "[remote rejected]" in done.stderr
        return done.stderr

    try:
        # Not on the list yet: refused, and the refusal is on record.
        clone = tmp_path / "clone"
        failed = git("clone", "-q", "https://github.com/owner/name",
                     str(clone), check=False)
        assert failed.returncode != 0 and "403" in failed.stderr
        assert backend.authorizations == []

        ng.add_repo(paths.allow, "github.com", "owner/name")
        git("clone", "-q", "https://github.com/owner/name", str(clone))
        assert (clone / "README").read_text() == "hello from the forge\n"
        assert set(backend.authorizations) == {BASIC}
        # The remote is still the ordinary URL; nothing of ours is in it.
        assert "https://github.com/owner/name" in (
            clone / ".git" / "config").read_text()

        def commit(name, size=100):
            (clone / name).write_bytes(os.urandom(size))
            git("add", name, cwd=clone)
            git("commit", "-q", "-m", name, cwd=clone)
            return git("rev-parse", "HEAD", cwd=clone).stdout.strip()

        # Listed for reading: no push of any kind, by the URL alone.
        git("checkout", "-q", "-b", "agent", cwd=clone)
        work = commit("big.bin", 300_000)
        pushed = git("push", "origin", "agent", cwd=clone, check=False)
        assert pushed.returncode != 0 and "403" in pushed.stderr
        assert ("repo", target, True) in [
            (d["kind"], d["target"], d["write"])
            for d in denied_lines(paths.denied)]

        # Listed for writing, with nothing restarted: a new branch goes -
        # a pack too big for one buffer, so git sends it chunked.
        ng.add_repo(paths.allow, "github.com", "owner/name", write=True)
        git("push", "origin", "agent", cwd=clone)
        assert at("refs/heads/agent") == work
        assert backend.chunked == 1
        assert ng.created_refs(gate.created_path, "github.com",
                               "owner/name") == {"refs/heads/agent"}

        # The branch is the relay's own, and still is after a restart: it
        # is pushed to again, and then rewritten and forced.
        gate.stop()
        gate = start(**options)
        more = commit("more")
        git("push", "origin", "agent", cwd=clone)
        assert at("refs/heads/agent") == more
        git("commit", "-q", "--amend", "-m", "rewritten", cwd=clone)
        forced = git("rev-parse", "HEAD", cwd=clone).stdout.strip()
        git("push", "--force", "origin", "agent", cwd=clone)
        assert at("refs/heads/agent") == forced
        assert ref_denials(paths.denied) == []

        # The branch that was there before the agent was: held.
        git("checkout", "-q", "main", cwd=clone)
        second = commit("on-main")
        said = held("origin", "main")
        assert "remote: sticky:   update refs/heads/main" in said
        assert (f"sticky-request --push-ref {target}:refs/heads/main"
                in said)
        assert f"sticky-request --push-all {target}" in said
        assert "main -> main (held for approval)" in said
        said = held("origin", ":main")
        assert "remote: sticky:   delete refs/heads/main" in said
        git("tag", "v1", cwd=clone)
        said = held("origin", "v1")
        assert "remote: sticky:   create tag refs/tags/v1" in said
        # One held ref holds the whole push, the agent's own branch too.
        git("branch", "-q", "side", cwd=clone)
        said = held("origin", "side", "main")
        assert "side -> side (not pushed: another ref" in said
        assert at("refs/heads/main") == first
        assert at("refs/heads/side") == "" and at("refs/tags/v1") == ""
        assert ref_denials(paths.denied) == [
            (f"{target}:refs/heads/main", "update", "not-approved"),
            (f"{target}:refs/heads/main", "delete", "not-approved"),
            (f"{target}:refs/tags/v1", "create", "not-approved")]

        # "Create" is a claim, and the forge holds the client to it: a
        # push that says main is new, written by hand because git itself
        # would not, is let through by the relay and refused at the far
        # end - so creating is not a way to overwrite.
        empty = b"PACK" + struct.pack(">II", 2, 0)
        empty += hashlib.sha1(empty).digest()
        response, text = ask(
            paths.sock, "POST",
            f"http://git.sticky/{target}/git-receive-pack",
            headers={"Content-Type":
                     "application/x-git-receive-pack-request"},
            body=push_body([(Z, forced, "refs/heads/main")],
                           caps="report-status", pack=empty))
        assert response.status == 200 and b"ng refs/heads/main" in text
        assert at("refs/heads/main") == first
        assert ng.created_refs(gate.created_path, "github.com",
                               "owner/name") == {"refs/heads/agent"}
        held("origin", "main")

        # Approved by name, with nothing restarted: the same push.
        ng.allow_ref(paths.allow, "github.com", "owner/name",
                     "refs/heads/main")
        git("push", "origin", "main", cwd=clone)
        assert at("refs/heads/main") == second
        waiting = ng.recent_denials(
            paths.denied, allowlist=ng.load_allowlist(paths.allow))
        assert [(d["kind"], d["target"]) for d in waiting] == [
            ("ref", f"{target}:refs/heads/v1".replace("heads", "tags"))]
        held("origin", "v1")

        # Its own branch can be deleted, and is then nobody's.
        git("push", "origin", ":agent", cwd=clone)
        assert at("refs/heads/agent") == ""
        assert ng.created_refs(gate.created_path, "github.com",
                               "owner/name") == set()

        # Everything, for this repository: the tag, and a forced main.
        ng.allow_all(paths.allow, "github.com", "owner/name")
        git("push", "origin", "v1", cwd=clone)
        assert at("refs/tags/v1") == second
        git("commit", "-q", "--amend", "-m", "main rewritten", cwd=clone)
        git("push", "--force", "origin", "main", "side", cwd=clone)
        assert at("refs/heads/main") == git(
            "rev-parse", "HEAD", cwd=clone).stdout.strip()
        assert ng.recent_denials(
            paths.denied, allowlist=ng.load_allowlist(paths.allow)) == []
        # The ssh spelling of the same repository goes the same way.
        assert second in git("ls-remote", "git@github.com:owner/name.git",
                             cwd=clone).stdout
    finally:
        backend.shutdown()
        backend.server_close()
    with open(paths.denied) as handle:
        assert "s3cret" not in handle.read()


# ------------------------------------------------------------ the ssh way --

def test_the_ssh_command_is_fixed_but_for_checked_names(monkeypatch):
    monkeypatch.setenv("GIT_SSH", "/tmp/evil")
    monkeypatch.setenv("GIT_SSH_COMMAND", "evil --flag")
    monkeypatch.setenv("GIT_DIR", "/somewhere/.git")
    monkeypatch.setenv("GIT_PROTOCOL", "version=9")
    argv, env = ng.ssh_command("github.com", "owner/name", "git-upload-pack")
    assert argv == ["ssh", "-T", "-o", "BatchMode=yes",
                    "-o", f"ConnectTimeout={int(ng.CONNECT_TIMEOUT)}",
                    "--", "git@github.com",
                    "git-upload-pack 'owner/name.git'"]
    assert [name for name in env if name.startswith("GIT_")] == []
    assert env["PATH"] == os.environ["PATH"]

    argv, env = ng.ssh_command("github.com", "owner/name",
                               "git-receive-pack", "version=2")
    assert argv[-3:] == ["--", "git@github.com",
                         "git-receive-pack 'owner/name.git'"]
    assert argv[argv.index("--") - 2:argv.index("--")] == [
        "-o", "SendEnv=GIT_PROTOCOL"]
    assert [(k, v) for k, v in env.items() if k.startswith("GIT_")] == [
        ("GIT_PROTOCOL", "version=2")]
    # No protocol asked for is no variable, not an empty one.
    assert "GIT_PROTOCOL" not in ng.ssh_command(
        "github.com", "owner/name", "git-upload-pack", None)[1]

    for host, repo, service, protocol in [
            ("-oProxyCommand=touch /tmp/x", "owner/name", "git-upload-pack",
             None),
            ("-github.com", "owner/name", "git-upload-pack", None),
            ("github.com:22", "owner/name", "git-upload-pack", None),
            ("10.0.0.5", "owner/name", "git-upload-pack", None),
            ("github.com", "-owner/name", "git-upload-pack", None),
            ("github.com", "owner/na me", "git-upload-pack", None),
            ("github.com", "owner/name'; id; '", "git-upload-pack", None),
            ("github.com", "owner/../name", "git-upload-pack", None),
            ("github.com", "owner/name.git", "git-upload-pack", None),
            ("github.com", "owner/name", "git-upload-archive", None),
            ("github.com", "owner/name", "git-upload-pack; id", None),
            ("github.com", "owner/name", "git-upload-pack", "version=2:x"),
            ("github.com", "owner/name", "git-upload-pack", "")]:
        with pytest.raises(ValueError):
            ng.ssh_command(host, repo, service, protocol)


@pytest.mark.parametrize("values, passed", [
    (["version=2"], "version=2"),
    (["version=1"], "version=1"),
    ([], None),
    (["version=2:version=1"], None),
    (["version=2 -oProxyCommand=x"], None),
    (["VERSION=2"], None),
    (["version=3"], None),
    (["version=2", "version=2"], None),
])
def test_only_a_known_git_protocol_is_passed_on(values, passed):
    headers = [("User-Agent", "git/2")] + [("Git-Protocol", v)
                                           for v in values]
    assert ng.git_protocol(headers) == passed


def login_wanted(request):
    return 401, {"WWW-Authenticate": 'Basic realm="GitHub"'}, b"no"


def test_a_refused_ssh_is_a_refusal_that_names_both_ways_and_no_more(
        paths, start, forge, tmp_path):
    ng.add_repo(paths.allow, "github.com", "owner/private")
    forge.reply = login_wanted
    ran = tmp_path / "ran"

    def ssh(host, repo, service, protocol):
        return (["sh", "-c", f"echo x >> {ran}; "
                 "echo 'git@github.com: Permission denied (hunter2).' >&2; "
                 "exit 255"], {"PATH": os.environ["PATH"]})

    gate = start(upstreams={"github.com": f"http://127.0.0.1:{forge.port}"},
                 credential=lambda host, path: None, ssh=ssh)
    url = "http://git.sticky/github.com/owner/private/"
    response, text = ask(paths.sock, "GET",
                         url + "info/refs?service=git-upload-pack")
    assert response.status == 403
    assert b"the host has no HTTPS credential and SSH was refused" in text
    assert b"gh auth setup-git" in text
    assert b"ssh -T git@github.com" in text
    assert b"hunter2" not in text and b"Permission denied" not in text
    # A POST with nothing remembered asks HTTPS first, without the body.
    response, text = ask(paths.sock, "POST", url + "git-upload-pack",
                         body=b"0014command=ls-refs\n0000")
    assert response.status == 403 and b"SSH was refused" in text
    assert [r["method"] for r in forge.seen] == ["GET", "GET"]
    assert ran.read_text() == "x\nx\n"
    assert gate._running == set() and gate._routes == {}

    # What is not on the list never gets as far as ssh.
    response, _ = ask(paths.sock, "GET", "http://git.sticky/github.com/"
                      "owner/other/info/refs?service=git-upload-pack")
    assert response.status == 403 and ran.read_text() == "x\nx\n"


def test_without_ssh_given_a_named_upstream_is_not_reached_by_ssh(
        paths, start, forge):
    gate = start(upstreams={"github.com": f"http://127.0.0.1:{forge.port}"})
    assert gate._ssh_for("github.com") is None
    assert gate._ssh_for("gitlab.com") is ng.ssh_command
    assert gate._ssh_for("gitlab.com:8443") is None


def test_a_client_that_hangs_up_leaves_no_ssh_behind(
        paths, start, forge, tmp_path):
    ng.add_repo(paths.allow, "github.com", "owner/private")
    forge.reply = login_wanted
    pid = tmp_path / "pid"

    def ssh(host, repo, service, protocol):
        # Says it has nothing, then listens for ever and never answers.
        return (["sh", "-c", f"echo $$ > {pid}; printf 0000; "
                 "cat > /dev/null; exec sleep 600"],
                {"PATH": os.environ["PATH"]})

    gate = start(upstreams={"github.com": f"http://127.0.0.1:{forge.port}"},
                 credential=lambda host, path: None, ssh=ssh)
    sock = dial(paths.sock)
    sock.sendall(b"POST http://git.sticky/github.com/owner/private/"
                 b"git-upload-pack HTTP/1.1\r\nContent-Length: 4\r\n\r\n0000")
    assert wait_for(lambda: len(gate._running) == 1 and pid.exists())
    sock.close()

    def dead():
        try:
            os.kill(int(pid.read_text()), 0)
        except ProcessLookupError:
            return True
        return False

    assert wait_for(lambda: not gate._running and dead())


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("version", ["2", "0"])
def test_a_host_with_only_an_ssh_key_clones_fetches_and_pushes(
        paths, start, forge, forwarder, tmp_path, version):
    """The forge wants a login over HTTPS and the host has none to give.
    "ssh" here is the program ssh would have run at the far end, started
    directly: what goes in and comes out of it is the same.

    Real git, in both protocols it speaks, through what an agent does: a
    clone, a fetch that takes several rounds to agree on what is shared,
    a shallow clone, a push of its own branch, and a push that is held."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        ng.git_config(["github.com"])
        + "[user]\n\tname = Test\n\temail = test@example.invalid\n"
        + "[http]\n\tpostBuffer = 65536\n[init]\n\tdefaultBranch = main\n")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           **ng.proxy_env(forwarder)}

    def git(*args, cwd=None, check=True):
        done = subprocess.run(
            ["git", "-c", f"protocol.version={version}", *args], cwd=cwd,
            env=env, capture_output=True, text=True, timeout=120)
        if check and done.returncode != 0:
            raise AssertionError(f"git {args}: {done.stderr}")
        return done

    def commits(where, count, name):
        for index in range(count):
            with open(where / name, "a") as handle:
                handle.write(f"{name} {index}\n")
            git("add", name, cwd=where)
            git("commit", "-q", "-m", f"{name} {index}", cwd=where)
        return git("rev-parse", "HEAD", cwd=where).stdout.strip()

    root = tmp_path / "root"
    bare = root / "owner" / "name.git"
    bare.mkdir(parents=True)
    git("init", "--bare", "-q", str(bare))
    git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", cwd=seed)
    git("checkout", "-q", "-b", "main", cwd=seed, check=False)
    commits(seed, 5, "README")
    git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=seed)

    ran = []

    def ssh(host, repo, service, protocol):
        ng.ssh_command(host, repo, service, protocol)   # the same checks
        ran.append((service, protocol))
        there = {"PATH": env["PATH"], "HOME": str(root),
                 "GIT_CONFIG_NOSYSTEM": "1"}
        if protocol:
            there["GIT_PROTOCOL"] = protocol
        return (["git", service[len("git-"):],
                 str(root / (repo + ".git"))], there)

    forge.reply = login_wanted
    ng.add_repo(paths.allow, "github.com", "owner/name", write=True)
    options = {"upstreams": {"github.com":
                             f"http://127.0.0.1:{forge.port}"},
               "credential": lambda host, path: None,
               "resolver": no_lookups, "ssh": ssh}
    gate = start(**options)

    def at(ref):
        return git("rev-parse", "-q", "--verify", ref, cwd=bare,
                   check=False).stdout.strip()

    clone = tmp_path / "clone"
    git("clone", "-q", "https://github.com/owner/name", str(clone))
    assert (clone / "README").read_text().endswith("README 4\n")
    # Git knocks with an empty request that names no protocol; all else
    # is in the one that was asked for.
    assert {protocol for _, protocol in ran} == (
        {"version=2", None} if version == "2" else {None})

    # Both sides move on. The clone has sixty commits the forge has not,
    # which is more than git offers in one round: it asks, is told none
    # of them is known, and asks again - each time to a new process.
    commits(clone, 60, "local")
    there = commits(seed, 3, "README")
    git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=seed)
    del ran[:]
    git("fetch", "-q", "origin", cwd=clone)
    assert git("rev-parse", "origin/main", cwd=clone).stdout.strip() == there
    assert len(ran) >= 4, ran              # info/refs, then round on round
    # And with the gate restarted, so that nothing is remembered.
    gate.stop()
    gate = start(**options)
    there = commits(seed, 1, "README")
    git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=seed)
    git("fetch", "-q", "origin", cwd=clone)
    assert git("rev-parse", "origin/main", cwd=clone).stdout.strip() == there

    shallow = tmp_path / "shallow"
    git("clone", "-q", "--depth", "1", "https://github.com/owner/name",
        str(shallow))
    assert git("rev-list", "--count", "HEAD",
               cwd=shallow).stdout.strip() == "1"
    assert git("rev-parse", "HEAD", cwd=shallow).stdout.strip() == there
    git("fetch", "-q", "--deepen", "2", cwd=shallow)
    assert git("rev-list", "--count", "HEAD",
               cwd=shallow).stdout.strip() == "3"

    # Its own new branch goes, with a pack too big for one buffer, and
    # is remembered as its own.
    git("checkout", "-q", "-b", "agent", cwd=clone)
    (clone / "big.bin").write_bytes(os.urandom(300_000))
    git("add", "big.bin", cwd=clone)
    git("commit", "-q", "-m", "big", cwd=clone)
    work = git("rev-parse", "HEAD", cwd=clone).stdout.strip()
    git("push", "origin", "agent", cwd=clone)
    assert at("refs/heads/agent") == work
    assert ng.created_refs(gate.created_path, "github.com",
                           "owner/name") == {"refs/heads/agent"}
    (clone / "more").write_text("more\n")
    git("add", "more", cwd=clone)
    git("commit", "-q", "-m", "more", cwd=clone)
    git("push", "origin", "agent", cwd=clone)
    assert at("refs/heads/agent") == git(
        "rev-parse", "HEAD", cwd=clone).stdout.strip()
    assert ref_denials(paths.denied) == []

    # The branch that was there before it is held, in the same words as
    # over HTTPS, and nothing changes at the far end.
    git("checkout", "-q", "main", cwd=clone)
    git("merge", "-q", "origin/main", "-m", "merged", cwd=clone)
    del ran[:]
    pushed = git("push", "origin", "main", cwd=clone, check=False)
    assert pushed.returncode != 0
    assert "is held for the user's approval" in pushed.stderr
    assert "! [remote rejected]" in pushed.stderr
    assert "main -> main (held for approval)" in pushed.stderr
    assert at("refs/heads/main") == there
    assert {service for service, _ in ran} == {"git-receive-pack"}
    assert ref_denials(paths.denied) == [
        ("github.com/owner/name:refs/heads/main", "update", "not-approved")]

    # Approved, it goes the same way the branch did.
    ng.allow_ref(paths.allow, "github.com", "owner/name", "refs/heads/main")
    git("push", "origin", "main", cwd=clone)
    assert at("refs/heads/main") == git(
        "rev-parse", "HEAD", cwd=clone).stdout.strip()

    # HTTPS was asked, said no, and was never sent a request's body.
    assert forge.seen and {r["method"] for r in forge.seen} == {"GET"}
    assert all(r["body"] == b"" for r in forge.seen)
    assert wait_for(lambda: not gate._running)


def test_a_packet_that_arrives_in_two_pieces_is_waited_for():
    """A pipe gives what it has, and that can be half a packet. The half is
    kept and the rest read from the pipe: asking the half for more is a
    loop that never ends, which is what a clone on Linux did."""
    script = ("import sys, time; w = sys.stdout.buffer; "
              "w.write(b'000eversi'); w.flush(); time.sleep(0.5); "
              "w.write(b'on 2\\n0000'); w.flush(); time.sleep(5)")
    session = ng._Ssh([sys.executable, "-c", script], dict(os.environ))
    got: list = []
    reader = threading.Thread(
        target=lambda: got.extend(session.advertisement()), daemon=True)
    try:
        reader.start()
        reader.join(timeout=10)
        assert not reader.is_alive(), "it is still asking itself for more"
        assert got == [b"000eversion 2\n", b"0000"]
    finally:
        session.close()
