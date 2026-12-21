"""A gate on the network: where a fenced agent may send things.

The container fence in `sandbox.py` answers "what can it read and change on
this disk". It says nothing about the wire, and the wire is the other half:
an agent that can read the project and reach any address can post the
project to any address. The answer here is the same shape as the one for
folders - nothing by default, a short list somebody approved, and a way to
ask for more.

The container is started with no network at all (`--network none`), and one
unix socket of ours is mounted into it. Everything the agent sends leaves
through that socket, and on the far side of it is this module, running on
the host: an HTTP proxy that connects only to the hosts on the list.

Four parts, which is the whole file:

*The list.* A JSON file, `{"hosts": [...], "repos": [...]}`, read again
whenever its modification time changes, so an approval takes effect on the
next connection and nothing is restarted. A missing or unreadable list is an
empty one: the gate fails closed.

*The proxy.* `CONNECT host:443` for everything that speaks TLS, and
absolute-form `GET http://host/` for the little that does not. An approved
host is connected and the bytes piped both ways; anything else is answered
`403` with one line that says how to ask, and written to the denied log so
the person at the keyboard can be shown "the agent tried to reach X". A
refused host is never looked up and never connected to.

*The git relay.* Approving `github.com` as a host would let the agent read
every public repository there and, worse, would do nothing for a private
one, because the credential is on the host and has to stay there. So git
goes another way: the sandbox's git is configured to rewrite
`https://github.com/` to `http://git.sticky/github.com/`, the proxy sees a
plain-HTTP request for a host that does not exist, and answers it itself by
making the real HTTPS request - for a repository on the list, with the
host's own credential added on this side. The agent gets the repository and
never the token. Reading and writing are separate permissions, because
`git-upload-pack` and `git-receive-pack` are separate URLs.

A host that talks to the forge by SSH key has no such credential to add.
When the forge wants a login and git has none, or the one it has is
refused, the relay runs `ssh git@<host> git-upload-pack '<repo>.git'` on
the host and carries the same request to it: what the client sends over
HTTP goes to that program's stdin, and what it prints is the answer. The
key stays where it was, like the token. See `ssh_command`.

Writing is not one permission either. A push begins by saying what it will
do to each ref - create it, move it, delete it - and the relay reads that
before anything is sent on. An agent's ordinary work is a branch of its own:
making a new branch, and pushing to or deleting a branch that was made
through this relay, need nothing more than `write`. Anything else - a
branch that was already there, a tag, any other namespace - is held until
the ref is approved (`refs`) or the repository is opened entirely (`all`).
See `push_held`.

*The forwarder.* Programs want a proxy at a TCP address, not at a unix
socket, and the container has a loopback interface even with no network.
`FORWARDER_SCRIPT` is a few lines of python that listen on `127.0.0.1` in
there and hand each connection to the socket.

What this is not. It is not TLS interception: inside a `CONNECT` tunnel the
gate sees ciphertext, so it decides by the name that was asked for and
cannot tell what was said. A host that serves many names from one address
(a CDN) can therefore be asked for a name that is not on the list through a
tunnel to one that is - "domain fronting" - where the far end still allows
it. And a host on the list is trusted with everything the agent can read:
the list is the fence, so a host that accepts uploads from anyone is a hole
in it by design.

Addresses, which is where a list of names is usually got round:

- An address written out (`10.0.0.5`, `[::1]`) is never matched by a
  wildcard. It is reachable only if that address is itself on the list,
  which is how a test, or a service you run on the host, is let through.
- A name is looked up once, here, and the connection is made to the address
  that was checked - not looked up a second time - so a name cannot answer
  one thing to the check and another to the connect.
- A name that resolves to loopback, link-local (the cloud metadata address,
  169.254.169.254, is one), unspecified, multicast or reserved space is
  refused whatever the list says. To reach such an address, list the
  address.
- A name that resolves to private space (10/8, 192.168/16 and the like) is
  allowed only when the name itself is on the list, not when a `*.suffix`
  let it through: an intranet host you approved by name works, and a
  wildcard cannot be steered at your router.

Standard library only, and nothing happens on import.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import http.client
import ipaddress
import itertools
import json
import os
import re
import select
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import namedtuple
from collections.abc import Iterable, Iterator
from typing import Callable
from urllib.parse import urlsplit

# The host that does not exist. A request for it never leaves the gate as
# written: the path says which real host and repository is meant.
GIT_HOST = "git.sticky"

# Where the forwarder listens inside the container unless told otherwise:
# the port proxies have always had.
FORWARDER_PORT = 3128

# An entry with no port means the web, both spellings of it. Anything else
# has to say its port in the entry.
WEB_PORTS = (80, 443)

# The hosts whose URLs the sandbox's git rewrites to the relay. The rewrite
# is written once, when the container starts, and the approvals come later,
# so it names hosts rather than repositories: an unlisted repository then
# reaches the relay, is refused there, and shows up in the denied log.
GIT_HOSTS = ("github.com", "gitlab.com", "bitbucket.org", "codeberg.org")

# How long the same refusal is not written to the log again. An agent that
# retries in a loop would otherwise fill the file with one fact.
DENIED_WINDOW = 60.0

# The denied log is a record for a person to glance at, not an archive.
DENIED_MAX_BYTES = 512 * 1024

HEAD_LIMIT = 64 * 1024                 # a request line and its headers
HEAD_TIMEOUT = 30.0                    # to send them in
CONNECT_TIMEOUT = 20.0
RELAY_TIMEOUT = 600.0                  # a silent upstream during a fetch
NO_CREDENTIAL_TTL = 60.0               # before asking the helper again
CHUNK = 64 * 1024

# How much of a push is read before deciding: the list of what it does to
# which ref, which comes before the pack. A push of ten thousand refs fits;
# one that does not is not ordinary work.
PUSH_HEAD_LIMIT = 1024 * 1024
PUSH_REPORT_LIMIT = 1024 * 1024        # of the answer, to learn what took
SSH_EARLY_LIMIT = 16 * 1024 * 1024     # of an answer that began too soon


# --------------------------------------------------------------- the list --

def empty_allowlist() -> dict:
    return {"hosts": [], "repos": []}


def normalize_host(host: str) -> str:
    """A host the way it is compared: lower case, no trailing dot, and an
    IPv6 address without its brackets."""
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.rstrip(".")


def ip_of(host: str):
    """The address `host` spells out, or None if it is a name.

    Only the spellings `ipaddress` accepts count. `2130706433` and `0x7f.1`
    are addresses to the C library and names to this function, and
    `valid_name` turns those away before anything looks them up. An IPv4
    address wearing IPv6 clothes (`::ffff:127.0.0.1`) is returned as the
    IPv4 address it is, so it cannot pass as something else."""
    try:
        ip = ipaddress.ip_address(normalize_host(host))
    except ValueError:
        return None
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped if mapped is not None else ip


_NAME = re.compile(r"^[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?"
                   r"(\.[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?)*$")


def valid_name(host: str) -> bool:
    """Whether `host` is a DNS name we are willing to look up.

    The last label may not be a number in any base: the resolver would read
    such a "name" as an address, and the checks on addresses written out
    would have been skipped."""
    host = normalize_host(host)
    if not host or len(host) > 253 or not _NAME.match(host):
        return False
    last = host.rsplit(".", 1)[-1]
    return not (last.isdigit() or re.match(r"^0x[0-9a-f]*$", last))


def address_class(ip) -> str:
    """`local`, `private` or `public`.

    `local` is what no name may ever resolve to: this machine, the link
    (which is where cloud metadata lives), and the ranges that are not
    hosts at all. `private` is everything else that is not the public
    internet."""
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if (ip.is_loopback or ip.is_link_local or ip.is_unspecified
            or ip.is_multicast or ip.is_reserved):
        return "local"
    return "public" if ip.is_global else "private"


def split_hostport(text: str, default: int | None = None):
    """`host:port`, `[v6]:port`, a bare host or a bare IPv6 address, as
    `(host, port)`; None if it is none of those. The host comes back
    normalized."""
    text = text.strip()
    port = default
    if text.startswith("["):
        host, sep, rest = text[1:].partition("]")
        if not sep or (rest and not rest.startswith(":")):
            return None
        tail = rest[1:]
    elif text.count(":") == 1:
        host, _, tail = text.partition(":")
    else:
        host, tail = text, ""              # a name, or IPv6 without brackets
    if tail:
        if not tail.isdigit() or not 0 < int(tail) < 65536:
            return None
        port = int(tail)
    host = normalize_host(host)
    return (host, port) if host else None


def parse_entry(entry) -> tuple | None:
    """One line of `hosts` as `(pattern, port)`; port is None when the entry
    did not name one. None for a line that is not an entry."""
    if not isinstance(entry, str):
        return None
    parsed = split_hostport(entry)
    if parsed is None:
        return None
    pattern, port = parsed
    name = pattern[2:] if pattern.startswith("*.") else pattern
    if ip_of(pattern) is None and not valid_name(name):
        return None
    return pattern, port


def format_entry(host: str, port: int | None = None) -> str:
    """The entry that allows exactly `host` on `port`, which is also how a
    refusal names what was refused: the port is left out when it is one an
    entry without a port already covers."""
    host = normalize_host(host)
    if port is None or port in WEB_PORTS:
        return host
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def host_matches(pattern: str, host: str) -> bool:
    """Whether one pattern covers one host: the same name, or `*.suffix`
    for a name that ends in `.suffix` and has something in front of it.

    `*.example.org` does not match `example.org`, and no wildcard matches
    an address written out - `*.0.1` is not a way to say 127.0.0.1."""
    pattern, host = normalize_host(pattern), normalize_host(host)
    literal = ip_of(host)
    if literal is not None:
        return ip_of(pattern) == literal
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return len(host) > len(suffix) and host.endswith(suffix)
    return pattern == host


def match_host(hosts: Iterable, host: str, port: int) -> str | None:
    """The entry that lets `host:port` through, or None.

    An exact entry is preferred to a wildcard, because the two are trusted
    differently once the name has been looked up (see the module's note on
    addresses)."""
    found = None
    for entry in hosts:
        parsed = parse_entry(entry)
        if parsed is None:
            continue
        pattern, entry_port = parsed
        if entry_port is None:
            if port not in WEB_PORTS:
                continue
        elif entry_port != port:
            continue
        if host_matches(pattern, host):
            if not pattern.startswith("*."):
                return entry
            found = found or entry
    return found


def host_allowed(hosts: Iterable, host: str, port: int = 443) -> bool:
    return match_host(hosts, host, port) is not None


_SEGMENT = re.compile(r"^[A-Za-z0-9_~][A-Za-z0-9._~-]*$")


def normalize_repo(path: str) -> str | None:
    """A repository path the way it is compared: `owner/name`, lower case,
    no `.git`, no slashes at the ends. None if any part of it is not a
    plain name - which is what keeps `..` and `%2f` out of an upstream
    URL."""
    path = path.strip().strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if not path or not all(_SEGMENT.match(part) for part in parts):
        return None
    return path.lower()


def repo_allowed(repos: Iterable, host: str, path: str,
                 write: bool = False) -> bool:
    """Whether the list has this repository, and for writing if asked.

    Compared without regard to case, as the forges themselves do."""
    host, path = normalize_host(host), normalize_repo(path)
    if path is None:
        return False
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        if (normalize_host(str(repo.get("host", ""))) == host
                and normalize_repo(str(repo.get("path", ""))) == path
                and (not write or repo.get("write") is True)):
            return True
    return False


def clean_allowlist(data) -> dict:
    """Whatever was in the file, as a list this module can trust the shape
    of. Anything that is not an entry is dropped rather than guessed at."""
    clean = empty_allowlist()
    if not isinstance(data, dict):
        return clean
    for entry in data.get("hosts") or []:
        if parse_entry(entry) is not None and entry not in clean["hosts"]:
            clean["hosts"].append(entry)
    for repo in data.get("repos") or []:
        if not isinstance(repo, dict):
            continue
        host = normalize_host(str(repo.get("host", "")))
        path = normalize_repo(str(repo.get("path", "")))
        if host and path:
            entry = {"host": host, "path": path,
                     "write": repo.get("write") is True}
            # Written only when they say something, so a list that never
            # used them reads as it always did.
            refs = [ref for ref in repo.get("refs") or []
                    if valid_ref_pattern(ref)]
            if refs:
                entry["refs"] = list(dict.fromkeys(refs))
            if repo.get("all") is True:
                entry["all"] = True
            clean["repos"].append(entry)
    return clean


def find_repo(repos: Iterable, host: str, path: str) -> dict | None:
    """The list's entry for a repository, or None."""
    host, path = normalize_host(host), normalize_repo(path)
    for repo in repos:
        if (isinstance(repo, dict) and path is not None
                and normalize_host(str(repo.get("host", ""))) == host
                and normalize_repo(str(repo.get("path", ""))) == path):
            return repo
    return None


def valid_ref(ref) -> bool:
    """A ref name we are willing to print, log and compare: no spaces, no
    control characters, none of the characters git itself forbids."""
    return (isinstance(ref, str) and bool(ref) and ".." not in ref
            and not any(ord(c) <= 0x20 or ord(c) == 0x7f or c in "~^:?[\\*"
                        for c in ref))


def valid_ref_pattern(pattern) -> bool:
    """Whether `pattern` can stand in an entry's `refs`: a full ref name
    (`refs/heads/main`), or the start of one and a `*` (`refs/tags/*`,
    `refs/heads/release-*`). The `*` is only ever last, and everything
    starts with `refs/` - to allow everything, say `all`."""
    if not isinstance(pattern, str) or not pattern.startswith("refs/"):
        return False
    stem = pattern[:-1] if pattern.endswith("*") else pattern
    return valid_ref(stem)


def ref_matches(pattern: str, ref: str) -> bool:
    """Whether one approved pattern covers one ref. Case matters, as it
    does to git: `refs/heads/Main` is another branch."""
    if pattern.endswith("*"):
        return ref.startswith(pattern[:-1])
    return pattern == ref


def ref_approved(entry: dict | None, ref: str) -> bool:
    """Whether the user has said this ref may be changed in any way."""
    if not entry:
        return False
    return entry.get("all") is True or any(
        ref_matches(pattern, ref) for pattern in entry.get("refs") or [])


def load_allowlist(path: str) -> dict:
    """The list in `path`. A file that is missing or is not JSON is an
    empty list: when in doubt nothing is allowed."""
    try:
        with open(path, encoding="utf-8") as handle:
            return clean_allowlist(json.load(handle))
    except (OSError, ValueError):
        return empty_allowlist()


def save_allowlist(path: str, data: dict) -> None:
    """Write the list so that a reader sees the old one or the new one and
    never half of either: a temporary file beside it, then a rename."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".allow-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(clean_allowlist(data), handle, indent=2)
            handle.write("\n")
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


@contextlib.contextmanager
def _editing(path: str):
    """One editor of the list at a time. Two approvals a moment apart would
    otherwise each read the list, add their own line, and the second rename
    would take the first one's line away."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load_allowlist(path)
        before = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != before:
            save_allowlist(path, data)


def add_host(path: str, entry: str) -> bool:
    """Put a host on the list: `name`, `*.suffix`, either with `:port`, or
    an address. True if the list changed."""
    parsed = parse_entry(entry)
    if parsed is None:
        raise ValueError(f"not a host: {entry!r}")
    entry = _entry_text(*parsed)
    with _editing(path) as data:
        if entry in data["hosts"]:
            return False
        data["hosts"].append(entry)
        return True


def remove_host(path: str, entry: str) -> bool:
    parsed = parse_entry(entry)
    if parsed is None:
        return False
    entry = _entry_text(*parsed)
    with _editing(path) as data:
        kept = [e for e in data["hosts"]
                if _entry_text(*parse_entry(e)) != entry]
        changed = len(kept) != len(data["hosts"])
        data["hosts"] = kept
        return changed


def _entry_text(pattern: str, port: int | None) -> str:
    """An entry as it is stored, so the same host is not listed twice under
    two spellings. Unlike `format_entry` a port that was written is kept:
    `host:443` means 443 only, which is narrower than `host`."""
    if port is None:
        return pattern
    return f"[{pattern}]:{port}" if ":" in pattern else f"{pattern}:{port}"


def add_repo(path: str, host: str, repo: str, write: bool = False) -> bool:
    """Put a repository on the list, or change whether it may be pushed
    to. True if the list changed."""
    host, name = normalize_host(host), normalize_repo(repo)
    if not host or name is None:
        raise ValueError(f"not a repository: {host}/{repo}")
    with _editing(path) as data:
        for entry in data["repos"]:
            if entry["host"] == host and entry["path"] == name:
                if entry["write"] == bool(write):
                    return False
                entry["write"] = bool(write)
                return True
        data["repos"].append({"host": host, "path": name,
                              "write": bool(write)})
        return True


def remove_repo(path: str, host: str, repo: str) -> bool:
    host, name = normalize_host(host), normalize_repo(repo)
    with _editing(path) as data:
        kept = [e for e in data["repos"]
                if not (e["host"] == host and e["path"] == name)]
        changed = len(kept) != len(data["repos"])
        data["repos"] = kept
        return changed


def _repo_entry(data: dict, host: str, repo: str) -> dict:
    """The entry to edit, made if it is not there. Approving a push is
    approving pushing, so the entry comes back writable."""
    host, name = normalize_host(host), normalize_repo(repo)
    if not host or name is None:
        raise ValueError(f"not a repository: {host}/{repo}")
    entry = find_repo(data["repos"], host, name)
    if entry is None:
        entry = {"host": host, "path": name, "write": True}
        data["repos"].append(entry)
    entry["write"] = True
    return entry


def allow_ref(path: str, host: str, repo: str, ref: str) -> bool:
    """Approve every kind of push to one ref, or to the refs a trailing
    `*` covers (see `valid_ref_pattern`). The repository is listed and made
    writable if it was not. True if the list changed."""
    if not valid_ref_pattern(ref):
        raise ValueError(f"not a ref: {ref!r}")
    with _editing(path) as data:
        entry = find_repo(data["repos"], host, repo)
        had = bool(entry and entry["write"] and ref in entry.get("refs", []))
        entry = _repo_entry(data, host, repo)
        if ref not in entry.setdefault("refs", []):
            entry["refs"].append(ref)
        return not had


def disallow_ref(path: str, host: str, repo: str, ref: str) -> bool:
    """Take an approved ref back. True if it was there."""
    with _editing(path) as data:
        entry = find_repo(data["repos"], host, repo)
        if entry is None or ref not in entry.get("refs", []):
            return False
        entry["refs"].remove(ref)
        return True


def allow_all(path: str, host: str, repo: str, on: bool = True) -> bool:
    """Let every push to a repository through unread - any ref, forced or
    not, tags, deletions - or with `on=False` take that back, which leaves
    `write` and `refs` as they were. True if the list changed."""
    with _editing(path) as data:
        entry = find_repo(data["repos"], host, repo)
        had = bool(entry and entry.get("all"))
        if not on:
            if had:
                del entry["all"]
            return had
        had = had and entry["write"]
        _repo_entry(data, host, repo)["all"] = True
        return not had


# The branches that were made through the relay, per repository: the ones an
# agent may go on pushing to without asking. A file beside the list rather
# than part of it, because the list is what a person approved and this is
# what the gate observed.
#
#     {"github.com/owner/name": ["refs/heads/agent-work"]}

def load_created(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: [ref for ref in refs if isinstance(ref, str)]
            for key, refs in data.items() if isinstance(refs, list)}


def created_refs(path: str, host: str, repo: str) -> set:
    """The branches of one repository that were created through the
    relay."""
    key = f"{normalize_host(host)}/{normalize_repo(repo)}"
    return set(load_created(path).get(key, []))


def update_created(path: str, host: str, repo: str,
                   add: Iterable = (), remove: Iterable = ()) -> None:
    """Note branches made, and forget branches deleted. Atomic, and one
    writer at a time, like the list."""
    key = f"{normalize_host(host)}/{normalize_repo(repo)}"
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load_created(path)
        refs = (set(data.get(key, [])) | set(add)) - set(remove)
        if refs == set(data.get(key, [])):
            return
        data[key] = sorted(refs)
        if not refs:
            del data[key]
        fd, temp = tempfile.mkstemp(prefix=".created-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
                handle.write("\n")
            os.replace(temp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise


class Allowlist:
    """The list as the running gate sees it: read from the file again when
    the file has changed, and not otherwise.

    "Changed" is the modification time, the size and the inode together.
    An approval replaces the file by rename, which always changes the
    last; an edit in place within the clock's resolution of the previous
    one usually changes the second."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._seen = None
        self._data = empty_allowlist()

    def current(self) -> dict:
        try:
            st = os.stat(self.path)
            seen = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            seen = None
        with self._lock:
            if seen != self._seen:
                self._data = (load_allowlist(self.path)
                              if seen is not None else empty_allowlist())
                self._seen = seen
            return self._data


# --------------------------------------------------------- the denied log --

class DeniedLog:
    """Every refusal, one JSON object to a line:

        {"time": 1766230000.1, "kind": "host", "target": "example.com",
         "write": false, "reason": "not-listed"}

    `target` is what would have to be approved: for a host, the entry that
    would let it through (`name`, or `name:port` off the web ports); for a
    repository, `host/owner/name`. The same refusal within `window` seconds
    is written once.

    A push that was held is one line for each ref it was held for, kind
    `ref`, with what the push would have done to it:

        {"time": ..., "kind": "ref", "write": true, "reason": "not-approved",
         "target": "github.com/owner/name:refs/heads/main",
         "action": "update"}

    `action` is `create`, `update` or `delete`. A push the relay could not
    read at all is held as the target `host/owner/name:*`, and the reason
    says so."""

    def __init__(self, path: str | None, window: float = DENIED_WINDOW):
        self.path = path
        self.window = window
        self._lock = threading.Lock()
        self._last: dict = {}

    def record(self, kind: str, target: str, write: bool = False,
               reason: str = "not-listed",
               action: str | None = None) -> bool:
        """Note a refusal. True if a line was written."""
        if not self.path:
            return False
        now = time.time()
        key = (kind, target, bool(write), action)
        with self._lock:
            last = self._last.get(key)
            if last is not None and now - last < self.window:
                return False
            if len(self._last) > 4096:      # an agent probing many names
                self._last.clear()
            self._last[key] = now
            item = {"time": round(now, 3), "kind": kind, "target": target,
                    "write": bool(write), "reason": reason}
            if action:
                item["action"] = action
            line = json.dumps(item)
            try:
                self._trim()
                fd = os.open(self.path,
                             os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError:
                return False               # a full disk does not stop a 403
            return True

    def _trim(self) -> None:
        """Keep the newer half once the file is large."""
        try:
            if os.path.getsize(self.path) <= DENIED_MAX_BYTES:
                return
            with open(self.path, "rb") as handle:
                handle.seek(-DENIED_MAX_BYTES // 2, os.SEEK_END)
                tail = handle.read().split(b"\n", 1)[-1]
            temp = self.path + ".trim"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(tail)
            os.replace(temp, self.path)
        except OSError:
            pass


def recent_denials(path: str, since: float = 3600.0,
                   allowlist: dict | None = None,
                   now: float | None = None) -> list:
    """What was refused in the last `since` seconds, each distinct thing
    once, newest first.

    Each is the newest line for its `(kind, target, write, action)`. Give
    the current `allowlist` to leave out what has been approved since: a
    list of things still to decide, which is what a review wants to show.
    A held ref counts as approved once it is in the repository's `refs` or
    the repository says `all`."""
    now = time.time() if now is None else now
    newest: dict = {}
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return []
    for line in lines:
        try:
            item = json.loads(line)
            key = (item["kind"], item["target"], bool(item.get("write")),
                   item.get("action"))
            when = float(item["time"])
        except (ValueError, KeyError, TypeError):
            continue
        if now - when > since:
            continue
        if key not in newest or when >= newest[key]["time"]:
            newest[key] = item
    found = sorted(newest.values(), key=lambda item: -item["time"])
    if allowlist is not None:
        found = [item for item in found
                 if not _now_allowed(allowlist, item)]
    return found


def _now_allowed(allowlist: dict, item: dict) -> bool:
    target = str(item.get("target", ""))
    if item.get("kind") == "ref":
        # No ref name has a colon in it, so the last one is the divider
        # even when the host has a port.
        repo, _, ref = target.rpartition(":")
        host, _, path = repo.partition("/")
        entry = find_repo(allowlist.get("repos", []), host, path)
        return bool(entry and entry.get("write") is True
                    and ref_approved(entry, ref))
    if item.get("kind") == "repo":
        host, _, path = target.partition("/")
        return repo_allowed(allowlist.get("repos", []), host, path,
                            bool(item.get("write")))
    parsed = split_hostport(target, 443)
    return bool(parsed) and host_allowed(allowlist.get("hosts", []), *parsed)


# ------------------------------------------------- what the sandbox is told --

def proxy_env(port: int = FORWARDER_PORT) -> dict:
    """The environment that points a program inside the sandbox at the
    forwarder.

    Both cases of each name, because there is no agreement: curl reads only
    the lower-case `http_proxy` (the upper-case one can be set by a CGI
    request header), most other things read the upper. `NO_PROXY` keeps
    the sandbox's own loopback out of it - a dev server the agent started
    is not something to ask the host for - and must never name
    `git.sticky`, which exists only as a request to the proxy."""
    url = f"http://127.0.0.1:{port}"
    local = "localhost,127.0.0.1,::1"
    return {"HTTP_PROXY": url, "HTTPS_PROXY": url,
            "http_proxy": url, "https_proxy": url,
            "NO_PROXY": local, "no_proxy": local}


def git_config(hosts: Iterable = GIT_HOSTS,
               port: int | None = None) -> str:
    """The git configuration that makes ordinary URLs go through the relay.

    For each host, `https://host/`, `git@host:` and `ssh://git@host/` are
    all rewritten to `http://git.sticky/host/`, so a clone URL copied from
    a web page, and the remote a repository already has, both work in
    there. With `port`, git is also told its proxy for those URLs directly,
    for a git that was started without the environment."""
    lines = []
    for host in hosts:
        lines += [f'[url "http://{GIT_HOST}/{host}/"]',
                  f"\tinsteadOf = https://{host}/",
                  f"\tinsteadOf = git@{host}:",
                  f"\tinsteadOf = ssh://git@{host}/"]
    if port is not None:
        lines += [f'[http "http://{GIT_HOST}/"]',
                  f"\tproxy = http://127.0.0.1:{port}"]
    return "\n".join(lines) + "\n"


# The other end of the mounted socket, inside the container. Programs take a
# proxy as a TCP address; this gives them one on the container's own
# loopback, which exists even with `--network none`, and carries each
# connection to the socket. Standalone on purpose: it runs where sticky is
# not installed.
FORWARDER_SCRIPT = '''\
#!/usr/bin/env python3
"""Written by sticky-chat: 127.0.0.1:PORT in here -> the host's network gate.

    sticky-netfwd /path/to/gate.sock [PORT]

This sandbox has no network. The socket is the one way out, and what is on
the other side allows only approved destinations.
"""
import signal
import socket
import sys
import threading


def copy(src, dst):
    """One direction, until `src` says it is done. Then `dst` is told the
    same and nothing more - the other direction may still have an answer on
    its way. An error is not an end: it takes both directions down."""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        for sock in (src, dst):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def carry(client, path):
    gate = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        gate.connect(path)
        back = threading.Thread(target=copy, args=(gate, client), daemon=True)
        back.start()
        copy(client, gate)
        back.join()
    except OSError:
        pass
    finally:
        client.close()
        gate.close()


def main(argv):
    if len(argv) < 2:
        sys.stderr.write("usage: sticky-netfwd SOCKET [PORT]\\n")
        return 2
    path = argv[1]
    port = int(argv[2]) if len(argv) > 2 else @PORT@
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(128)
    print("listening on 127.0.0.1:%d" % server.getsockname()[1], flush=True)
    try:
        while True:
            client, _ = server.accept()
            threading.Thread(target=carry, args=(client, path),
                             daemon=True).start()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
'''.replace("@PORT@", str(FORWARDER_PORT))


# ---------------------------------------------------------- the credential --

def git_credential(host: str, path: str) -> tuple | None:
    """The host's own credential for a repository, as `(user, password)`,
    or None if git has none to give without asking.

    `git credential fill` is the same question git asks itself, so whatever
    already works on the host - the keychain, `gh auth setup-git`, a
    credential manager - works here with nothing configured.

    Run from `/` and with git's own variables cleared: the gate may have
    been started from inside a project, a project's `.git/config` can name
    a credential helper, and that file is one the agent can write. Prompts
    are off in every form, because nobody is at this process's terminal."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="")
    ask = f"protocol=https\nhost={host}\npath={path}\n\n"
    try:
        done = subprocess.run(
            ["git", "-c", "core.askPass=", "credential", "fill"],
            input=ask, capture_output=True, text=True, timeout=30,
            cwd="/", env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    got = dict(line.split("=", 1) for line in done.stdout.splitlines()
               if "=" in line)
    if got.get("username") and got.get("password"):
        return got["username"], got["password"]
    return None


# ------------------------------------------------------------ the ssh way --

# What a client may say in `Git-Protocol` and have passed on. The value
# becomes an environment variable on the host, so it is one of these or it
# is nothing.
GIT_PROTOCOLS = ("version=2", "version=1")


def git_protocol(headers: list) -> str | None:
    """The `Git-Protocol` a request asked for, if it is one we know."""
    values = _header(headers, "git-protocol")
    if len(values) == 1 and values[0] in GIT_PROTOCOLS:
        return values[0]
    return None


def ssh_command(host: str, repo: str, service: str,
                protocol: str | None = None) -> tuple:
    """The command that serves a repository over SSH, as `(argv, env)`:
    what git itself runs for `git@host:owner/repo.git`.

    The user's own `~/.ssh/config` applies, which is wanted: it is where
    their key and their host aliases are. Nothing else is taken from
    anywhere. Git's variables are cleared, so no `GIT_SSH` or
    `GIT_SSH_COMMAND` names another program. `BatchMode` means a key that
    needs a passphrase typed, or a host key nobody has accepted, is a
    failure and not a question, because nobody is at this process's
    terminal.

    The host and the repository come from a request, and have been
    checked before they get here. They are checked again, the destination
    goes after `--`, and the path is quoted for the shell at the far end.
    ValueError for anything that is not a plain name."""
    if (host.startswith("-") or ip_of(host) is not None
            or not valid_name(host) or normalize_repo(repo) != repo
            or service not in _GIT_SERVICES):
        raise ValueError("not a git host and repository")
    if protocol is not None and protocol not in GIT_PROTOCOLS:
        raise ValueError("not a protocol version")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    argv = ["ssh", "-T", "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={int(CONNECT_TIMEOUT)}"]
    if protocol:
        # How git asks for protocol v2 over SSH. A server that does not
        # accept the variable answers in the old protocol, and the client
        # can tell which it got.
        env["GIT_PROTOCOL"] = protocol
        argv += ["-o", "SendEnv=GIT_PROTOCOL"]
    path = (repo + ".git").replace("'", "'\\''")
    return [*argv, "--", f"git@{host}", f"{service} '{path}'"], env


class _Ssh:
    """One run of the far end's `git-upload-pack` or `git-receive-pack`.

    It says what it has, up to a flush, and then listens. Its stderr goes
    nowhere: it is ssh talking to whoever holds the key, which is not the
    client."""

    def __init__(self, argv: list, env: dict):
        self.process = subprocess.Popen(
            argv, env=env, cwd="/", bufsize=0, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True)
        self.buffer = b""
        self.sending = False

    def read(self, gone: Callable | None = None) -> bytes:
        """The next piece of what it prints; empty when it has finished,
        or has said nothing for as long as an upstream may, or when
        `gone` says nobody is waiting for it any more."""
        if self.buffer:
            data, self.buffer = self.buffer, b""
            return data
        return self.more(gone)

    def more(self, gone: Callable | None = None) -> bytes:
        """The same, from the process itself and never from what has been
        read already: for whoever holds half a packet and needs the rest."""
        out = self.process.stdout
        until = time.monotonic() + RELAY_TIMEOUT
        try:
            while not select.select([out], [], [], 1.0)[0]:
                if time.monotonic() > until or (gone and gone()):
                    return b""
            return os.read(out.fileno(), CHUNK)
        except (OSError, ValueError):
            return b""                     # closed under us: it is over

    def advertisement(self) -> Iterator[bytes]:
        """What it says first, a pkt-line at a time, up to and including
        the flush. EOFError if it ends before saying anything in git's
        packet format, which is what a refused login looks like from
        here. An ending after that is passed on as it is: the far end has
        said why."""
        said = False
        while True:
            try:
                got = _pkt(self.buffer, 0)
            except ValueError:
                if not said:
                    raise EOFError from None
                return
            if got is None:
                # From the pipe, not from `read`: that would hand back the
                # half packet held here and wait for nothing, for ever.
                data = self.more()
                if not data:
                    if not said:
                        raise EOFError
                    return
                self.buffer += data
                continue
            line, end = got
            piece, self.buffer = self.buffer[:end], self.buffer[end:]
            said = True
            yield piece
            if line is None:
                return

    def send(self, body: Iterable) -> None:
        """Write a request to it and say that is all. If the request
        cannot be read to its end, the process is stopped instead: half a
        request must not be taken for a whole one."""
        self.sending = True
        try:
            for piece in body:
                view = memoryview(piece)
                while view:
                    view = view[os.write(self.process.stdin.fileno(),
                                         view[:CHUNK]):]
        except BrokenPipeError:
            pass                           # it has gone; so will its answer
        except (OSError, EOFError, ValueError, zlib.error):
            self.stop()
        finally:
            with contextlib.suppress(OSError):
                self.process.stdin.close()

    def stop(self) -> None:
        if self.process.poll() is None:
            with contextlib.suppress(OSError):
                self.process.kill()

    def close(self) -> None:
        """Stop it if it is still running, and collect it. The pipe a
        `send` is writing to is that thread's to close."""
        self.stop()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            self.process.wait(timeout=5)
        with contextlib.suppress(OSError):
            self.process.stdout.close()
        if not self.sending:
            with contextlib.suppress(OSError):
                self.process.stdin.close()


def _gunzip(body: Iterable) -> Iterator[bytes]:
    """A gzipped body, as it comes, with the gzip taken off."""
    unpack = zlib.decompressobj(16 + zlib.MAX_WBITS)
    for piece in body:
        data = unpack.decompress(piece)
        if data:
            yield data
    data = unpack.flush()
    if data:
        yield data


class _SshAnswer:
    """What an `_Ssh` printed, in the shape of an HTTP response: the
    headers a git server sends, and the body a piece at a time."""

    status, reason = 200, "OK"

    def __init__(self, kind: str, pieces: Iterable):
        self.kind = kind
        self.pieces = iter(pieces)

    def getheader(self, name: str, default=None):
        return dict(self.getheaders()).get(name, default)

    def getheaders(self) -> list:
        return [("Content-Type", f"application/x-{self.kind}"),
                ("Expires", "Fri, 01 Jan 1980 00:00:00 GMT"),
                ("Pragma", "no-cache"),
                ("Cache-Control", "no-cache, max-age=0, must-revalidate")]

    def read1(self, size: int = -1) -> bytes:
        for piece in self.pieces:
            if piece:
                return piece
        return b""


# ------------------------------------------------------------ git requests --

GitRequest = namedtuple("GitRequest", "host repo write tail")

_GIT_SERVICES = {"git-upload-pack": False, "git-receive-pack": True}


def parse_git_request(method: str, path: str,
                      query: str = "") -> GitRequest | None:
    """What a request to `git.sticky` is asking for, or None if it is not
    one of the three things the smart protocol asks.

        GET  /<host>/<owner>/<repo>[.git]/info/refs?service=git-upload-pack
        GET  /<host>/<owner>/<repo>[.git]/info/refs?service=git-receive-pack
        POST /<host>/<owner>/<repo>[.git]/git-upload-pack
        POST /<host>/<owner>/<repo>[.git]/git-receive-pack

    `write` is whether it is the pushing half; `tail` is what goes after
    `<repo>.git/` upstream. Nothing else gets through: not the dumb
    protocol (`info/refs` with no service, `objects/...`), not a forge's
    API, and not a path with anything encoded in it."""
    if ("%" in path or "\\" in path or "//" in path
            or not path.startswith("/")):
        return None
    host, _, rest = path[1:].partition("/")
    parsed = split_hostport(host)
    if parsed is None or ip_of(parsed[0]) or not valid_name(parsed[0]):
        return None
    host = _entry_text(*parsed)
    if method == "GET" and rest.endswith("/info/refs"):
        service = query[len("service="):]
        if not query.startswith("service=") or service not in _GIT_SERVICES:
            return None
        repo, tail = rest[:-len("/info/refs")], "info/refs?" + query
    elif method == "POST" and not query:
        repo, _, service = rest.rpartition("/")
        if service not in _GIT_SERVICES:
            return None
        tail = service
    else:
        return None
    repo = normalize_repo(repo)
    if repo is None:
        return None
    return GitRequest(host, repo, _GIT_SERVICES[service], tail)


# What the relay passes upstream from what the client sent. A list of what
# is let through rather than of what is taken out: `Authorization` and
# `Cookie` are the ones that matter today, and the next one that matters
# will not be on a list written today.
_RELAY_REQUEST_HEADERS = ("accept", "accept-encoding", "accept-language",
                          "content-type", "content-encoding", "git-protocol",
                          "user-agent", "pragma", "cache-control")

# What the relay does not pass back. The framing is ours to redo; the rest
# are the server talking to whoever holds the credential, which is not the
# client.
_RELAY_RESPONSE_DROP = ("connection", "keep-alive", "transfer-encoding",
                        "content-length", "proxy-authenticate", "upgrade",
                        "trailer", "te", "www-authenticate", "set-cookie",
                        "authorization")


# ----------------------------------------------------------------- pushes --

PushCommand = namedtuple("PushCommand", "old new ref")
PushHead = namedtuple("PushHead", "commands capabilities length")

_OID = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64})$")


def _pkt(data: bytes, pos: int):
    """The pkt-line at `pos` as `(payload, next position)`: payload is None
    for a flush, and the whole result is None if the line is not all there
    yet. ValueError if it is not a pkt-line."""
    if len(data) < pos + 4:
        return None
    if not re.match(rb"^[0-9a-fA-F]{4}$", data[pos:pos + 4]):
        raise ValueError("it is not in git's packet format")
    size = int(data[pos:pos + 4], 16)
    if size == 0:
        return None, pos + 4
    if size < 4:
        raise ValueError("it is not in git's packet format")
    if len(data) < pos + size:
        return None
    return data[pos + 4:pos + size], pos + size


def parse_push_head(data: bytes) -> PushHead | None:
    """The start of a `git-receive-pack` request body: what the push will
    do, before the pack that does it.

        *PKT-LINE("shallow" SP obj-id)
        PKT-LINE(old-id SP new-id SP refname NUL capabilities)
        *PKT-LINE(old-id SP new-id SP refname)
        flush-pkt

    Returns None while `data` does not yet reach the flush, and then the
    commands, the capabilities the client asked for, and how many bytes
    that was - what follows (push options, the pack) is not looked at. A
    body that is a lone flush is a push of nothing, which git sends to see
    whether it will be let in; it has no commands and is not an error.

    ValueError, with words fit to show, for anything that is not this: a
    signed push (`push-cert`, whose commands are inside the certificate),
    a line that is not a command, a ref name that is not one."""
    commands: list = []
    capabilities: frozenset = frozenset()
    pos = 0
    while True:
        got = _pkt(data, pos)
        if got is None:
            return None
        line, pos = got
        if line is None:
            return PushHead(commands, capabilities, pos)
        if line.startswith(b"shallow ") and not commands:
            if not _OID.match(line[8:].rstrip(b"\n").decode("latin-1")):
                raise ValueError("it has a line that is not a command")
            continue
        if line.startswith(b"push-cert"):
            raise ValueError("it is a signed push")
        line, nul, extra = line.partition(b"\0")
        if nul and commands:
            raise ValueError("it has a line that is not a command")
        try:
            parts = line.decode("utf-8").rstrip("\n").split(" ")
            if nul:
                capabilities = frozenset(extra.decode("utf-8").split())
        except UnicodeDecodeError:
            raise ValueError("it has a line that is not a command") from None
        if len(parts) != 3:
            raise ValueError("it has a line that is not a command")
        old, new, ref = parts
        if (not _OID.match(old) or not _OID.match(new)
                or len(old) != len(new) or not valid_ref(ref)
                or (not old.strip("0") and not new.strip("0"))):
            raise ValueError("it has a line that is not a command")
        commands.append(PushCommand(old, new, ref))


def push_action(command: PushCommand) -> str:
    """`create`, `delete` or `update`: what the client says it is doing,
    which the far end checks against what is there. An update is an update
    - whether it is a fast-forward or a forced one cannot be told from
    here, so nothing here says which."""
    if not command.old.strip("0"):
        return "create"
    if not command.new.strip("0"):
        return "delete"
    return "update"


def push_held(entry: dict | None, created: Iterable,
              commands: Iterable) -> list:
    """The commands of a push that need approval, as `(ref, action)`;
    empty when the push may go.

    `entry` is the repository's entry in the list and `created` the
    branches made through this relay. A command goes through when

    - the entry says `all`, or the ref is covered by its `refs`; or
    - it creates a branch (`refs/heads/...`) - a claim the far end holds
      it to, so it cannot be a way to overwrite one that exists; or
    - it updates or deletes a branch that is in `created`.

    Everything else is held: any other branch, every tag, every other
    namespace."""
    created = set(created)
    held = []
    for command in commands:
        action = push_action(command)
        branch = command.ref.startswith("refs/heads/")
        if (ref_approved(entry, command.ref)
                or (branch and action == "create")
                or (branch and command.ref in created)):
            continue
        held.append((command.ref, action))
    return held


def _doing(ref: str, action: str) -> str:
    if action == "create" and ref.startswith("refs/tags/"):
        return "create tag"
    return action


def push_refusal(target: str, held: list, note: str = "") -> list:
    """What the agent is told when a push is held, a line at a time: what
    it would have done, and how to ask."""
    lines = [f"sticky: this push to {target} is held for the user's "
             f"approval" + (f": {note}" if note else ".")]
    if held:
        lines.append("sticky: it would:")
        lines += [f"sticky:   {_doing(ref, action)} {ref}"
                  for ref, action in held]
        lines.append("sticky: ask for each with:")
        lines += [f"sticky:   sticky-request --push-ref {target}:{ref}"
                  for ref, _ in held]
        lines.append("sticky: or for every ref of this repository with:")
    else:
        lines.append("sticky: ask with:")
    lines.append(f"sticky:   sticky-request --push-all {target}")
    return lines


def _pkt_line(payload: bytes) -> bytes:
    return b"%04x%s" % (len(payload) + 4, payload)


def push_report(head: PushHead, held: list, lines: list) -> bytes:
    """A refusal in receive-pack's own words, so that `git push` prints it
    the way it prints a hook's: the explanation as `remote:` lines, and
    each ref as `! [remote rejected]`.

    Every ref of the push is reported as not done, the held ones as held
    and the rest as kept back with them - nothing was sent on, so none of
    it happened."""
    reasons = dict.fromkeys((ref for ref, _ in held), "held for approval")
    report = _pkt_line(b"unpack ok\n")
    for command in head.commands:
        reason = reasons.get(command.ref) or (
            "not pushed: another ref in this push was held" if held
            else "held for approval")
        report += _pkt_line(f"ng {command.ref} {reason}\n".encode())
    report += b"0000"
    if not head.capabilities & {"side-band-64k", "side-band"}:
        return report
    out = b"".join(_pkt_line(b"\x02" + (line + "\n").encode())
                   for line in lines)
    # 999 is all the older of the two side bands carries in one packet.
    for start in range(0, len(report), 900):
        out += _pkt_line(b"\x01" + report[start:start + 900])
    return out + b"0000"


def parse_push_report(data: bytes, sideband: bool) -> set:
    """The refs an upstream's answer to a push says `ok` for. Empty when
    the unpack failed, when the answer cannot be read, and for a ref the
    far end says it stored under another name."""
    try:
        if sideband:
            inner, pos = b"", 0
            while pos < len(data):
                got = _pkt(data, pos)
                if got is None:
                    raise ValueError("cut short")
                line, pos = got
                if line is None:
                    break
                if line[:1] == b"\x01":
                    inner += line[1:]
            data = inner
        lines, pos = [], 0
        while pos < len(data):
            got = _pkt(data, pos)
            if got is None:
                raise ValueError("cut short")
            line, pos = got
            if line is None:
                break
            lines.append(line.decode("utf-8").rstrip("\n"))
    except ValueError:
        return set()
    if not lines or lines[0] != "unpack ok":
        return set()
    done: list = []
    for line in lines[1:]:
        if line.startswith("ok "):
            done.append(line[3:])
        elif line.startswith("option refname ") and done:
            done.pop()
    return set(done)


# ------------------------------------------------------------- connections --

_HELD = object()                       # a push that was answered, not sent


class _Refused(Exception):
    """A request the gate will not carry: the status and the one line."""

    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status, self.text = status, text


class _Reader:
    """A socket with a memory. The request line and headers are read in
    whatever pieces arrive, and what came after them in the same piece is
    the start of the body - or of the TLS handshake - and must not be
    lost."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buffer = b""

    def _more(self) -> bool:
        data = self.sock.recv(CHUNK)
        self.buffer += data
        return bool(data)

    def head(self) -> bytes:
        while b"\r\n\r\n" not in self.buffer:
            if len(self.buffer) > HEAD_LIMIT:
                raise _Refused(431, "request headers too large")
            if not self._more():
                raise EOFError
        head, _, self.buffer = self.buffer.partition(b"\r\n\r\n")
        return head

    def take(self) -> bytes:
        """Whatever has already been read past the headers."""
        data, self.buffer = self.buffer, b""
        return data

    def line(self) -> bytes:
        while b"\n" not in self.buffer:
            if len(self.buffer) > 8192 or not self._more():
                raise EOFError
        line, _, self.buffer = self.buffer.partition(b"\n")
        return line.rstrip(b"\r")

    def exactly(self, count: int) -> Iterator[bytes]:
        while count > 0:
            if not self.buffer and not self._more():
                raise EOFError
            piece, self.buffer = self.buffer[:count], self.buffer[count:]
            count -= len(piece)
            yield piece

    def chunked(self) -> Iterator[bytes]:
        """A chunked body with the chunking taken off."""
        while True:
            size = self.line().split(b";", 1)[0].strip()
            if not re.match(rb"^[0-9a-fA-F]{1,15}$", size):
                raise EOFError
            if int(size, 16) == 0:
                while self.line():          # trailers, which nobody reads
                    pass
                return
            yield from self.exactly(int(size, 16))
            if self.line():
                raise EOFError


_Request = namedtuple("_Request", "method target version headers")


def _parse_head(head: bytes) -> _Request:
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise _Refused(400, "not an HTTP/1 request")
    headers = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not name or name != name.strip():
            raise _Refused(400, "malformed header")
        headers.append((name, value.strip()))
    return _Request(parts[0].upper(), parts[1], parts[2], headers)


def _header(headers: list, name: str) -> list:
    return [v for k, v in headers if k.lower() == name]


def _copy(src: socket.socket, dst: socket.socket) -> None:
    """One direction of a tunnel, until `src` is finished.

    A clean end is passed on as a half-close and no more: "I have nothing
    else to send" is not "stop talking", and the answer may still be on its
    way back. An error is different - the connection is gone - and takes
    the other direction with it, or its thread would wait for ever."""
    try:
        while True:
            data = src.recv(CHUNK)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        for sock in (src, dst):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        return
    with contextlib.suppress(OSError):
        dst.shutdown(socket.SHUT_WR)


def pipe(client: socket.socket, upstream: socket.socket) -> None:
    """Carry bytes both ways until both directions have ended."""
    back = threading.Thread(target=_copy, args=(upstream, client),
                            daemon=True)
    back.start()
    _copy(client, upstream)
    back.join()


def resolve(host: str, port: int) -> list:
    """The addresses of a name, in the order the system prefers them."""
    found = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        if info[4][0] not in found:
            found.append(info[4][0])
    return found


class NetGate:
    """The proxy: a unix socket, a thread per connection, and the list.

    `upstreams` maps a git host to the base URL the relay uses for it in
    place of `https://<host>` - for a test, or a mirror. Such a base is
    the host's own configuration and is connected to as written.
    `created_path` is where the branches made through the relay are kept;
    `<allowlist>.created` unless said.
    `credential` is `git_credential` unless a test says otherwise, and
    `resolver` is `resolve`.
    `ssh` is `ssh_command`: what to run to reach a repository by SSH when
    HTTPS wants a login the host cannot give. A host with an entry in
    `upstreams` is not reached by SSH unless `ssh` is given, because the
    entry says it is somewhere else.
    """

    def __init__(self, socket_path: str, allowlist_path: str,
                 denied_path: str | None = None, *,
                 upstreams: dict | None = None,
                 credential: Callable | None = None,
                 resolver: Callable | None = None,
                 ssl_context: ssl.SSLContext | None = None,
                 denied_window: float = DENIED_WINDOW,
                 created_path: str | None = None,
                 ssh: Callable | None = None):
        self.socket_path = socket_path
        self.allowlist = Allowlist(allowlist_path)
        self.created_path = created_path or allowlist_path + ".created"
        self.denied = DeniedLog(denied_path, denied_window)
        self.upstreams = dict(upstreams or {})
        self.credential = credential or git_credential
        self.resolver = resolver or resolve
        self.ssh = ssh
        self.ssl_context = ssl_context
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._open: set = set()
        self._lock = threading.Lock()
        self._credentials: dict = {}
        self._credential_lock = threading.Lock()
        self._routes: dict = {}
        self._running: set = set()

    # -- lifecycle --

    def start(self) -> None:
        """Bind the socket and start answering, in a thread of its own."""
        self._listener = listen_unix(self.socket_path)
        self._stopping.clear()
        self._thread = threading.Thread(target=self._accept, daemon=True,
                                        name="netgate")
        self._thread.start()

    def stop(self) -> None:
        """Stop answering, drop every open connection, remove the socket."""
        self._stopping.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        with self._lock:
            still_open = list(self._open)
            running = list(self._running)
        for sock in still_open:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        for session in running:
            session.stop()
        with contextlib.suppress(OSError):
            os.unlink(self.socket_path)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    def _accept(self) -> None:
        # A timeout rather than a blocking accept: closing a listening
        # socket from another thread does not reliably wake the one
        # waiting on it, and half a second is how long `stop` may take.
        self._listener.settimeout(0.5)
        while not self._stopping.is_set():
            try:
                client, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._serve, args=(client,),
                             daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        with self._lock:
            self._open.add(client)
        try:
            self.handle(client)
        except (OSError, EOFError):
            pass                           # they hung up; nothing to say
        finally:
            with self._lock:
                self._open.discard(client)
            with contextlib.suppress(OSError):
                client.close()

    # -- one connection --

    def handle(self, client: socket.socket) -> None:
        """One request, then the connection is the tunnel's or is closed.

        One request to a connection keeps this simple and costs little: a
        tunnel is the connection for as long as it lasts, and the plain
        requests - git's, mostly - are few and long."""
        reader = _Reader(client)
        client.settimeout(HEAD_TIMEOUT)
        try:
            request = _parse_head(reader.head())
            client.settimeout(None)
            if request.method == "CONNECT":
                self._connect(client, reader, request)
            else:
                self._plain(client, reader, request)
        except _Refused as refused:
            client.settimeout(HEAD_TIMEOUT)
            _respond(client, refused.status, refused.text)

    def _connect(self, client, reader, request) -> None:
        parsed = split_hostport(request.target)
        if parsed is None or parsed[1] is None:
            raise _Refused(400, "CONNECT wants host:port")
        host, port = parsed
        if host == GIT_HOST:
            raise _Refused(403, f"{GIT_HOST} is plain http through this "
                                f"proxy, not a tunnel")
        upstream = self.open_upstream(host, port)
        try:
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            early = reader.take()
            if early:
                upstream.sendall(early)
            pipe(client, upstream)
        finally:
            upstream.close()

    def _plain(self, client, reader, request) -> None:
        url = urlsplit(request.target)
        if url.scheme.lower() != "http" or not url.hostname:
            raise _Refused(400, "this is a proxy: ask for http://host/path, "
                                "or CONNECT host:port")
        try:
            host, port = normalize_host(url.hostname), url.port or 80
        except ValueError:
            raise _Refused(400, "bad port") from None
        path = (url.path or "/") + ("?" + url.query if url.query else "")
        if host == GIT_HOST:
            self._relay(client, reader, request, url.path, url.query)
            return
        upstream = self.open_upstream(host, port)
        try:
            # The request as an origin server expects it: the path alone,
            # the Host that was actually connected to, and none of what was
            # addressed to the proxy. `Connection: close` because this
            # connection carries one request.
            named = {t.strip().lower()
                     for v in _header(request.headers, "connection")
                     for t in v.split(",")}
            drop = named | {"connection", "keep-alive", "host"}
            lines = [f"{request.method} {path} {request.version}",
                     f"Host: {_host_header(host, port, 80)}"]
            lines += [f"{k}: {v}" for k, v in request.headers
                      if k.lower() not in drop
                      and not k.lower().startswith("proxy-")]
            lines.append("Connection: close")
            upstream.sendall("\r\n".join(lines).encode("latin-1")
                             + b"\r\n\r\n" + reader.take())
            pipe(client, upstream)
        finally:
            upstream.close()

    # -- deciding, and connecting to what was decided --

    def open_upstream(self, host: str, port: int) -> socket.socket:
        """A connection to `host:port` if the list allows it; `_Refused`
        otherwise, with the refusal already in the denied log.

        The order is the point. The list is consulted first, so a refused
        name costs no lookup and tells no resolver what was asked. A name
        that passes is looked up once, the addresses are checked, and the
        connection is made to one of the addresses that were checked."""
        host = normalize_host(host)
        target = format_entry(host, port)
        literal = ip_of(host)
        if literal is None and not valid_name(host):
            raise _Refused(400, f"not a host name: {host[:80]!r}")
        entry = match_host(self.allowlist.current()["hosts"], host, port)
        if entry is None:
            self.denied.record("host", target)
            raise _Refused(403, (
                f"sticky: {target} is not an approved destination; ask for "
                f"it with: sticky-request --net {target}"))
        if literal is not None:
            return self._dial([str(literal)], port, target)
        try:
            addresses = self.resolver(host, port)
        except OSError:
            raise _Refused(502, f"sticky: cannot resolve {host}") from None
        self._check_addresses(host, addresses, target,
                              wildcard=entry.strip().startswith("*."))
        return self._dial(addresses, port, target)

    def _check_addresses(self, host, addresses, target, wildcard) -> None:
        for address in addresses:
            kind = address_class(ipaddress.ip_address(address.split("%")[0]))
            if kind == "local" or (kind == "private" and wildcard):
                self.denied.record("host", target, reason="resolves-" + kind)
                raise _Refused(403, (
                    f"sticky: {host} resolves to a {kind} address "
                    f"({address}), which "
                    + ("no name may reach" if kind == "local" else
                       "a wildcard entry may not reach")
                    + "; the user can list the address itself"))
        if not addresses:
            raise _Refused(502, f"sticky: cannot resolve {host}")

    def _dial(self, addresses: list, port: int, target: str):
        error = None
        for address in addresses:
            try:
                sock = socket.create_connection((address, port),
                                                timeout=CONNECT_TIMEOUT)
            except OSError as failed:
                error = failed
                continue
            sock.settimeout(None)
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            return sock
        status = 504 if isinstance(error, socket.timeout) else 502
        raise _Refused(status, f"sticky: cannot connect to {target}"
                               + (f": {error.strerror}"
                                  if error and error.strerror else ""))

    # -- the git relay --

    def _relay(self, client, reader, request, path, query) -> None:
        asked = parse_git_request(request.method, path, query)
        if asked is None:
            raise _Refused(404, f"sticky: {GIT_HOST} carries git's smart "
                                f"http protocol and nothing else")
        target = f"{asked.host}/{asked.repo}"
        repos = self.allowlist.current()["repos"]
        if not repo_allowed(repos, asked.host, asked.repo, asked.write):
            self.denied.record("repo", target, write=asked.write)
            readable = repo_allowed(repos, asked.host, asked.repo)
            raise _Refused(403, (
                f"sticky: {target} is "
                + ("approved for reading only" if readable
                   else "not an approved repository")
                + "; ask for it with: sticky-request "
                + ("--repo-write " if asked.write else "--repo ")
                + target))

        lengths = _header(request.headers, "content-length")
        chunked = any("chunked" in v.lower() for v in
                      _header(request.headers, "transfer-encoding"))
        if len(lengths) > 1 or (lengths and chunked) or (
                lengths and not lengths[0].isdigit()):
            raise _Refused(400, "ambiguous request body")
        headers = [(k, v) for k, v in request.headers
                   if k.lower() in _RELAY_REQUEST_HEADERS]
        body = None
        if chunked:
            headers.append(("Transfer-Encoding", "chunked"))
            body = reader.chunked()
        elif lengths:
            headers.append(("Content-Length", lengths[0]))
            body = reader.exactly(int(lengths[0]))
        if body is not None and any(
                "100-continue" in v.lower()
                for v in _header(request.headers, "expect")):
            client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")

        push = None
        if asked.tail == "git-receive-pack":
            body, push = self._check_push(client, request, asked, body,
                                          find_repo(repos, asked.host,
                                                    asked.repo))
            if body is _HELD:
                return

        base = urlsplit(self.upstreams.get(asked.host)
                        or f"https://{asked.host}")
        auth = self._authorization(asked.host, asked.repo + ".git")
        runner = self._ssh_for(asked.host)
        # Which way worked last time, and with which credential: a way is
        # good for as long as the credential is what it was.
        key = (asked.host, asked.repo, asked.write)
        way, with_auth = self._routes.get(key) or (None, None)
        if with_auth != auth:
            way = None
        if runner and way is None and body is not None:
            # A body can be sent once. Before it goes to HTTPS, find out
            # whether HTTPS will have it.
            way = ("ssh" if self._wants_login(asked, base, headers, auth)
                   else "https")
            self._routes[key] = (way, auth)
        if runner and way == "ssh":
            self._relay_ssh(client, request, asked, runner, body, push,
                            auth)
            return
        if auth:
            headers.append(("Authorization", auth))
        connection, response = self._upstream_request(
            asked, base, request.method, asked.tail, headers, body, chunked)
        try:
            if response.status == 401:
                # Whatever we sent was not good enough, and the client has
                # nothing to offer instead: anything it sends as a
                # credential is dropped. So this is a refusal, not a
                # challenge - and the cached answer may be a token that
                # has since been replaced.
                with self._credential_lock:
                    self._credentials.pop(asked.host, None)
                self._routes.pop(key, None)
                if runner and body is None:
                    # Unless the host's SSH key is let in where its
                    # HTTPS credential was not.
                    connection.close()
                    self._routes[key] = ("ssh", auth)
                    self._relay_ssh(client, request, asked, runner, None,
                                    push, auth)
                    return
                raise _Refused(403, (
                    f"sticky: {asked.host} wants a login for {asked.repo} "
                    + ("and refused the host's credential" if auth else
                       "and the host has no credential for it")
                    + "; the user has to fix that outside the sandbox"))
            if response.status == 200:
                self._routes[key] = ("https", auth)
            report, noted = None, None
            if push and push.commands and response.status == 200:
                report = bytearray()

                def noted():
                    self._note_pushed(asked, push, bytes(report))
            self._send_response(client, request, response, report, noted)
        finally:
            connection.close()

    def _upstream_request(self, asked, base, method, tail, headers,
                          body=None, chunked=False):
        """One request to the forge over HTTPS: the connection, to close,
        and the response."""
        connection = self._upstream_http(asked.host, base)
        try:
            connection.request(
                method, f"{base.path.rstrip('/')}/{asked.repo}.git/{tail}",
                body=body, headers=dict(headers, Host=base.netloc),
                encode_chunked=chunked)
            return connection, connection.getresponse()
        except (http.client.HTTPException, ssl.SSLError) as failed:
            connection.close()
            # The name of what went wrong and never its text: an
            # exception from an HTTP library may quote the request.
            raise _Refused(502, f"sticky: {asked.host} did not answer "
                                f"({type(failed).__name__})") from None
        except BaseException:
            connection.close()
            raise

    # -- the same, by ssh --

    def _ssh_for(self, host: str) -> Callable | None:
        """What makes the SSH command for a host, or None where SSH is
        not a way to it: a host with a port of its own, which is its
        HTTPS port and says nothing of its SSH one, and a host whose
        upstream was named."""
        if ":" in host or host.startswith("-"):
            return None
        if self.ssh is not None:
            return self.ssh
        return None if host in self.upstreams else ssh_command

    def _wants_login(self, asked, base, headers, auth) -> bool:
        """Whether the forge answers this repository's `info/refs` with a
        demand for a login. The answer's body is not read."""
        service = "git-receive-pack" if asked.write else "git-upload-pack"
        headers = [(k, v) for k, v in headers
                   if k.lower() in ("user-agent", "git-protocol")]
        if auth:
            headers.append(("Authorization", auth))
        connection, response = self._upstream_request(
            asked, base, "GET", "info/refs?service=" + service, headers)
        connection.close()
        return response.status == 401

    def _relay_ssh(self, client, request, asked, runner, body, push,
                   auth) -> None:
        """Answer a smart-HTTP request from the far end's own program,
        reached by SSH.

        Over HTTP each request stands alone and over SSH one process
        hears a whole conversation, so each request gets a process of its
        own. `info/refs` is what the process says first. A POST is
        answered by a new process whose first words are passed over,
        which is then given the body and no more, and whatever it prints
        is the answer. A fetch that takes several rounds works because
        the client repeats itself in each round, as HTTP makes it; a
        round that does not end the conversation leaves the process
        waiting for more, and closing its stdin ends it after it has
        answered."""
        service = "git-receive-pack" if asked.write else "git-upload-pack"
        key = (asked.host, asked.repo, asked.write)
        packed = {v.strip().lower()
                  for v in _header(request.headers, "content-encoding")}
        packed -= {"", "identity"}
        if packed - {"gzip", "x-gzip"}:
            raise _Refused(400, "sticky: a request body is plain or gzip")
        if packed and body is not None:
            body = _gunzip(body)
        try:
            argv, env = runner(asked.host, asked.repo, service,
                               git_protocol(request.headers))
            session = _Ssh(argv, env)
        except (OSError, ValueError):
            session = None
        if session is not None:
            with self._lock:
                self._running.add(session)
        sender = None
        try:
            said = session.advertisement() if session else iter(())
            try:
                first = next(said, None)
            except EOFError:
                first = None
            if first is None:
                # Not this way either. Forget it, so that a login made on
                # the host since is found by the next request.
                self._routes.pop(key, None)
                raise _Refused(403, (
                    f"sticky: {asked.host} wants a login for {asked.repo}: "
                    + ("the host's HTTPS credential was refused" if auth
                       else "the host has no HTTPS credential")
                    + " and SSH was refused; the user has to fix that "
                      "outside the sandbox (`gh auth setup-git`, or an SSH "
                      f"key that works for `ssh -T git@{asked.host}`)"))
            if request.method == "GET":
                # Protocol v2 begins by saying so and is passed on as it
                # is. The older ones are announced, as an HTTP server
                # announces them.
                named = b"" if first[4:].rstrip(b"\n") == b"version 2" else (
                    _pkt_line(f"# service={service}\n".encode()) + b"0000")
                answer = _SshAnswer(f"{service}-advertisement",
                                    itertools.chain([named, first], said))
                self._send_response(client, request, answer)
                return
            for _ in said:
                pass
            # Both directions at once: the far end may speak before it
            # has heard everything, and neither side may be left waiting
            # on a full pipe.
            sender = threading.Thread(target=session.send,
                                      args=(body or (),), daemon=True)
            sender.start()

            def gone() -> bool:
                # Once the request is all here, the client has nothing
                # more to say: an ending from it is it hanging up.
                if sender.is_alive():
                    return False
                try:
                    return (bool(select.select([client], [], [], 0)[0])
                            and not client.recv(1, socket.MSG_PEEK))
                except OSError:
                    return True

            # An HTTP answer comes after the request. What the far end
            # says while it is still listening - that it knows a commit,
            # how far it has got - is kept until the request is all in.
            early, kept = [], 0
            while sender.is_alive() and kept < SSH_EARLY_LIMIT:
                piece = session.read(gone)
                if not piece:
                    break
                early.append(piece)
                kept += len(piece)
            answer = _SshAnswer(f"{service}-result", itertools.chain(
                early, iter(lambda: session.read(gone), b"")))
            report, noted = None, None
            if push and push.commands:
                report = bytearray()

                def noted():
                    self._note_pushed(asked, push, bytes(report))
            self._send_response(client, request, answer, report, noted)
        finally:
            if session is not None:
                session.stop()
            if sender is not None:
                sender.join(timeout=2)
                if sender.is_alive():
                    # Still reading a body nobody will hear the rest of.
                    with contextlib.suppress(OSError):
                        client.shutdown(socket.SHUT_RD)
                    sender.join(timeout=2)
            if session is not None:
                session.close()
                with self._lock:
                    self._running.discard(session)

    def _check_push(self, client, request, asked, body, entry):
        """Read what a push says it will do and decide, before anything of
        it goes upstream. Returns the body to send on - the part that was
        read, then the rest as it comes - and the parsed head; or `_HELD`
        when the client has been answered instead.

        A push that cannot be read is not guessed at: it goes only for a
        repository that says `all`, where there is nothing to decide."""
        target = f"{asked.host}/{asked.repo}"
        everything = bool(entry and entry.get("all") is True)
        packed = [v for v in _header(request.headers, "content-encoding")
                  if v.strip().lower() not in ("", "identity")]
        head, read, problem = None, b"", ""
        if body is None:
            problem = "it has no body"
        elif packed:
            problem = "it is compressed (Content-Encoding)"
        else:
            try:
                for piece in body:
                    read += piece
                    head = parse_push_head(read)
                    if head is not None:
                        break
                    if len(read) > PUSH_HEAD_LIMIT:
                        raise ValueError("it names too many refs to read")
                else:
                    raise ValueError("it ends before its commands do")
            except ValueError as failed:
                problem = str(failed)
            body = itertools.chain([read], body)
        if everything:
            return body, head
        held = []
        if not problem:
            held = push_held(entry, created_refs(self.created_path,
                                                 asked.host, asked.repo),
                             head.commands)
            if head.commands and "push-options" in head.capabilities:
                # What a forge does with an option is the forge's own
                # business - open a merge request, merge it when checks
                # pass - and is not a change to the ref that carried it.
                problem = "it carries push options (-o)"
            elif not held:
                return body, head
        for ref, action in held:
            self.denied.record("ref", f"{target}:{ref}", write=True,
                               reason="not-approved", action=action)
        if problem:
            self.denied.record("ref", f"{target}:*", write=True,
                               reason="unreadable-push", action="update")
        lines = push_refusal(target, held,
                             f"the relay cannot check it, {problem}."
                             if problem else "")
        # The client is still sending, and will not listen until it has
        # finished: take the rest of what it says and drop it.
        with contextlib.suppress(ValueError):
            for _ in body or ():
                pass
        if head is None or not head.capabilities & {"report-status",
                                                    "report-status-v2"}:
            raise _Refused(403, "sticky: " + " ".join(
                line[len("sticky:"):].strip() for line in lines))
        answer = push_report(head, held, lines)
        client.sendall((
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: application/x-git-receive-pack-result\r\n"
            "Cache-Control: no-cache\r\n"
            f"Content-Length: {len(answer)}\r\n"
            "Connection: close\r\n\r\n").encode() + answer)
        return _HELD, head

    def _note_pushed(self, asked, push, report: bytes) -> None:
        """Remember the branches this push made and forget the ones it
        deleted - going by what the far end said it did, ref by ref, and
        not by what was asked. An answer that cannot be read records
        nothing, which costs the agent a question later and nothing
        else."""
        done = parse_push_report(report, bool(
            push.capabilities & {"side-band-64k", "side-band"}))
        made, gone = [], []
        for command in push.commands:
            if (command.ref in done
                    and command.ref.startswith("refs/heads/")):
                action = push_action(command)
                if action == "create":
                    made.append(command.ref)
                elif action == "delete":
                    gone.append(command.ref)
        if made or gone:
            with contextlib.suppress(OSError):
                update_created(self.created_path, asked.host, asked.repo,
                               add=made, remove=gone)

    def _upstream_http(self, host: str, base):
        """An `http.client` connection whose socket we opened ourselves, so
        the address rules that hold for a tunnel hold for the relay too."""
        secure = base.scheme == "https"
        name = base.hostname or host
        try:
            port = base.port or (443 if secure else 80)
        except ValueError:
            raise _Refused(502, "sticky: bad upstream for " + host) from None
        if host in self.upstreams:
            sock = self._dial([name], port, host)
        elif ip_of(name) is not None:
            raise _Refused(403, "sticky: a git host is a name")
        else:
            try:
                addresses = self.resolver(name, port)
            except OSError:
                raise _Refused(502, f"sticky: cannot resolve {name}") from None
            self._check_addresses(name, addresses, host, wildcard=False)
            sock = self._dial(addresses, port, host)
        sock.settimeout(RELAY_TIMEOUT)
        if secure:
            context = self.ssl_context or ssl.create_default_context()
            try:
                sock = context.wrap_socket(sock, server_hostname=name)
            except (OSError, ssl.SSLError) as failed:
                sock.close()
                raise _Refused(502, f"sticky: no TLS with {name} "
                                    f"({type(failed).__name__})") from None
        connection = http.client.HTTPConnection(name, port)
        connection.sock = sock
        return connection

    def _authorization(self, host: str, path: str) -> str | None:
        """The `Authorization` header for a git host, from memory if it has
        been asked for before. Kept for the life of the gate when there is
        one - a 401 forgets it - and for a minute when there is not, so
        that logging in on the host is noticed without a restart."""
        with self._credential_lock:
            cached = self._credentials.get(host)
            if cached and (cached[0] or time.time() < cached[1]):
                return cached[0]
            found = self.credential(host, path)
            header = None
            if found:
                pair = f"{found[0]}:{found[1]}".encode()
                header = "Basic " + base64.b64encode(pair).decode("ascii")
            self._credentials[host] = (header,
                                       time.time() + NO_CREDENTIAL_TTL)
            return header

    def _send_response(self, client, request, response,
                       copy: bytearray | None = None,
                       finish: Callable | None = None) -> None:
        """The upstream's answer, streamed. Its status and its own headers
        go back; nothing of the request we made does. A redirect is passed
        on as the answer it is and not followed: the client may follow it,
        through this proxy, as itself and with no credential.

        `copy` is filled with the start of the body, for a push's report,
        and `finish` is called when the body has all been read but before
        the client can know it has ended - so that what a push changed is
        on record by the time git returns, and the push that follows it
        is judged by it. That needs an ending of our own to withhold,
        which is why such an answer is always re-framed."""
        has_body = not (request.method == "HEAD"
                        or response.status in (204, 304)
                        or 100 <= response.status < 200)
        length = (response.getheader("Content-Length")
                  if finish is None else None)
        chunked = (has_body and length is None
                   and request.version != "HTTP/1.0")
        lines = [f"HTTP/1.1 {response.status} {response.reason}"]
        lines += [f"{k}: {v}" for k, v in response.getheaders()
                  if k.lower() not in _RELAY_RESPONSE_DROP]
        if length is not None:
            lines.append(f"Content-Length: {length}")
        if chunked:
            lines.append("Transfer-Encoding: chunked")
        lines.append("Connection: close")
        client.sendall("\r\n".join(lines).encode("latin-1") + b"\r\n\r\n")
        while has_body:
            data = response.read1(CHUNK)
            if not data:
                break
            if copy is not None and len(copy) < PUSH_REPORT_LIMIT:
                copy += data
            client.sendall(b"%x\r\n%s\r\n" % (len(data), data)
                           if chunked else data)
        if finish is not None:
            finish()
        if chunked:
            client.sendall(b"0\r\n\r\n")


def _host_header(host: str, port: int, default: int) -> str:
    host = f"[{host}]" if ":" in host else host
    return host if port == default else f"{host}:{port}"


_REASONS = {400: "Bad Request", 403: "Forbidden", 404: "Not Found",
            431: "Request Header Fields Too Large", 502: "Bad Gateway",
            504: "Gateway Timeout"}


def _respond(client: socket.socket, status: int, text: str) -> None:
    """A whole small answer: one line of plain text, and goodbye."""
    body = (text.replace("\r", " ").replace("\n", " ") + "\n").encode()
    head = (f"HTTP/1.1 {status} {_REASONS.get(status, 'Error')}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n").encode()
    with contextlib.suppress(OSError):
        client.sendall(head + body)
        # Say we are done and let them read it: a close with their unread
        # bytes still in our buffer would turn the answer into a reset.
        client.shutdown(socket.SHUT_WR)
        client.settimeout(2)
        while client.recv(CHUNK):
            pass


# --------------------------------------------------------------- the server --

def listen_unix(path: str) -> socket.socket:
    """A listening unix socket at `path` that only this user can connect to.

    A socket left behind by a gate that died is removed; one that still
    answers is somebody else's gate and an error; and anything at that path
    that is not a socket is not ours to delete. The mode is set by umask
    around the bind, not by a chmod after it, so there is no moment when
    the socket exists and is open to others."""
    if len(os.fsencode(path)) > 100:
        raise OSError(f"socket path too long for a unix socket: {path}")
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        mode = None
    if mode is not None:
        if not stat.S_ISSOCK(mode):
            raise OSError(f"{path} exists and is not a socket")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(1)
            probe.connect(path)
        except OSError:
            os.unlink(path)
        else:
            raise OSError(f"a network gate is already listening on {path}")
        finally:
            probe.close()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        listener.bind(path)
    except BaseException:
        listener.close()
        raise
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    listener.listen(128)
    return listener


def serve(socket_path: str, allowlist_path: str,
          denied_path: str | None = None, **options) -> int:
    """Run the gate until SIGTERM or SIGINT, then remove the socket.

    `options` are `NetGate`'s. The signal only sets a flag; the stopping is
    done here, in the thread that was waiting, because a handler that
    joined the accepting thread from inside itself would wait for ever."""
    gate = NetGate(socket_path, allowlist_path, denied_path, **options)
    done = threading.Event()
    if threading.current_thread() is threading.main_thread():
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, lambda *_: done.set())
    gate.start()
    try:
        while not done.wait(1.0):
            pass
    finally:
        gate.stop()
    return 0


def main(argv: list | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (2, 3) or argv[0].startswith("-"):
        sys.stderr.write("usage: python -m sticky_chat.netgate "
                         "SOCKET ALLOWLIST [DENIED_LOG]\n")
        return 2
    try:
        return serve(*argv)
    except OSError as failed:
        sys.stderr.write(f"netgate: {failed}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
