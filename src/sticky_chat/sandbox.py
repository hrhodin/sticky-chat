"""A fence around the agent: what it may read, change and delete.

An agent tab runs with the permission prompts turned off, which is the only
way to work in it and also the whole of the risk: whatever the agent decides
to run, runs, with your account behind it. The fence is the answer to
"whatever it decides to run, where can it reach?" - and the honest answer on
a bare machine is "everywhere you can", which is your ssh keys, your browser
profile, every other repository on the disk and the disk itself.

What is here is three fences, and the shape for others. `docker` and `podman`
are the same fence with a different engine behind it; `bwrap` is the same
fence again with no container at all.

`docker` runs the agent inside a container that has the project bind-mounted
at the same absolute path it has outside, a home directory of its own, and
nothing else of yours: `rm -rf ~` in there takes out a directory sticky made
and rebuilds on the next tab. The container is not a security boundary
against a determined attacker with a kernel bug, and the warning in Claude
Code's own dev container page applies here too - a hostile repository can
still exfiltrate anything the container can reach, which is the project and
the network. It is a boundary against the thing that actually happens: an
agent that misreads an instruction and deletes, rewrites or reads the wrong
tree.

`podman` is that container with no daemon behind it, and rootless by default -
which on Linux is the difference between a fence and membership of a group
that is root in all but name. One flag separates the two engines, and it is
the one that matters: see `keep_id`. They keep an image store each, so the
same tag names two images and every image question has to say which engine it
is asking.

`bwrap` is the same fence drawn without a container. Bubblewrap makes a mount
namespace and runs the agent in it, so the agent is an ordinary process of
yours with an extraordinary view of the disk: the project at its own path, a
home of ours over the top of yours, `/usr` and `/etc` read-only, and nothing
else. No daemon, no image, no rebuild - and, the reason it is worth having at
all, the host's own toolchain. A container image has to be taught python,
cargo and a jdk before a project can be built in it, once per project and
again whenever the project moves on; a namespace inherits the compilers you
already have, because they are still /usr's. What it gains in convenience it
gives up in isolation, and `bwrap_command` says exactly where: the kernel,
the uid and the network are shared. It is written from bubblewrap's
documentation and has never been run - Linux only, and this was written on a
Mac - which `bwrap_command` also says.

The three things that make this fit sticky rather than sit beside it:

*The pane runs the container.* tmux starts `docker run -it ...` as the tab's
command, the docker client hands the container's stdio to that pty, and the
agent draws into the pane exactly as it did before. tmux, sticky, the
sidebar, the notes and the placer all stay on the host and none of them can
tell the difference: they read the pane, not the process.

*The project is at the same path inside.* `-v /Users/you/Code/thing` onto
`/Users/you/Code/thing` rather than onto `/workspace`, so every path either
side says is the same path - which matters most where the agent writes down
what it called the conversation, because the directory it writes it in is
named after the project's own path.

*The home comes back out.* The container's home is a directory of ours on the
host, so the login survives a rebuild and the transcript the sidebar reads -
the record that says the agent has run out of turns - is a file we can open
without entering the container at all. `home_of` is how a tab says where.

The command line is the record. `container_command` puts the container in
front of the agent's own command, `split_command` takes it off again, and
everything that edits a command line - adding the conversation id, taking it
out again for a new tab, asking which one it names - goes through
`split_command` first, so a flag meant for the agent can never land on
`docker run`. It finds its way by the `STICKY_SANDBOX=<fence>` the composer
always puts last, which is why none of that cares which engine ran it.

Two engines, one shape. `docker` and `podman` differ in one thing that
matters and several that do not. The one that matters is who the container
runs as: docker's daemon is root, so `--user 501:20` is simply obeyed, while
rootless podman has already put you in a user namespace where your own uid is
the container's root and uid 501 inside is subuid 100500 outside - the same
`--user` would leave the files it wrote in your project owned by a number you
have no account for, and running without it would hand the agent root, which
Claude Code refuses to skip permission prompts as. `--userns=keep-id` is the
flag that undoes that, and the explicit `keep-id:uid=,gid=` form is the one
used here, because on macOS the user podman is mapping is the Linux user
inside the machine VM - `core`, with a gid of its own - and not the account
whose uid the image's `agent` was built with. See `container_command`.

The several that do not matter, and were checked rather than assumed: `-e
NAME` with no value takes the value from the host environment on both and is
silently dropped on both when there is none; `--init`, `--label` and
`--filter label=` behave the same; a locally built short tag resolves to the
local image rather than a registry; and a `podman run` client asked to stop
forwards that to its container exactly as a docker client does, which is what
`drain` relies on. The one thing that is not shared is the image store: the
same tag built by each engine is two images, and `image_built` has to ask the
engine the tab will actually use.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

from . import netgate
from .agents import Agent, conversation_file
from .util import STATE_HOME, shell_quote

# ------------------------------------------------------------------ layout

# Where the container's home lives on the host: one directory per agent
# profile, because a login, a shell history and a package cache belong to the
# agent that wrote them rather than to all of them at once.
def sandbox_dir() -> str:
    return os.path.join(STATE_HOME, "sandbox")


def agent_home(agent: str) -> str:
    """The host directory a sandboxed `agent` tab gets as its home.

    One home per agent and not one per agent and engine, which was a real
    question: a home written into by two containers that disagreed about who
    you are is a home half of whose files the other one cannot read. It is
    the same home because both engines are made to run as the same uid - see
    the `keep_id` row of the fence table - so a login docker wrote is a login
    podman can use, and `C-g B` from a docker tab to a podman one carries no
    conversation anywhere because the conversation is already there. The cost
    of being wrong about that is a permission error in a tab, which is loud;
    the cost of splitting them would have been a second sign-in and a
    transcript the sidebar reads from the wrong directory, which is quiet.
    """
    return os.path.join(sandbox_dir(), agent)


# Where that directory is mounted. Fixed, because it is written into every
# command line we generate and parsed back out of them: see `home_of`.
CONTAINER_HOME = "/home/agent"

# The image a container tab runs, and the file it is built from. The file is
# written once and never rewritten - it is yours to edit from then on, and
# `sticky-chat sandbox --build` picks up what you changed.
#
# One tag for every engine, rather than `sticky-agent-podman:latest` beside
# it. docker and podman keep separate image stores, so this one name is
# already two images and there is nothing for them to collide over - and a
# tag is a name for what an image is, which is the same thing built from the
# same Dockerfile either way. What follows from the stores being separate is
# that "is it built" has an answer per engine rather than per machine: every
# question about the image carries the cli that is being asked, and
# `sticky-chat sandbox` prints one line per fence rather than one for the
# image.
DEFAULT_IMAGE = "sticky-agent:latest"

# Set inside the container so the agent can tell it is fenced, and - because
# `container_command` always puts it last of the engine's own arguments - the
# word that tells our parser where those arguments end and the agent's begin.
# Its value is the fence's name, so a line records which fence it carries and
# not merely that it carries one.
FENCE_ENV = "STICKY_SANDBOX"

# What the namespace fence binds read-only: the parts of the host's root that
# have to exist before any program starts. `MUST_BIND` because a Linux
# without /usr or /etc is not one anything runs on, and failing loudly beats
# a tab that comes up unable to find `sh`. `MAY_BIND` because which of the
# rest a distribution has is its own business - a merged-usr machine has
# /bin as a symlink, a 32-bit one has /lib32, and /etc/resolv.conf is a
# symlink into /run on every machine whose resolver writes it there - three
# of them, because systemd-resolved, resolvconf and NetworkManager each
# choose a different directory, and a fence that has the network but no
# names to use it on fails as "could not reach the API". So
# `--ro-bind-try` takes what is there and passes over what is not.
#
# Fixed lists, rather than a look at this disk as the line is built, because
# the line is written down in a window record and replayed later - by
# `resume`, possibly on another day. A command line that means something
# different on the machine that replays it is a bug nobody finds.
MUST_BIND = ("/usr", "/etc")
MAY_BIND = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/opt", "/sys",
            "/run/systemd/resolve", "/run/resolvconf",
            "/run/NetworkManager")

# How a namespace tab carries the marker. It has to be one word of the form
# NAME=value, because that is what every parser of ours looks for, and bwrap
# spells its own environment `--setenv NAME VALUE`, which is two words and
# would be found by none of them. `env` says it in one, and then execs the
# agent rather than staying between it and the pane. By absolute path - the
# one path every Linux agrees on - so the fence does not depend on the PATH
# it happened to inherit.
ENV_PROGRAM = "/usr/bin/env"

DOCKERFILE = """\
# The image a sandboxed sticky-chat tab runs in.
#
# Written by sticky-chat the first time a tab asked for a container, and
# never rewritten: this file is yours now. Add the toolchain your projects
# build with, then `sticky-chat sandbox --build` to pick the changes up.
#
# What a tab mounts into it: the project at its own absolute path, and
# ~/.sticky/sandbox/<agent> as /home/agent. Nothing else of the host is
# visible from in here.

# What the image is built on. Node's own image unless sticky-chat says
# otherwise, and on an Ubuntu or Debian host it does: it names the host's own
# release, so that programs built out there - a Python environment on a
# shared drive, most of all - find the C library they were built against in
# here. A host venv is a symlink to the host's /usr/bin/python3, and that
# python on an older libc is "GLIBC_2.38 not found".
ARG BASE=node:22-bookworm-slim
FROM node:22-bookworm-slim AS node
FROM ${BASE}
# Node and npm, from the image that has them, onto whatever BASE is. A no-op
# when BASE is that image.
COPY --from=node /usr/local/ /usr/local/

# apt fetches as the unprivileged `_apt` user, and in a rootless container
# whose uid map holds a single id that cannot be done: "setgroups 65534
# failed - Operation not permitted", then "Method http has died
# unexpectedly", and a build that stops here at step 2. A podman on a machine
# with no /etc/subuid ranges is the usual way to meet it. Fetching as root is
# apt's own documented way out, and in an image built once from a file you
# can read there is nothing for the separation to protect.
RUN echo 'APT::Sandbox::User "root";' > /etc/apt/apt.conf.d/00no-sandbox

# python3 because a host venv's interpreter is /usr/bin/python3: with the
# base matched to the host it is the same minor version, and the venv runs.
# A C compiler because things compile at run time without saying so: Triton
# builds a small helper the first time a kernel runs, and pip builds what
# has no wheel - both against Python's headers, which is python3-dev.
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y \\
        --no-install-recommends \\
        ca-certificates curl git less procps ripgrep python3 python3-venv \\
        gcc libc6-dev python3-dev \\
    && rm -rf /var/lib/apt/lists/*

# What an agent asked for and you approved (`sticky-request --pkg`, C-g G):
# sticky-chat passes the list when it builds. Keep these lines in a file you
# have made your own, or approved packages are not installed.
ARG PACKAGES=""
LABEL sticky-chat.packages="$PACKAGES"
RUN if [ -n "$PACKAGES" ]; then apt-get update \\
    && DEBIAN_FRONTEND=noninteractive apt-get install -y \\
        --no-install-recommends $PACKAGES \\
    && rm -rf /var/lib/apt/lists/*; fi

# The agents. They do not update themselves in here (see the end of this
# file), so the image is the version, and `sticky-chat sandbox --build` is
# the update: it passes today's date as AGENTS, which makes these two steps
# run again while everything above comes from the cache.
ARG AGENTS=0
RUN echo "agents as of $AGENTS" && npm install -g @anthropic-ai/claude-code
RUN echo "agents as of $AGENTS" && npm install -g @openai/codex

# The user the agent runs as: you, by number. A container writing into the
# bind-mounted project as anybody else leaves you files you cannot edit, and
# an agent running as root is an agent that refuses to skip permission
# prompts. The account exists rather than being conjured by `--user` alone
# because node asks the system who it is running as, and a number with no
# name behind it is an error rather than an answer.
ARG UID=1000
ARG GID=1000
#
# The chown is allowed to fail. A rootless podman with no /etc/subuid ranges
# has one uid to give - yours, which is root in here - and handing a
# directory to a number it cannot map is "Invalid argument". Nothing is lost
# by that: the tab mounts its own directory over /home/agent, and on such a
# machine the agent runs as this root, which outside is you.
#
# An account that already has your number goes first: node's image has a
# `node` at 1000 and Ubuntu's an `ubuntu`, and 1000 is who most people on
# Linux are - `useradd` would stop the build on "UID is not unique".
RUN old=$(getent passwd $UID | cut -d: -f1); \\
    if [ -n "$old" ] && [ "$UID" != 0 ]; then userdel "$old" || true; fi; \\
    groupadd -g $GID agent 2>/dev/null || true; \\
    useradd -u $UID -g $GID -d /home/agent -s /bin/bash agent \\
    && mkdir -p /home/agent && (chown $UID:$GID /home/agent || true)
ENV HOME=/home/agent
# The image is the version. An agent that updated itself inside a container
# that is thrown away at exit has updated nothing.
ENV DISABLE_AUTOUPDATER=1
WORKDIR /home/agent
"""


# ------------------------------------------------------------------ fences


@dataclass(frozen=True)
class Fence:
    """One way of fencing an agent in, and what to say about it."""

    name: str
    label: str
    blurb: str                  # one line: what the agent can reach
    # The second half of the answer, for `sticky-chat sandbox` rather than
    # for the prompt: what this fence asks of you. A prompt you see every
    # time you open a tab is not the place for a paragraph, and the question
    # it has to answer is "how much do I trust this agent with this
    # repository" - but the thing people are caught by is the other
    # question, which is what the fence costs to keep working.
    costs: str = ""
    needs: str = ""             # the program that has to be installed
    tested: bool = True         # whether anybody has run a tab behind it
    caveat: str = ""            # what exactly is unproven, when some of it is
    # The program that runs the container, for a fence that has one. Apart
    # from `needs` because the two are not the same question: `needs` is what
    # has to be on the path before the fence can be offered, and this is what
    # gets a `run`, a `build` and an `image ls` typed at it. A fence that
    # fences without an engine - a chroot, a seccomp profile - needs the
    # first and has nothing to put in the second.
    cli: str = ""
    # What to say when the cli is installed but will not answer. One per
    # fence because the fix is not the same: docker has a daemon to start and
    # podman, on anything but Linux, has a virtual machine.
    down: str = ""
    # Whether a container of this engine has to be told to keep your uid.
    # Rootless podman maps your own uid to root inside the container and
    # everything above it to subuids, so `--user <you>` means a subuid there
    # and files written into the bind-mounted project come back owned by a
    # number with no account behind it. `--userns=keep-id` is what makes the
    # uid inside the container the one outside it. docker's daemon is root
    # and needs none of this; asking it for `keep-id` would be an error.
    #
    # Checked on macOS, where podman's engine lives in a virtual machine and
    # virtiofs hands files back owned by you whatever the container thought.
    # On Linux, where it is the uid that decides, this is the flag podman
    # documents for it - and it needs the subuid ranges a distribution's
    # `useradd` normally writes into /etc/subuid: a machine without them has a
    # podman that runs and a `keep-id` that will not.
    keep_id: bool = False
    # How many of the fence's own words come after the marker before the
    # agent's command starts. The container has one, the image; bubblewrap
    # has none, because it ends its own arguments with `--` and the marker
    # is the `env NAME=value` that follows. `split_command` reads the fence
    # name out of the marker and asks here, so where the boundary is gets
    # declared once by the fence rather than counted in four callers.
    #
    # Defaults to the container's shape rather than to none, because that is
    # the shape a fence that runs an image has and the next one along will
    # be one. A wrong answer here splits a command line in the wrong place,
    # which is a conversation id landing in the middle of a runner's
    # arguments, so the default is the one that is right more often.
    follows: int = 1
    # Whether a tab behind this fence runs an image that has to be built
    # first. The container does, which is what `ensure_image`, the
    # Dockerfile and `runs_in_image` are all for; a namespace runs the
    # host's own programs, so there is nothing to build and the question
    # "is the agent in there" is a question about paths instead.
    uses_image: bool = False


OFF = Fence(
    name="off",
    label="no fence",
    blurb="no protection: the agent can access every file your account "
          "can",
)

DOCKER = Fence(
    name="docker",
    label="container",
    blurb="container: the agent can access only this project",
    costs="requires an image, built once (takes a few minutes); tools "
          "required by your project must be added to the Dockerfile; the "
          "agent must be signed in once inside the container",
    needs="docker",
    cli="docker",
    down="the docker daemon is not running",
    follows=1,                  # the image, which the marker sits in front of
    uses_image=True,
)

PODMAN = Fence(
    name="podman",
    label="container",
    # Said whole, and not as "the same as docker": on a machine with no
    # docker the row above this one is a grey line, and a description that
    # leans on it describes nothing. What the two share is a note at the end.
    blurb="container: the agent can access only this project (like docker, "
          "but without a daemon)",
    costs="requires an image, built once (takes a few minutes); tools "
          "required by your project must be added to the Dockerfile; the "
          "agent must be signed in once inside the container (images are "
          "not shared with docker)",
    needs="podman",
    cli="podman",
    down="podman is not running; on macOS or Windows: podman machine start",
    keep_id=True,
    follows=1,                  # the image, as docker's
    uses_image=True,
)

# Untested, in the sense `agents.py` uses the word: written from bubblewrap's
# own documentation and its argument parser, checked as far as a command line
# can be checked without a kernel that has namespaces, and never once run.
# The caveat is not "it might not work" but which part is unproven - see
# `bwrap_command`, which is where the reasoning it was written from is.
BWRAP = Fence(
    name="bwrap",
    label="Linux namespaces",
    blurb="namespace: the agent can access this project and the system's "
          "installed tools, but not your home directory",
    costs="no image required; Linux only",
    needs="bwrap",
    follows=0,                  # nothing: `--` and the marker end the line
    tested=False,
    caveat=("the command line it composes is checked and bwrap itself has "
            "never run it: it is Linux only and this was written on a Mac"),
)


FENCES = (OFF, DOCKER, PODMAN, BWRAP)
# The order a fence is chosen in when nobody has chosen: see `suggested_fence`.
PREFERRED = (PODMAN, DOCKER, BWRAP)

# What is true of all of them, and so belongs under the list rather than in
# any one row. Each is something people are caught by: an agent that can
# reach the API can reach anything else it likes through the same hole; a
# container's compilers are the image's, which is how a tab in a box came to
# be unable to run the tests of the project it was boxed for; "nothing else
# of yours" means nothing - a mounted share, a sibling checkout and /Volumes
# are all simply absent, which is the fence working and reads as a missing
# disk until you know it; and the last one is the minutes, which is the half
# of the answer the row has no room for and the half somebody choosing a
# container at a prompt has no other way of learning before it starts.
FENCE_NOTES = (
    "no sandbox restricts network access: the agent could send out "
    "anything it can read",
    "to give the agent access to another folder: sticky-chat grant PATH "
    "(add --write to permit writing)",
)


def fence_named(name: str) -> Fence | None:
    for fence in FENCES:
        if fence.name == (name or "").strip().lower():
            return fence
    return None


def fence_choices() -> str:
    """The names for --help, the same way `agent_choices` says them: a fence
    nobody has run says so where it is offered, not in a paragraph
    elsewhere."""
    return ", ".join(fence.name if fence.tested else f"{fence.name} (untested)"
                     for fence in FENCES)


def fence_notes() -> tuple:
    """`FENCE_NOTES` as they are true now: the first is about a network
    nobody restricts, and with the network fence on somebody does."""
    if not net_on():
        return FENCE_NOTES
    return ("a fenced tab's network is held to the hosts and "
            "repositories on its list (C-g G shows it); a tab without a "
            "sandbox can send out anything it can read",
            *FENCE_NOTES[1:])


def unavailable(fence: Fence) -> str:
    """Why this fence cannot be used here, or empty if it can.

    Asked before a tab is opened rather than after, because a container that
    turns out not to be there takes the tab with it: the pane's command
    fails, the pane dies, and what is left on screen is a sidebar with
    nothing beside it.
    """
    if not fence.needs:
        return ""
    if fence is BWRAP and sys.platform != "linux":
        # Named for what it is rather than for what is missing. Bubblewrap
        # fences with namespaces, and a machine with no namespaces to
        # unshare has no bwrap to install either: "bwrap is not installed"
        # would send somebody looking for a package that does not exist,
        # and on a Mac that is a brew search and ten minutes.
        return "bwrap works only on Linux"
    if fence is BWRAP and not shutil.which(fence.needs):
        # Said with the package name, because the program is `bwrap` and the
        # package is `bubblewrap` everywhere - which is the kind of
        # difference that costs somebody an `apt install bwrap` and then a
        # search to find out why it was not that.
        return "bwrap is not installed (the package is called bubblewrap)"
    if not shutil.which(fence.needs):
        return f"{fence.needs} is not installed"
    if fence.cli and not daemon_running(fence.cli):
        return fence.down or f"{fence.cli} is not answering"
    if fence is BWRAP:
        return namespaces_refused()
    return ""


# Asked once per process, and asked early. The answer costs the best part of
# a second - it is a round trip to a daemon - and every prompt that offers a
# fence needs it. A second of silence in front of a prompt is a second of
# keystrokes typed into nothing, because a prompt puts the terminal into raw
# mode as it starts and that throws away whatever was typed before it got
# there: it cost a `C-u`, and the tab opened on a path with itself in it
# twice. So `warm_up` asks in the background while you are still answering
# an earlier question, and by the time the fence is offered it is known.
#
# One answer per engine, because a machine can have both installed with only
# one of them up: a single cached boolean would have had podman inherit
# docker's answer, offered a fence that cannot start and taken the tab with
# it.
_DAEMON: dict[str, bool] = {}
_ASKING = threading.Lock()


def daemon_running(cli: str = DOCKER.cli) -> bool:
    """Whether `cli` has something behind it that will answer.

    Asked with a bare `info` and no `--format`. The template that was here
    before, `{{.ServerVersion}}`, is a docker field: podman's `info` has no
    such key, so the template fails to execute, podman exits non-zero, and a
    probe that only reads the exit status concludes the engine is down while
    it is running containers. A field neither of them shares is not worth the
    round trip it would save.
    """
    with _ASKING:
        if cli in _DAEMON:
            return _DAEMON[cli]
        try:
            done = subprocess.run([cli, "info"], capture_output=True,
                                  text=True, timeout=20)
            answer = done.returncode == 0
        except (OSError, subprocess.SubprocessError):
            answer = False
        _DAEMON[cli] = answer
        return answer


# The same question for the namespace fence: will this kernel make the
# namespaces? Asked by running bwrap rather than by reading a setting,
# because there is no one setting to read - Debian had
# `kernel.unprivileged_userns_clone`, Ubuntu 24.04 decides it per binary in
# an AppArmor profile, RHEL had a maximum of zero for a while, and a bwrap
# that is setuid root needs none of them to be right. Reading any one of
# them and guessing would refuse a machine that works, which is the worse
# mistake: the fence you cannot turn on is the fence you run without.
#
# Cheap where the docker question is slow - a namespace is a syscall, not a
# round trip to a daemon - but it is still a process, so it is asked once and
# kept, and `warm_up` asks it in the background like the other. Its own lock,
# so the daemon question timing out cannot hold this answer up behind it.
#
# A list of one, which may be the empty string: "" means the kernel is
# willing, and a list holding "" is still a list that has been filled in.
_NAMESPACES: list[str] = []
_PROBING = threading.Lock()


def namespaces_refused() -> str:
    """Why bwrap will not start here, or empty if it will.

    The smallest sandbox bubblewrap documents, asking for exactly the
    namespaces a tab asks for, running the smallest program there is. What
    comes back when it fails is bwrap's own first line - "No permissions to
    creating new namespace" and its relatives - which is a better message
    than anything we could write, because it is the message the person
    searching for it will find.
    """
    with _PROBING:
        if _NAMESPACES:
            return _NAMESPACES[0]
        try:
            done = subprocess.run(
                ["bwrap", "--ro-bind", "/", "/", "--unshare-all",
                 "--share-net", "--die-with-parent", "true"],
                capture_output=True, text=True, timeout=20)
            said = "" if done.returncode == 0 else next(
                (line.strip() for line in (done.stderr or "").splitlines()
                 if line.strip()),
                f"bwrap would not start (it exited {done.returncode})")
        except (OSError, subprocess.SubprocessError) as exc:
            said = f"bwrap would not start: {exc}"
        _NAMESPACES.append(said)
        return said


# The third question, and only rootless podman on Linux has to be asked it:
# how many uids does this account have to give a container? Normally 65537 -
# your own and the subuid range `useradd` wrote into /etc/subuid - and
# `keep-id` spends them putting you at your own number. A managed machine
# whose accounts come from a directory often has no range at all, and then
# the map is one line long: container root is you, and there is nobody else.
# `keep-id:uid=` cannot be had there, and does not need to be - see
# `container_command`.
#
# Asked of podman rather than read out of /etc/subuid, because ranges can
# come from a directory service too and the map podman would actually use is
# the only answer that counts. Kept per cli like the daemon's.
_ONE_UID: dict[str, bool] = {}
_COUNTING = threading.Lock()


def one_uid(cli: str = "podman") -> bool:
    """Whether a rootless `cli` here maps your uid and no other.

    False wherever the question does not arise: off Linux the engine is in a
    virtual machine with an account of its own, root has every uid already,
    and an engine that will not answer is not one a tab is about to use.
    """
    if sys.platform != "linux" or not os.getuid():
        return False
    with _COUNTING:
        if cli not in _ONE_UID:
            try:
                done = subprocess.run(
                    [cli, "unshare", "cat", "/proc/self/uid_map"],
                    capture_output=True, text=True, timeout=20)
                rows = [line.split() for line in done.stdout.splitlines()
                        if line.strip()]
                _ONE_UID[cli] = (done.returncode == 0 and bool(rows)
                                 and sum(int(row[2]) for row in rows) == 1)
            except (OSError, ValueError, IndexError,
                    subprocess.SubprocessError):
                _ONE_UID[cli] = False
        return _ONE_UID[cli]


def warm_up() -> None:
    """Start finding out what this machine can run, and do not wait for it.

    Every engine that is installed, in parallel: they are independent round
    trips, and the prompt has to print all of them at once.
    """
    for fence in FENCES:
        if (fence.cli and fence.cli not in _DAEMON
                and shutil.which(fence.needs)):
            threading.Thread(target=daemon_running, args=(fence.cli,),
                             daemon=True).start()
    if (not _NAMESPACES and sys.platform == "linux"
            and shutil.which(BWRAP.needs)):
        threading.Thread(target=namespaces_refused, daemon=True).start()


# ------------------------------------------------------------- the choosing


def choice_file() -> str:
    return os.path.join(sandbox_dir(), "choice")


def remembered() -> str:
    """The fence chosen last time, or empty if nobody has chosen one yet."""
    try:
        with open(choice_file(), encoding="utf-8") as fh:
            name = fh.read().strip()
    except OSError:
        return ""
    return name if fence_named(name) else ""


def remember(name: str) -> None:
    """Keep this choice as the next tab's default."""
    if not fence_named(name):
        return
    try:
        os.makedirs(sandbox_dir(), exist_ok=True)
        with open(choice_file(), "w", encoding="utf-8") as fh:
            fh.write(name + "\n")
    except OSError:
        pass                            # a default is not worth failing over


def suggested_fence() -> str:
    """What the prompt puts on its line when nobody has chosen yet: the
    strongest fence this machine can actually run.

    Also what `default_fence` falls back on, so an unasked tab gets it too.

    Podman before docker where a machine has both. Rootless podman has no
    daemon running as root, so what gets out of a container is your account
    and not the machine's; docker's daemon is root, and so is what gets out
    of one of its containers. `sticky-chat sandbox --set docker` is the
    answer to wanting the other one, and it is remembered.

    The container first, where there is a choice, because it fences more: a
    namespace shares the host's /usr, the host's kernel and the host's uid,
    and a container shares only the last two.

    And only fences somebody has run. An untested fence is not a thing to
    suggest to a machine that never asked for one, so `bwrap` is listed by
    the prompt, chosen by hand, and from then on remembered like any other
    answer. The day a tab has been taken through it end to end,
    `tested=True` is what puts it in this list.
    """
    for fence in PREFERRED:
        if fence.tested and not unavailable(fence):
            return fence.name
    return OFF.name


def default_fence() -> str:
    """What a tab opens behind when nobody is asked: the answer on record,
    and otherwise the strongest fence this machine can run.

    Fenced unless you said otherwise, because an agent that skips its
    permission prompts on a machine that could have fenced it should not be
    loose for want of a setting. `sticky-chat sandbox --set off` is the
    answer on record that turns it off.

    This inferred once before and was taken back, for what it did rather
    than what it chose: `sticky-chat start` on a machine with docker up
    went away for minutes building an image without a word. That is dealt
    with where it happened - `fence_tab` asks before it builds, builds
    nothing where there is nobody to ask, and opens the tab unfenced, saying
    so, when the fence cannot be had.
    """
    return remembered() or suggested_fence()


def engine_named(name: str = "") -> Fence | None:
    """The fence an image is being built for, or None if `name` has no engine.

    `sticky-chat sandbox --build` has to know which store it is filling now
    that there is more than one. An empty `name` is "the one a new tab would
    open in", so a machine with one engine never has to be told which engine
    it means; a machine with both builds for the fence its tabs are actually
    using, which is what `--set` and the prompt have been writing down all
    along. docker last of all rather than nothing, so that a machine with no
    engine at all is told what is missing instead of being asked to rephrase.
    """
    if name:
        fence = fence_named(name)
        return fence if fence and fence.cli else None
    preferred = fence_named(default_fence())
    if preferred and preferred.cli:
        return preferred
    for fence in PREFERRED:
        if fence.cli and not unavailable(fence):
            return fence
    return DOCKER


# ------------------------------------------------------------------ the image


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# Two kinds of image, and the words for them are the ones said wherever
# somebody reads about either: the shared environment image, which every
# project runs in until it says otherwise, and a project-specific
# environment image, which one project has branched off onto.
#
# A project's own is independent of the shared one and not a layer on it,
# which is the whole of why it exists: the shared image goes on changing -
# other projects' packages, a newer recipe - and a project that branched
# off is not to change with it, nor to have its tabs' image rebuilt under
# them for a package some other project asked for. So it has everything
# the shared one has, apart: a tag of its own, a Dockerfile of its own
# (the shared one as it was on the day, and yours to edit from then on),
# and a package list of its own, in a directory named as the tag is.
#
# The tag is made from the project's path, so that the tag alone says
# which directory an image is built from and nothing has to be looked up:
# `build_image`, `installed_packages` and `packages` take an image and
# find the recipe and the list that are that image's.
SHARED_NAME = "shared environment image"
PROJECT_NAME = "project-specific environment image"
PROJECT_TAG = re.compile(r"sticky-agent-([0-9a-f]{12}):latest")


def project_key(project: str) -> str:
    return _digest(os.path.abspath(project))[:12]


def project_image(project: str) -> str:
    """The tag of the project-specific environment image `project` has, or
    would have."""
    return f"sticky-agent-{project_key(project)}:latest"


def is_project_image(image: str) -> bool:
    return bool(PROJECT_TAG.fullmatch(image or ""))


def image_name(image: str) -> str:
    """What an image is called where somebody reads it."""
    return PROJECT_NAME if is_project_image(image) else SHARED_NAME


def projects_dir() -> str:
    return os.path.join(sandbox_dir(), "projects")


def recipe_dir(image: str = DEFAULT_IMAGE) -> str:
    """Where the Dockerfile and the package list `image` is built from are
    kept: a directory of its own for a project-specific environment image,
    and the sandbox's for everything else."""
    found = PROJECT_TAG.fullmatch(image or "")
    return (os.path.join(projects_dir(), found.group(1)) if found
            else sandbox_dir())


def project_dir(project: str) -> str:
    return recipe_dir(project_image(project))


def branched(project: str) -> bool:
    """Whether `project` runs on a project-specific environment image."""
    return os.path.exists(os.path.join(project_dir(project), "in-use"))


def image_for(project: str) -> str:
    """The image a fenced tab opened for `project` runs in: its own where
    it has branched off, and the shared one otherwise.

    The one place that is decided. A tab opened, moved, restarted after a
    grant or put back by `resume` asks here, and so does the review that
    shows what the image holds - so that a project which branched off is
    never half on one image and half on the other by which key was
    pressed. An image named on the command line is not this function's
    business: whoever has one uses it instead of asking.
    """
    return project_image(project) if branched(project) else DEFAULT_IMAGE


def kept_image(project: str) -> bool:
    """Whether `project` has had a project-specific environment image
    before and its recipe and list are still here - in use or not."""
    return os.path.exists(packages_file(project_image(project)))


def branch_recipe(project: str) -> str:
    """Give `project` a recipe of its own to build from: the shared
    Dockerfile as it is now, copied. Empty when it is there.

    Copied and not pointed at, because from here on the two are edited
    and replaced apart. One the project already has - it branched off
    before, and switched back - is kept as it was left, with its list:
    switching back deletes nothing, so that branching again is not
    starting again.
    """
    image = project_image(project)
    if kept_image(project) and os.path.exists(dockerfile_path(image)):
        return ""
    try:
        os.makedirs(recipe_dir(image), exist_ok=True)
        shutil.copyfile(write_dockerfile(), dockerfile_path(image))
    except OSError as exc:
        return f"could not copy the Dockerfile for {project}: {exc}"
    return ""


def tag_image(source: str, target: str, cli: str) -> bool:
    """Give the image `source` the name `target` as well, in `cli`'s
    store. No build and no copy: a second name for the same layers, which
    stays on them when the first name moves to a newer build."""
    try:
        done = subprocess.run([cli, "tag", source, target],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def use_project_image(project: str, on: bool = True) -> None:
    """Write down that `project` runs on its project-specific environment
    image from now on, or - `on` false - on the shared one again.

    Only the mark is taken away by switching back. The Dockerfile, the
    list and the image itself stay: a tab of the project that has not
    restarted yet is still running in that image, and deleting under it
    is not ours to decide.
    """
    folder = project_dir(project)
    mark = os.path.join(folder, "in-use")
    if not on:
        try:
            os.remove(mark)
        except OSError:
            pass
        return
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "project"), "w", encoding="utf-8") as fh:
        fh.write(os.path.abspath(project) + "\n")
    with open(mark, "w", encoding="utf-8") as fh:
        fh.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n")


def project_images() -> list[tuple[str, str, bool]]:
    """Every project-specific environment image there is a recipe for, as
    (project, tag, whether the project is using it), by project."""
    found = []
    try:
        keys = sorted(os.listdir(projects_dir()))
    except OSError:
        return []
    for key in keys:
        tag = f"sticky-agent-{key}:latest"
        if not is_project_image(tag):
            continue
        try:
            with open(os.path.join(projects_dir(), key, "project"),
                      encoding="utf-8") as fh:
                project = fh.read().strip()
        except OSError:
            continue
        if project:
            found.append((project, tag, os.path.exists(
                os.path.join(projects_dir(), key, "in-use"))))
    return sorted(found)


def own_items(project: str, asked: bool = False) -> list[dict]:
    """The row that moves `project` between the two kinds of image, for
    the checklist: onto an image of its own where it is on the shared one,
    and back where it is not. One row, and never both - there is nothing
    to switch back from until it has branched off."""
    row = {"kind": "own", "on": False, "write": False, "held": False,
           "missing": False, "asked": False}
    if branched(project):
        return [{**row, "group": PROJECT_NAME, "mode": "switch",
                 "to": "shared",
                 "label": f"back to the {SHARED_NAME}",
                 "note": f"(the {PROJECT_NAME} is kept, not deleted; "
                         f"package rows are left as they are; restarts "
                         f"the tab)"}]
    return [{**row, "group": f"{PROJECT_NAME}: asked for" if asked
             else PROJECT_NAME, "mode": "branch", "to": "project",
             "label": f"give this project a {PROJECT_NAME}",
             "note": "(the one it had before, with the package list it "
                     "had then; restarts the tab)"
             if kept_image(project) else
             f"(starts as the {SHARED_NAME} is now, then changes apart "
             f"from it; restarts the tab)",
             "on": asked, "asked": asked}]


def dockerfile_path(image: str = DEFAULT_IMAGE) -> str:
    return os.path.join(recipe_dir(image), "Dockerfile")


def write_dockerfile() -> str:
    """Put the Dockerfile in place if it is not there, and say where it is.

    Yours once you have edited it, and never overwritten then: the point of
    it being a file on disk rather than a string in here is that you can add
    your toolchain to it, and a build that quietly reverted your edits would
    be worse than no file at all.

    One you have not touched is still sticky's, and follows it: what was
    written is remembered by its digest beside the file, and a file that
    still has that digest is replaced when a newer sticky has a newer
    recipe. That is how an agent added to the image reaches a machine that
    built its first image last month. A file from before the digest was kept
    has none and is left alone.
    """
    path = dockerfile_path()
    mark = path + ".written"
    try:
        with open(path, encoding="utf-8") as fh:
            there = fh.read()
    except OSError:
        there = None
    if there is not None:
        try:
            with open(mark, encoding="utf-8") as fh:
                written = fh.read().strip()
        except OSError:
            written = ""
        if not written or _digest(there) != written \
                or written == _digest(DOCKERFILE):
            return path
    os.makedirs(sandbox_dir(), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(DOCKERFILE)
    with open(mark, "w", encoding="utf-8") as fh:
        fh.write(_digest(DOCKERFILE) + "\n")
    return path


def recipe_is_ours(there: str) -> bool:
    """Whether the Dockerfile on disk is one sticky wrote and nobody has
    edited since - the kind the next build replaces with the newer one."""
    try:
        with open(dockerfile_path() + ".written", encoding="utf-8") as fh:
            return _digest(there) == fh.read().strip()
    except OSError:
        return False


def shm_file() -> str:
    return os.path.join(sandbox_dir(), "shm")


SHM_SIZE = re.compile(r"[1-9][0-9]{0,3}[mg]")
SHM_WITH_GPU = "8g"


def valid_shm(size: str) -> bool:
    """A size the engines take, in megabytes or gigabytes: `512m`, `32g`."""
    return bool(SHM_SIZE.fullmatch(size or ""))


def shm_setting() -> str:
    """The shared memory said for container tabs on this machine, or ""."""
    try:
        with open(shm_file(), encoding="utf-8") as fh:
            said = fh.read().strip().lower()
    except OSError:
        return ""
    return said if valid_shm(said) else ""


def set_shm(size: str) -> None:
    """Say it, or with anything that is not a size take it back."""
    os.makedirs(sandbox_dir(), exist_ok=True)
    size = (size or "").strip().lower()
    if valid_shm(size):
        with open(shm_file(), "w", encoding="utf-8") as fh:
            fh.write(size + "\n")
    else:
        try:
            os.unlink(shm_file())
        except OSError:
            pass


def shm_size(fence: Fence) -> str:
    """How large a container tab's /dev/shm is made, or "" for the
    engine's own 64 MB.

    A data loader with workers passes its batches through it, and 64 MB is
    "bus error", or a worker killed, a few steps into training: so a tab
    that is given a card is given room as well, and what was said for this
    machine goes for every tab. A ceiling and not a reservation - memory is
    taken as it is used. A namespace has the machine's own.
    """
    if not fence.cli:
        return ""
    return shm_setting() or (SHM_WITH_GPU if gpu_devices() else "")


def shm_args(fence: Fence) -> list[str]:
    size = shm_size(fence)
    return ["--shm-size", size] if size else []


def shm_items(asked: str = "") -> list[dict]:
    """Shared memory as rows for the checklist: what is set, and what is
    asked for."""
    def row(group, size, held):
        return {"group": group, "label": f"shared memory {size}",
                "kind": "shm", "size": size, "mode": "/dev/shm",
                "note": "" if held else "(restarts the tab)", "on": True,
                "write": False, "held": held, "missing": False}

    have = shm_setting()
    return (([row("memory: set now", have, True)] if have else [])
            + ([row("memory: asked for", asked, False)]
               if valid_shm(asked) and asked != have else []))


def packages_file(image: str = DEFAULT_IMAGE) -> str:
    return os.path.join(recipe_dir(image), "packages")


PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]{1,62}")


def valid_package(name: str) -> bool:
    """A Debian package name and nothing else: the list becomes words on a
    command line run as root while the image is built."""
    return bool(PACKAGE_NAME.fullmatch(name or ""))


def packages(image: str = DEFAULT_IMAGE) -> list[str]:
    """What has been approved for `image` beyond the recipe, in the order
    it was. One list per image: the shared one's is the machine's, because
    every fenced tab of every project that has not branched off runs in
    it, and a project-specific environment image has a list of its own
    that the shared one never reads."""
    try:
        with open(packages_file(image), encoding="utf-8") as fh:
            names = fh.read().split()
    except OSError:
        return []
    return list(dict.fromkeys(n for n in names if valid_package(n)))


def set_packages(names: list[str], image: str = DEFAULT_IMAGE) -> None:
    os.makedirs(recipe_dir(image), exist_ok=True)
    keep = list(dict.fromkeys(n for n in names if valid_package(n)))
    with open(packages_file(image) + ".new", "w", encoding="utf-8") as fh:
        fh.write("".join(name + "\n" for name in keep))
    os.replace(packages_file(image) + ".new", packages_file(image))


def package_items(asked: list | tuple = (), rebuild: bool = False,
                  installed: list | None = None,
                  image: str = DEFAULT_IMAGE) -> list[dict]:
    """The image's extra packages as rows for the checklist: what is in it
    on request, ticked, and what is asked for now - which may be only that
    it is built again, to have what a newer recipe or a newer agent has.

    Of `image`, and headed with which of the two kinds it is: a project
    that has branched off is shown its own list and is not shown the
    shared one's."""
    which = image_name(image)

    def row(group, name, held):
        return {"group": group, "label": name, "kind": "pkg",
                "mode": "install", "note": "" if held
                else "(rebuilds the image, then restarts the tab)",
                "on": True, "write": False, "held": held, "missing": False}

    have = packages(image)
    # Approved and in the image are two things, and the image is the one
    # that is asked: a build that failed, or a store that moved, leaves a
    # list that is ahead of it - and then the build is what is owed.
    owed = [] if installed is None else [
        name for name in have if name not in installed]
    due = rebuild or bool(owed)
    # Always there, so that a build can be had for its own sake: ticked
    # when it was asked for or is owed, and otherwise a row to tick.
    again = {**row(f"{which}: asked for" if due else which,
                   f"build the {which} again", False),
             "kind": "rebuild", "mode": "rebuild", "on": due, "asked": due}
    return ([row(f"{which}: approved, not in the image yet"
                 if name in owed else f"{which}: installed on request",
                 name, True) for name in have]
            + [row(f"{which}: asked for", name, False)
               for name in dict.fromkeys(asked)
               if valid_package(name) and name not in have]
            + [again])


def image_built(image: str = DEFAULT_IMAGE, cli: str = DOCKER.cli) -> bool:
    """Whether the image is here already, in `cli`'s own store.

    Which store is the whole of why the cli is a parameter: docker and podman
    do not share one, so the same tag built by one of them is not there for
    the other, and asking docker whether a podman tab can start would answer
    yes and then respawn a pane onto a `podman run` that pulls nothing and
    dies.

    Asked with `image ls` rather than `image inspect`, which on docker 29
    answers "no such image" for an image it will happily run: the build puts
    a multi-platform index in the containerd store and inspect does not read
    one. A wrong answer here is a rebuild before every tab.
    """
    try:
        done = subprocess.run([cli, "image", "ls", "-q", image],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool(done.stdout.strip())


def host_base(release: str = "/etc/os-release") -> str:
    """The image to build on so that the host's own programs run inside.

    The host's release, where the host is an Ubuntu or a Debian - the two the
    Dockerfile's `apt-get` can be pointed at. Anything built out there then
    meets the C library it was built against: found on an Ubuntu 24.04 whose
    Python environments would not start on the Debian 12 the image used to
    be, for want of glibc 2.38. Empty everywhere else, macOS included, which
    leaves the Dockerfile's own default.

    Spelled with the registry, because podman will not guess one for a short
    name when there is no terminal to ask at.
    """
    if sys.platform != "linux":
        return ""
    said = {}
    try:
        with open(release, encoding="utf-8") as fh:
            for line in fh:
                name, eq, value = line.strip().partition("=")
                if eq:
                    said[name] = value.strip().strip('"')
    except OSError:
        return ""
    version = said.get("VERSION_ID", "")
    if not version:
        return ""
    if said.get("ID") == "ubuntu":
        return f"docker.io/library/ubuntu:{version}"
    if said.get("ID") == "debian":
        return f"docker.io/library/debian:{version}-slim"
    return ""


def build_log() -> str:
    return os.path.join(sandbox_dir(), "build.log")


def run_logged(command: list[str], env: dict | None, quiet: bool):
    """Run a build with everything it prints kept in `build_log` - the last
    build's, whole - and shown as it comes unless `quiet`. The return code,
    and the last lines for a caller that showed none.

    Kept because a build is watched in a pane that closes: what it said
    when it failed was gone with the pane, and "it did not build" had
    nothing to be checked against.
    """
    tail: list[str] = []
    os.makedirs(sandbox_dir(), exist_ok=True)
    with open(build_log(), "w", encoding="utf-8") as log:
        log.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S')}  "
                  f"{' '.join(shell_quote(w) for w in command)}\n")
        log.flush()
        with subprocess.Popen(command, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True,
                              errors="replace", env=env) as job:
            for line in job.stdout:
                log.write(line)
                log.flush()
                tail = [*tail, line.rstrip("\n")][-5:]
                if not quiet:
                    sys.stdout.write(line)
                    sys.stdout.flush()
            code = job.wait()
        log.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S')}  "
                  f"{'built' if not code else f'failed ({code})'}\n")
    return code, tail


def installed_packages(image: str = DEFAULT_IMAGE,
                       cli: str = DOCKER.cli) -> list[str] | None:
    """The requested packages this engine's image really has, read off the
    image; None where it does not say - a recipe of your own without the
    label - and the list on disk has to be believed."""
    try:
        with open(dockerfile_path(image), encoding="utf-8") as fh:
            there = fh.read()
    except OSError:
        there = DOCKERFILE
    # A recipe of sticky's own from before the label is replaced by the
    # next build, so its image is asked too - and, having no label, says
    # that nothing asked for is in it, which offers the build. Not a
    # project's copy: nothing replaces that one.
    if "sticky-chat.packages" not in there and (
            is_project_image(image) or not recipe_is_ours(there)):
        return None
    try:
        done = subprocess.run(
            [cli, "image", "inspect", "--format",
             '{{index .Config.Labels "sticky-chat.packages"}}', image],
            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode:
        return []                       # no such image: nothing is in it
    last = ((done.stdout or "").strip().splitlines()[-1:] or [""])[0]
    return [name for name in last.split() if valid_package(name)]


def build_image(image: str = DEFAULT_IMAGE, cli: str = DOCKER.cli,
                quiet: bool = False,
                extra: list[str] | None = None) -> str:
    """Build the image the tabs run in. Empty string when it worked.

    Output goes where the caller's does, because the first build takes
    minutes and a prompt that sits there saying nothing reads as a hang.

    The same Dockerfile for either engine, and the same build arguments:
    podman reads the file docker wrote, and the account it bakes in is the
    one you are, by number, because that is the uid both engines are then
    told to run as.
    """
    # A project-specific environment image is built from the project's own
    # copy of the recipe, which no newer sticky replaces, and with the
    # project's own list: nothing the shared one has is read here, and
    # nothing of the shared one's is written.
    if is_project_image(image):
        path = dockerfile_path(image)
        if not os.path.exists(path):
            return (f"{image} has no Dockerfile to be built from: {path} "
                    f"is not there")
    else:
        path = write_dockerfile()
    again = build_hint(image, cli)
    # The date, so that the agents are fetched again by the first build of a
    # day and come from the cache for the rest of it. A Dockerfile without
    # the argument is told about one it does not use, which is a warning.
    command = [cli, "build", "-t", image, "-f", path,
               "--build-arg", f"UID={os.getuid()}",
               "--build-arg", f"GID={os.getgid()}",
               "--build-arg", f"AGENTS={time.strftime('%Y-%m-%d')}"]
    base = host_base()
    if base:
        command += ["--build-arg", f"BASE={base}"]
    # The list as it would be, where the caller has one: it is written
    # down only once an image holds it.
    extra = packages(image) if extra is None else [
        name for name in dict.fromkeys(extra) if valid_package(name)]
    if extra:
        try:
            with open(path, encoding="utf-8") as fh:
                takes = "ARG PACKAGES" in fh.read()
        except OSError:
            takes = False
        if not takes:
            # A file you made your own before there was such a list. Said,
            # not patched: a build that quietly left them out would end in
            # the same missing program the request was made over.
            return (f"{path} is your own and has no place for approved "
                    f"packages ({' '.join(extra)}): add them to its "
                    f"apt-get line, or add the lines\n"
                    f'  ARG PACKAGES=""\n'
                    f'  RUN if [ -n "$PACKAGES" ]; then apt-get update && '
                    f"apt-get install -y --no-install-recommends $PACKAGES; "
                    f"fi\nbefore the agents are installed, then "
                    f"`{again}`")
        command += ["--build-arg", f"PACKAGES={' '.join(extra)}"]
    command.append(sandbox_dir())
    fence = engine_named(cli)
    before = image_id(image, cli)
    sweep_images(cli)
    scratch = build_scratch(fence) if fence else ""
    env = {**os.environ, "TMPDIR": scratch} if scratch else None
    try:
        code, last = run_logged(command, env, quiet)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
    if code:
        tail = last if quiet else []
        full = (ids_note(fence) or disk_full(fence)) if fence else ""
        if full:
            return "\n".join([f"{cli} build failed", *tail, full,
                              f"all of it is in {build_log()}"])
        # Where to fix it and how to try again, because a build that failed
        # halfway is a file to edit rather than a mess to clean: what the
        # engine kept is the base image it pulled and the layers it got
        # through, and the next build reuses both. The file is named here so
        # that it does not have to be found.
        return "\n".join([f"{cli} build failed", *tail,
                           f"all of it is in {build_log()}",
                           f"edit {path}, then `{again}` to try again"])
    # Only an image no name is left on. The one this build replaced may be
    # the image a project branched off onto by name, or the shared one a
    # project's first image was a second name for - and an image with one
    # name left is deleted by its id without a word of complaint.
    if before and image_id(image, cli) not in ("", before) \
            and not still_named(before, cli):
        sweep_images(cli, before)
    return ""


def build_hint(image: str, engine: str) -> str:
    """The command that builds `image` for `engine`, to be said."""
    return (f"sticky-chat sandbox --build {engine}"
            + (f" --sandbox-image {image}" if is_project_image(image)
               else ""))


def still_named(image: str, cli: str) -> bool:
    """Whether any tag still names the image with this id. Yes where the
    engine does not say: the question is asked before deleting."""
    try:
        done = subprocess.run([cli, "image", "inspect", "--format",
                               "{{json .RepoTags}}", image],
                              capture_output=True, text=True, timeout=20)
        if done.returncode:
            return False                # no such image: nothing to keep
        last = ((done.stdout or "").strip().splitlines()[-1:] or [""])[0]
        return bool(json.loads(last or "null"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return True


def build_scratch(fence: Fence) -> str:
    """A directory for a rootless build's scratch files, or "" to leave
    the engine to its own.

    It writes each finished layer to a file before it is stored, in
    /var/tmp unless told otherwise - which on a shared machine is the
    system's disk, small and full of other people's things, however much
    room the store itself has. Beside the store instead: that is the disk
    the layers are going to anyway. A TMPDIR of your own is left alone.
    """
    if not fence.keep_id or sys.platform != "linux" \
            or os.environ.get("TMPDIR"):
        return ""
    root, _ = store_place(fence)
    if not root or filesystem_of(root) in NETWORK_FS:
        return ""
    scratch = root.rstrip("/") + "-tmp"
    try:
        os.makedirs(scratch, mode=0o700, exist_ok=True)
    except OSError:
        return ""
    return scratch


def disk_full(fence: Fence) -> str:
    """What to do about a build that ran out of room, or "" if the store's
    disk has some. Asked after a failure, because the engine's own words
    for it are forty lines down and name a scratch file."""
    root, free = store_room(fence) if fence.keep_id else ("", None)
    if free is None or free > BUILD_ROOM:
        return ""
    return (f"the disk its images are kept on is nearly full "
            f"({free / 1024 ** 3:.1f} GB free at {root}): "
            + elsewhere(root))


def elsewhere(root: str) -> str:
    """Where else the store could go, as the end of a sentence."""
    try:
        disk = disk_of(root)
    except OSError:
        disk = None
    others = [(path, free) for path, free in store_candidates()
              if not _same_disk(path, disk)]
    if not others:
        return ("name a directory on a local disk with room, `sticky-chat "
                "sandbox --fix DIR`, and build again")
    return ("`sticky-chat sandbox --fix DIR` moves them, and this machine "
            "has room at " + ", ".join(
                f"{path} ({free / 1024 ** 3:.0f} GB free)"
                for path, free in others[:3]))


def _same_disk(path: str, disk) -> bool:
    at = path
    while at and at != "/" and not os.path.exists(at):
        at = os.path.dirname(at)
    try:
        return disk is not None and disk_of(at) == disk
    except OSError:
        return False


def ensure_image(image: str = DEFAULT_IMAGE, cli: str = DOCKER.cli,
                 quiet: bool = False) -> str:
    """The image, built if this is the first tab to ask for it.

    Once per engine rather than once per machine: a tab that is the first to
    ask podman for it builds it again, in podman's store, however many times
    docker has already built the same tag in its own.
    """
    if image_built(image, cli):
        return ""
    ours = image == DEFAULT_IMAGE or (
        is_project_image(image) and os.path.exists(dockerfile_path(image)))
    if not ours:
        # Somebody else's image: building it from our Dockerfile would
        # produce something that is not what they named, under their name.
        return f"no such image: {image}"
    print(f"sticky: building {image} for {cli} - this happens once per "
          f"engine, and takes a while")
    return build_image(image, cli, quiet=quiet)


# -------------------------------------------------------- wrapping a command


def relabel() -> str:
    """The suffix a bind mount needs on this machine, if any.

    On a distribution with SELinux enforcing - Fedora, RHEL and their
    relatives - a container cannot read a bind mount that is not labelled
    for it, and the tab comes up on a directory it says is empty. `:z`
    labels it shared, which is the right one for a project you also work in
    outside the container; `:Z` would take it for this container alone.
    Nothing on macOS, where the mount is a filesystem of its own.
    """
    try:
        with open("/sys/fs/selinux/enforce", encoding="utf-8") as fh:
            return ":z" if fh.read().strip() == "1" else ""
    except OSError:
        return ""


def container_command(command: str, project: str, agent: Agent,
                      fence: Fence = DOCKER,
                      image: str = DEFAULT_IMAGE,
                      extra: list[str] | None = None) -> str:
    """`command`, to be run inside a container that can reach `project`.

    The same line for docker and for podman, down to the order of the words,
    because the two take the same arguments for all of this and a line that
    forked by engine would be a line that has to be read back by engine.

    The container's arguments, and why each one:

    `--rm`, `-it`, `--init`: a tab is a terminal session, it goes when the
    pane goes, and something has to reap what the agent spawns.

    `-v project:project` and `-w project`: the same absolute path inside as
    out. A tab on `/Users/you/Code/thing` is the only part of your disk in
    there, and everything either side says about a path agrees.

    `-v home:/home/agent` with `-e HOME`: the login, the shell history and
    the agent's own transcripts, kept on the host so they survive the
    container and can be read from outside it - which is how the sidebar
    knows the agent has run out of turns.

    `--user`: as whoever you are, so that what the agent writes into the
    project is owned by you and not by root, and so that an agent which
    refuses to skip permission prompts as root will start.

    `--userns=keep-id:uid=,gid=`, for an engine whose table row asks for it:
    the same sentence again, said in the one place it is not already true.
    Rootless podman runs the container inside a user namespace it made
    before we got here, and in that namespace your own uid is already root
    and the numbers above it are subuids - so `--user 501:20` alone picks a
    subuid, the project fills up with files owned by 100500, and dropping
    `--user` instead hands the agent root. `keep-id` maps you to you. The
    explicit `uid=,gid=` form rather than the bare flag because the user
    podman is mapping is the one its engine runs as, which on macOS is the
    Linux account inside the machine VM and not the account whose numbers the
    image's `agent` was built with: spelling them out says what the container
    should see rather than hoping the two agree. Skipped when you are root,
    where there is no namespace to undo and podman calls it an error.

    Neither of the two, and `-e IS_SANDBOX=1` instead, where `one_uid` says
    the account has no subuid range. `keep-id` needs a range to move you
    out of the way of root, and a machine without one has a map of a single
    line: root inside is you outside, so running as root *is* running as
    you, and what the agent writes into the project comes back yours. Seen
    on a managed Ubuntu 24.04 with podman 4: `id` said 0 inside and the file
    it touched was the user's own outside. What nobody has yet watched there
    is a whole tab.

    Then the agent's own environment by name, so a variable the pane was
    given - which conversation this is, which key sticky has taken - reaches
    the agent through the container rather than stopping at it. By name on
    both engines: each takes the value from its client's own environment, and
    each drops the argument without complaint when there is no such variable.
    """
    home = agent_home(agent.name)
    here, label = os.path.abspath(project), relabel()
    args = [
        fence.cli, "run", "--rm", "-it", "--init",
        "--label", "sticky-chat=agent",
        "-v", f"{here}:{here}{label}",
        "-w", here,
        "-v", f"{home}:{CONTAINER_HOME}{label}",
        "-e", f"HOME={CONTAINER_HOME}",
    ]
    if fence.keep_id and one_uid(fence.cli):
        # No `--user` and no `keep-id`: the container's root is the only
        # account there is, and it is you. `IS_SANDBOX` is how Claude Code is
        # told that this root is a fenced one, which is the condition it
        # puts on skipping permission prompts as root.
        args += ["-e", "IS_SANDBOX=1"]
    else:
        args += ["--user", f"{os.getuid()}:{os.getgid()}"]
        if fence.keep_id and os.getuid():
            args += ["--userns",
                     f"keep-id:uid={os.getuid()},gid={os.getgid()}"]
    # By name, with no value: the engine takes these from the pane's own
    # environment, which is where tmux put them when the tab was opened.
    # `TMUX_PANE` with them: it is how a container is found again from
    # the tab it runs in, which is what `C-g j` lists the jobs of.
    for name in ("TERM", "COLORTERM", "LANG", "LC_ALL", "TMUX_PANE",
                 *(name for name, _ in agent.env)):
        args += ["-e", name]
    # An API key or a token if you work that way. Not mounted, not copied:
    # named, so it is the host's environment that decides whether there is
    # one, and a machine without one logs in inside the container instead.
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                 "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
        if os.environ.get(name):
            args += ["-e", name]
    args += list(extra or [])
    # Last of the container's arguments, always: `split_command` finds this
    # word and counts two - itself and the image - to reach the agent's own
    # command. Its value is the fence's name rather than the engine's, which
    # is the same word for both of these but is what `fenced_by` answers and
    # what `C-g b` has to be able to take back off.
    args += ["-e", f"{FENCE_ENV}={fence.name}", image]
    return " ".join([*(shell_quote(word) for word in args), command])


def runs_in_image(image: str, program: str,
                  extra: list[str] | None = None,
                  cli: str = DOCKER.cli) -> bool:
    """Whether the program a tab is about to run exists in the container.

    Asked before anything is killed. The image installs one agent; boxing a
    tab that runs a different one would respawn the pane on a command that
    is not there, and a pane whose command dies takes the window and the
    sidebar beside it. One container start, about a second, on a key you
    pressed on purpose.

    `extra` is the tab's own container arguments, applied here too, because
    a program that arrives through a mount of yours is a program that is
    there - and a probe that could not see it would refuse the one case you
    went out of your way to set up.

    Asked of the engine the tab will run under, because the image it is
    asking about is that engine's own: the tag docker has says nothing about
    what podman would start.
    """
    try:
        done = subprocess.run(
            [cli, "run", "--rm", *(extra or []), image, "sh", "-c",
             f"command -v {shell_quote(program)}"],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool(done.stdout.strip())

# ------------------------------------------------- wrapping it in namespaces


def real_home() -> str:
    """The home directory the namespace fence covers over.

    Our home goes on top of yours, at your home's own path, rather than at a
    `/home/agent` of our choosing the way the container's does. The reason is
    the passwd file: in a namespace it is the host's, read-only, and it says
    your home is where it has always been. Programs that ask the system where
    `~` is rather than reading $HOME - and there are enough of them, from
    shells writing a history file to libraries looking for a config - would
    be sent to a path that is not in the mount namespace at all. Covering the
    path keeps both answers the same and leaves the contents ours. The
    container can do it the other way round because it brings its own passwd
    file, and the Dockerfile writes /home/agent into it.

    A machine that will not say where home is, or says it is the root
    directory, has no home worth hiding: the agent gets ours at the same
    fixed path the container uses. `home_of` reads the target back off the
    line rather than assuming one, so either answer parses.
    """
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return home if home.startswith("/") and home.rstrip("/") \
        else CONTAINER_HOME


def bwrap_command(command: str, project: str, agent: Agent,
                  extra: list[str] | None = None,
                  share_net: bool = True, enter: str = "") -> str:
    """`command`, to be run in a namespace that can reach `project`.

    Untested, and this is the docstring that says so. Every word of it comes
    from bubblewrap's documentation and its argument parser; everything about
    it that can be checked without a Linux kernel - which words, in which
    order, and the boundary they parse back to - is checked in the tests; and
    bwrap itself has never run, because the machine this was written on is a
    Mac. Read the reasoning below as reasoning, not as a report.

    The arguments, and why each one:

    `--unshare-all --share-net`: every namespace bubblewrap can make, and
    then the network handed straight back, because the agent's whole job is a
    conversation with an API. What the others buy is that the agent cannot
    see, signal or wait on your processes, cannot reach your System V IPC and
    does not share your cgroup or your hostname. `--unshare-all` asks for the
    user namespace with `-try`, so a kernel that refuses unprivileged ones
    still gets the rest through a bwrap that is setuid root. The pid
    namespace brings a reaper with it - bwrap runs as its pid 1 unless told
    not to - which is the job `--init` does for the container.

    `--die-with-parent`: the pane's process *is* the fence, so when tmux
    takes the pane away the whole namespace goes with it, down to a SIGKILL
    of everything inside. For the container this took a drain and a forwarded
    signal; here it is one flag, and it is the flag that stops a moved tab
    leaving anything behind.

    `--ro-bind /usr`, `/etc` and `MAY_BIND`: what has to exist before a
    program starts, read-only. This is the line where the fence differs from
    the container in the way that makes it worth having - the toolchain in
    here is the toolchain you already have, so a project that builds on this
    machine builds in the fence with no image to teach anything about python,
    cargo or a jdk. It is also where it differs in the way that costs: /usr
    and /etc are the host's, and a process in here can read every
    world-readable file in them, your accounts and your installed software
    included.

    `--proc`, `--dev`, `--tmpfs /tmp`: a /proc showing the namespace's own
    processes rather than yours, the handful of devices bubblewrap makes
    rather than the host's, and a /tmp of its own - which is also how the
    tmux server's socket stops being something the agent can find and talk
    to.

    `--bind home your-home` with `--setenv HOME`: the same directory the
    container fence uses, `~/.sticky/sandbox/<agent>`, so a login, a shell
    history and the agent's own transcripts survive the tab and can be read
    from outside it - which is how the sidebar knows the agent has run out of
    turns. Two things about the way it goes on.

    It is bound *before* the project, because a project under your home -
    which is where projects live - would otherwise be hidden the moment the
    home went on top of it. The order is the whole of the fix, and the cost
    of it is a footprint: bwrap makes the project's mount point inside the
    new root, and the new root's home is a real directory of ours, so
    `~/.sticky/sandbox/<agent>/Code/thing` gets made on the host as an empty
    place to mount on. Empty directories in a directory sticky owns is a
    price worth paying for a project that is visible.

    And the source lives inside the very directory it covers, which sounds
    circular and is not: bubblewrap pivots the host's root aside and resolves
    every source against *that*, not against the root it is building, so
    covering a path cannot hide what lives under it.

    `--setenv DISABLE_AUTOUPDATER`: the agent in here is the host's install,
    and the fence cannot write to it. An updater that tried would either fail
    against a read-only /usr or succeed into a home the next tab starts
    fresh - which is the kind of failure that looks like success. The
    Dockerfile says the same thing for the same reason.

    `--unsetenv SSH_AUTH_SOCK`: the environment is inherited whole here,
    which is how the API key, the terminal and the tab's own variables get in
    without being named one at a time the way docker needs. The agent socket
    that variable points at is in /run or /tmp and is not in the namespace,
    so left set it turns every `git push` into a hang or an error instead of
    a clean "no key here".

    `--bind project project` with `--chdir`: the project at its own absolute
    path, writable, and the tab starting in it. Same reasoning as the
    container, and it matters most where the agent writes down what it called
    the conversation, because the directory it writes that in is named after
    the project's own path.

    No `--new-session`, and this is the one place the safe-looking flag is
    the wrong one. It calls setsid, and a process that leaves the pane's
    session behind leaves the pty's foreground process group behind with it:
    Ctrl-C would stop reaching the agent, which is the one key an agent tab
    cannot do without. What `--new-session` exists to stop - TIOCSTI, a
    sandboxed process pushing characters into a terminal that something else
    is reading - needs a terminal shared with a process outside the fence,
    and a pane whose only process is the agent has none: what it could
    inject it can already print.

    Then `-- /usr/bin/env STICKY_SANDBOX=bwrap`, the end of bwrap's own
    arguments and the marker in one. `Fence.follows` is 0 for this fence
    because of it: the marker is the last word before the agent's command,
    with no image after it.

    What this does not fence, in one place, because a fence that oversells
    itself is worse than none. With `share_net` the network is the host's
    and reaches everything yours does, so a hostile repository can still
    send out whatever it can read; `refence` passes it off when the network
    is fenced, which is the default. /usr and /etc are the
    host's: read-only, but readable. The process runs as you, with your uid
    and your kernel, so the fence is a mount namespace and nothing besides -
    a file it can reach, it reaches as you, and a kernel bug is a kernel
    bug. And everything bound writable is writable: `rm -rf` in the project
    still takes the project, and `rm -rf ~` still takes the agent's own home.
    What is behind the fence is the rest of your disk - the other
    repositories, the ssh keys, the browser profile, the notes - and that is
    what it is for.
    """
    home, here = agent_home(agent.name), os.path.abspath(project)
    mine = real_home()
    # Without `--share-net` the namespace has a loopback and nothing else:
    # the fenced network, where the only way out is the socket `net_args`
    # binds in and the forwarder `enter` starts ahead of the agent.
    args = ["bwrap", "--unshare-all",
            *(["--share-net"] if share_net else []), "--die-with-parent"]
    for path in MUST_BIND:
        args += ["--ro-bind", path, path]
    for path in MAY_BIND:
        args += ["--ro-bind-try", path, path]
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    # The home first, then the project: see above, and do not swap them.
    args += ["--bind", home, mine, "--setenv", "HOME", mine,
             "--setenv", "DISABLE_AUTOUPDATER", "1",
             "--unsetenv", "SSH_AUTH_SOCK",
             "--bind", here, here, "--chdir", here]
    # Yours last of all, so an argument of yours can widen or overrule
    # anything decided above - the same order the container's `extra` has.
    args += list(extra or [])
    # `--` ends bwrap's arguments and the marker is the word after it, so
    # `split_command` counts the marker and nothing more: `Fence.follows`.
    # Anything run first goes before the marker, never after it: the
    # marker stays the last word ahead of the agent's own.
    args += ["--", *([enter] if enter else []),
             ENV_PROGRAM, f"{FENCE_ENV}={BWRAP.name}"]
    return " ".join([*(shell_quote(word) for word in args), command])


def stays_in(home: str, path: str) -> bool:
    """Whether `path`, links followed, is still inside `home`.

    The question to ask before this process - which runs on the host, as
    you - reads or writes anything in a fenced agent's home. That directory
    is the agent's to arrange, and a link in it is resolved by whoever opens
    it: `bin` pointing at your own ~/.local/bin, or a transcript pointing at
    ~/.bashrc, would have the host do the agent's writing for it, outside
    the fence. Anything that leads out is left alone.
    """
    top = os.path.realpath(home)
    return under(os.path.realpath(path), top)


def write_inside(home: str, path: str, text: str, mode: int = 0o644) -> bool:
    """Write a file in a fenced agent's home, and never through a link."""
    if not stays_in(home, path):
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if not stays_in(home, path):
            return False
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                     | getattr(os, "O_NOFOLLOW", 0), mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, mode, follow_symlinks=False) \
            if os.chmod in os.supports_follow_symlinks else os.chmod(path, mode)
    except OSError:
        return False
    return True


def plain(text: str, limit: int = 200) -> str:
    """Text an agent wrote, made safe to put on a terminal: no control
    characters, so nothing in it can move the cursor, clear the screen or
    repaint what the person answering is about to read."""
    return "".join(ch for ch in text if ch.isprintable())[:limit]


def under(path: str, root: str) -> bool:
    """Whether `path` is `root` or something inside it."""
    root = root.rstrip("/")
    return not root or path == root or path.startswith(root + "/")


def unreachable(fence: Fence, command: str, project: str,
                extra: list[str] | None = None) -> str:
    """Why the program a tab runs would not be there inside `fence`.

    Empty when it would be, and empty for any fence that brings its own
    programs: a container's answer is `runs_in_image`, which has to start one
    to find out. The namespace fence runs the host's own binary, so the
    question is a question about paths and can be answered here - which is
    worth doing, because the answer is no more often than it looks. An agent
    installed by npm without a prefix, or by Claude's own installer, lives
    under your home; your home is the one thing this fence replaces; and a
    pane whose command is not there dies as it opens and takes its window and
    the sidebar beside it with it.

    The path as it is written, and no symlink following, because inside the
    fence the names are what resolve: /home/you is a directory of ours in
    there, so where a symlink under it pointed on the host is not a question
    the namespace ever asks. The one place following a link would have said
    something true - a launcher in /usr/local/bin whose real file is under
    your home - it would also have said something false twice over, of a
    /srv/bin/agent linked into /usr and of any project reached through a
    link. The names are what exec walks, so the names are what this reads.

    Which leaves two things it cannot see, and both are in the docstring
    rather than in the code because there is no honest way to check them
    from here. It cannot tell whether a program that is reachable can reach
    what *it* needs: a launcher in /usr/local/bin whose node_modules are
    under your home passes here and fails in the pane. And it has no opinion
    at all about a program this machine has never heard of - that is a tab
    that would not have started unfenced either, and not the fence's fault
    to report.

    An argument of yours counts as an answer, and counts first.
    `--sandbox-arg --ro-bind` is exactly how a toolchain outside these roots
    is let in, so every absolute path in `extra` widens what this accepts -
    the same courtesy `runs_in_image` extends by applying `extra` to its
    probe.
    """
    if fence is not BWRAP:
        return ""
    program = (shlex.split(inner_command(command)) or [""])[0]
    found = program if "/" in program else (shutil.which(program) or "")
    if not found:
        return ""
    path = os.path.abspath(found)
    # Yours and the project's first, and before the home is ruled out,
    # because a project under your home - `~/Code/thing`, which is where
    # projects are - is bound back over the top of it and a `./bin/agent`
    # of its own is as much in there as /usr is.
    yours = [word for word in (extra or []) if word.startswith("/")]
    yours += [where for where, _ in granted(project)]
    if any(under(path, root)
           for root in (*yours, os.path.abspath(project))):
        return ""
    if under(path, real_home()):
        return (f"{found} is under the home {fence.name} replaces with one "
                f"of its own, so it would not be there: install it where "
                f"/usr can see it, or bind it in with "
                f"{let_in(os.path.dirname(path))}")
    if any(under(path, root) for root in (*MUST_BIND, *MAY_BIND)):
        return ""
    return (f"{found} is in none of the directories {fence.name} binds, so "
            f"it would not be there: bind it in with "
            f"{let_in(os.path.dirname(path))}")


def let_in(where: str) -> str:
    """How to say "and this directory too": the grant, which is remembered
    for the project and spelled the same for every fence."""
    return f"`sticky-chat grant {where or '/'}`"


def carry_history(agent: Agent, project: str, session: str,
                  old_home: str, new_home: str) -> tuple[bool, str]:
    """Put a conversation where the agent will look for it after a move.

    Boxing a running tab restarts the agent, and an agent restarted in a
    container looks for its conversation in the container's home - where
    there has never been one. Without this, `--resume` comes back as a new
    conversation wearing the old notes, which is the failure that looks most
    like success.

    It is a copy, not a move: the one left behind is what a tab unboxed
    again would have resumed from anyway, and a copy cannot lose the
    conversation if the container will not start. Newer wins, so carrying it
    back after an hour in a box brings the hour with it.

    Comes back as (whether the tab can be moved, why not). A profile that
    writes nothing down has nothing to carry and moves freely; one whose
    record cannot be named from an id - gemini's glob, codex's database -
    says so rather than moving and quietly losing it.
    """
    named = "" if session.startswith("tab-") else session
    source = conversation_file(agent, project, named, old_home)
    target = conversation_file(agent, project, named, new_home)
    if not source or not target:
        if agent.notice_path or agent.transcript_glob or agent.state_db_glob:
            # It keeps a record, and we cannot point at this tab's.
            return False, (f"this tab's {agent.short} conversation has no id "
                           f"written down, so it cannot be carried")
        return True, ""                 # keeps none: nothing to carry
    # The half of this that is in a fenced home is the agent's to arrange,
    # and a copy follows links at both ends: see `stays_in`.
    for home, path in ((old_home, source), (new_home, target)):
        if home and not stays_in(home, path):
            return False, ("the conversation's file in the sandbox is a "
                           "link that leads out of it, and was not followed")
    try:
        if not os.path.exists(source):
            return True, ""             # a tab that has not said anything yet
        if (os.path.exists(target)
                and os.stat(target).st_mtime >= os.stat(source).st_mtime):
            return True, ""             # what is there already is newer
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(source, target)
    except OSError as exc:
        return False, f"the conversation could not be carried over: {exc}"
    return True, ""


# ---------------------------------------------------------------- grants


# What else a project's fenced tabs may reach, beyond the project itself:
# one list per project, kept beside the choice. A list and not a flag on a
# command line, because the tab is not the unit that matters - the next tab
# on the same project wants the same data directory, and so does the same
# tab after `resume`. `--allow-read`, `--allow-write` and `sticky-chat grant`
# all write here, and `refence` reads it every time it composes a line.
def grants_file() -> str:
    return os.path.join(sandbox_dir(), "grants.json")


def all_grants() -> dict:
    try:
        with open(grants_file(), encoding="utf-8") as fh:
            held = json.load(fh)
    except (OSError, ValueError):
        return {}
    return held if isinstance(held, dict) else {}


def granted(project: str) -> list[tuple[str, bool]]:
    """What `project` has been let reach, as (path, whether it may write)."""
    return [(path, write) for path, write, _ in granted_rows(project)]


def granted_rows(project: str) -> list[tuple[str, bool, str]]:
    """The same, with where each path really was on the day it was granted.

    That last part is what gets mounted. Resolved again at every restart, a
    granted name that sits somewhere the agent can write - under the
    project, under another grant - could be swapped for a link to anywhere
    between the day you said yes and the next time the tab started, and the
    fence would follow it. What was looked at is what goes in.
    """
    rows = all_grants().get(os.path.abspath(project)) or []
    return [(str(row["path"]), bool(row.get("write")),
             str(row.get("real") or ""))
            for row in rows if isinstance(row, dict) and row.get("path")]


def clean_path(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path.strip()))


def grant(project: str, path: str, write: bool = False) -> str:
    """Let `project`'s fenced tabs reach `path`. Why not, or empty.

    A path that is there, and not the whole disk: a grant of `/` is the
    fence taken down with an extra step, and `--sandbox off` says that in
    one. Said again for a path already held, it changes read to write or
    back - the list has one row per path.
    """
    where = clean_path(path)
    if where == "/":
        return "that is the whole disk - `--sandbox off` is the way to say it"
    if not os.path.exists(where):
        return f"no such path: {where}"
    held = all_grants()
    key = os.path.abspath(project)
    rows = [row for row in held.get(key) or []
            if isinstance(row, dict) and row.get("path") != where]
    rows.append({"path": where, "write": bool(write),
                 "real": os.path.realpath(where)})
    held[key] = rows
    return _keep_grants(held)


def revoke(project: str, path: str) -> bool:
    """Take `path` back off the list. Whether it was on it."""
    where, held = clean_path(path), all_grants()
    key = os.path.abspath(project)
    rows = held.get(key) or []
    left = [row for row in rows
            if not (isinstance(row, dict) and row.get("path") == where)]
    if len(left) == len(rows):
        return False
    if left:
        held[key] = left
    else:
        held.pop(key, None)
    _keep_grants(held)
    return True


def _keep_grants(held: dict) -> str:
    try:
        os.makedirs(sandbox_dir(), exist_ok=True)
        scratch = grants_file() + ".new"
        with open(scratch, "w", encoding="utf-8") as fh:
            json.dump(held, fh, indent=1, sort_keys=True)
        os.replace(scratch, grants_file())
    except OSError as exc:
        return f"the grant could not be written down: {exc}"
    return ""


def with_targets(grants: list[tuple]) -> list[tuple[str, str, bool]]:
    """The list as mounts: (the real directory, where it appears, write).

    A granted path that is a link - or sits under one - is two places: the
    name that was granted, and the directory the name leads to. The real
    directory goes in at both, because something inside usually says where
    it really lives: a Python environment records its real path, and its own
    links are absolute ones into it. Found with a venv at /media/default/...
    that was really on /media/internal/nvme/...

    The real directory is the one written down when the grant was made (see
    `granted_rows`); a row from before that was kept, or a bare (path,
    write), is resolved now.
    """
    seen, rows = set(), []
    for grant_row in grants:
        where, write = grant_row[0], grant_row[1]
        real = (grant_row[2] if len(grant_row) > 2 else "") \
            or os.path.realpath(where)
        for at in (where, real):
            if at not in seen:
                seen.add(at)
                rows.append((real, at, write))
    return rows


# More links than this into one directory, and it is the directory that is
# offered rather than each file in it.
LINK_FILES = 5


def linked_places(where: str, progress=None) -> tuple[list[str], bool]:
    """Where the links inside `where` lead, when that is somewhere a grant
    of it does not reach. The places, and whether the look was stopped.

    The whole tree, however long that takes: a list somebody is about to
    say "all of these" to has to be all of them, and a search that gave up
    after two seconds returned a list that looked complete and was not.
    `progress` is called with the count as it goes, so a long look is a
    number going up rather than a prompt that has hung, and Ctrl-C stops it
    - which is the only way the second answer is ever true.

    Places and not links, because a place is what gets mounted: a link to a
    directory is that directory, a link to a file is that file, and a
    directory that many links point into is offered whole rather than as a
    hundred rows. Anything under another place on the list, under `where`
    itself, or in the system directories every fence already has, is left
    off.

    Found and listed, never followed without being asked: mounting wherever
    a tree happens to point is how a grant of one folder becomes a grant of
    a disk. The person answering sees every place before saying yes to it.
    """
    real = os.path.realpath(where)
    if not os.path.isdir(real):
        return [], False
    seen, stopped, told = 0, False, time.monotonic()
    dirs: set[str] = set()
    files: dict[str, set[str]] = {}
    stack = [real]
    try:
        while stack:
            try:
                with os.scandir(stack.pop()) as entries:
                    for entry in entries:
                        seen += 1
                        if progress and time.monotonic() - told > 0.3:
                            told = time.monotonic()
                            progress(seen)
                        if entry.is_symlink():
                            target = os.path.realpath(entry.path)
                            if (not os.path.exists(target)
                                    or under(target, real)
                                    or under(target, where)
                                    or any(under(target, root) for root in
                                           (*MUST_BIND, *MAY_BIND))):
                                continue
                            if os.path.isdir(target):
                                dirs.add(target)
                            else:
                                files.setdefault(os.path.dirname(target),
                                                 set()).add(target)
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
            except OSError:
                continue
    except KeyboardInterrupt:
        stopped = True
    for parent, inside in files.items():
        if len(inside) > LINK_FILES and parent != "/":
            dirs.add(parent)
        else:
            dirs.update(inside)
    places = sorted(dirs)
    return [place for place in places
            if not any(other != place and under(place, other)
                       for other in places)], stopped


def grant_args(fence: Fence, grants: list[tuple[str, bool]]) -> list[str]:
    """The list, in the words this fence takes: each path at its own path.

    The one place the two spellings meet. A container says `-v here:here`
    and ends it `:ro` to make it read-only; bubblewrap says `--ro-bind` or
    `--bind` and the path twice. Paths that have gone since they were
    granted are passed over - an engine asked to mount what is not there
    either refuses the whole tab or makes the directory, as root, and neither
    is what a stale row should cost.
    """
    words: list[str] = []
    label = relabel().lstrip(":") if fence.cli else ""
    for real, where, write in with_targets(grants):
        if not os.path.exists(real):
            continue
        if fence is BWRAP:
            words += ["--bind" if write else "--ro-bind", real, where]
        elif fence.cli:
            how = ",".join(part for part in ("" if write else "ro", label)
                           if part)
            words += ["-v", f"{real}:{where}" + (f":{how}" if how else "")]
    return words


# -------------------------------------------------------------- requests


# How a fenced agent asks for more. It cannot run `sticky-chat grant` - there
# is no tmux in there and no sticky - but its home is a directory of ours on
# the host, so a file it writes there is a file the sidebar can read. The
# agent runs `~/bin/sticky-request PATH`, the sidebar shows what was asked,
# and `C-g G` is where you say yes or no. Nothing is granted by asking: the
# request is a note, and the answer is still a key somebody pressed.
REQUESTS = ".sticky-requests"

REQUEST_SCRIPT = """\
#!/bin/sh
# Written by sticky-chat, and rewritten whenever a tab opens: ask the person
# at the keyboard to let this sandbox reach more of the host.
#
#   sticky-request /a /b --write /c --why the dataset and somewhere to save
#   sticky-request --net pypi.org --repo github.com/owner/name --why to install
#   sticky-request --pkg cmake --pkg libssl-dev --why to build the extension
#   sticky-request --own-image --why so that other tabs are not rebuilt
#
# Every path in one go, because each answer restarts the tab. Paths are
# read-only until --write, which holds for the paths after it (--read
# switches back); everything after --why is the reason shown to the user.
mode=read
why=
list=
while [ $# -gt 0 ]; do
  case "$1" in
    --write) mode=write ;;
    --read) mode=read ;;
    --why) shift; why="$*"; break ;;
    --net) shift; list="${list}net	$1
" ;;
    --repo) shift; list="${list}repo	$1
" ;;
    --repo-write) shift; list="${list}repow	$1
" ;;
    --push-ref) shift; list="${list}pushref	$1
" ;;
    --push-all) shift; list="${list}pushall	$1
" ;;
    --pkg) shift; list="${list}pkg	$1
" ;;
    --shm) shift; list="${list}shm	$1
" ;;
    --rebuild) list="${list}rebuild	image
" ;;
    --own-image) list="${list}own	image
" ;;
    /*) list="$list$mode	$1
" ;;
    *) why="$*"; break ;;
  esac
  shift
done
if [ -z "$list" ]; then
  echo "usage: sticky-request [--write] /absolute/path ... [--net HOST] [--repo HOST/OWNER/NAME] [--repo-write HOST/OWNER/NAME] [--push-ref HOST/OWNER/NAME:REF] [--push-all HOST/OWNER/NAME] [--pkg PACKAGE] [--shm SIZE] [--rebuild] [--own-image] [--why reason]" >&2
  exit 2
fi
dir="$HOME/%s"
mkdir -p "$dir" || exit 1
file="$dir/$(date +%%s)-$$"
{ printf '%%s\\n%%s\\n' "$PWD" "$why"; printf '%%s' "$list"; } > "$file.new" \\
  && mv "$file.new" "$file" || exit 1
echo "Asked. Now stop and tell the user: a review has opened in this tab"
echo "(C-g G reopens it). Allowing a path restarts this tab: the conversation"
echo "resumes, but everything you started in here - jobs, watchers, scheduled"
echo "checks - is stopped and has to be started again. Allowing a host or a"
echo "repository takes effect at once, with no restart. A package rebuilds"
echo "the image first, which takes minutes, and then restarts the tab."
""" % REQUESTS  # noqa: UP031 - a shell script, full of braces

BRIEF_START = "<!-- sticky-chat sandbox: start -->"
BRIEF_END = "<!-- sticky-chat sandbox: end -->"


def brief(command: str) -> str:
    """The note that tells an agent it is fenced and how to ask, naming the
    asking command the way this fence has it."""
    return f"""{BRIEF_START}
# You are in a sandbox

sticky-chat started you inside a sandbox. Only this project and the folders
the user has granted exist in here. Other paths on the host - network
drives, other repositories, the user's home - are absent, not broken, and
processes running outside are not visible.

If the task needs a path that is not here, do not give up and do not ask the
user to start you somewhere else. Run:

    {command} /path/to/read /another --write /path/to/write --why the reason

Paths are read-only until `--write`. Ask for everything you expect to need in
one command, because each answer restarts this tab. Then stop and tell the
user what you asked for and why. A review opens for them in this tab (C-g G
reopens it). If they allow it, this tab restarts with the paths mounted at
the same paths and the conversation resumes; everything you started in here
(jobs, watchers, scheduled checks) is stopped by that restart, so ask before
starting anything long-running, and start it again afterwards.

The network may be restricted too. If a connection is refused with "not an
approved destination", or git says a repository is not approved, ask the
same way - a host, a repository to fetch, or one to push to:

    {command} --net pypi.org --repo github.com/owner/name --repo-write github.com/owner/other --why the reason

Git URLs for the usual hosts work unchanged once the repository is approved.
With push approved you can create branches and change the ones you created.
A push that would change or delete any other branch, or touch a tag, is
held, and git prints the command to ask for it (`--push-ref` for that one
ref, `--push-all` for the repository); push again once it is approved.
Network approvals take effect at once and restart nothing.

In a container there is no installing system packages yourself: you are not
root and the container is thrown away at exit. If a program or a library is
missing (a compiler, cmake, a -dev package), ask for the Debian package by
name:

    {command} --pkg cmake --pkg libssl-dev --why the reason

If the user allows it the image is rebuilt with it, which takes a few
minutes, and this tab restarts as for a path. `{command} --rebuild` asks
for the rebuild alone: for what a newer sticky-chat puts in the image, or
a newer version of yourself.

Every project runs in the shared environment image unless it has been
given a project-specific environment image: an image of its own, with its
own package list, that starts as the shared one is now and changes apart
from it afterwards. Ask for one when that is useful - to add packages
without rebuilding the shared environment image under the tabs of other
projects, or to keep this project's environment from changing when the
shared one does:

    {command} --own-image --pkg cmake --why the reason

From then on `--pkg` and `--rebuild` in this project build only the
project-specific environment image. Only this tab restarts; other tabs of
the project move to it when they next restart.

A container's shared memory (/dev/shm) is limited - `df -h /dev/shm` says
to what. If data-loader workers die with "bus error" or "no space left on
device" there, ask for more, in m or g:

    {command} --shm 32g --why the reason
{BRIEF_END}
"""


# In a namespace the script is in the agent's home; in a container it is on
# the PATH.
BRIEF = brief("~/bin/sticky-request")

# Where a container has the asking script and Claude Code's note: outside
# the agent's home, mounted read-only from files only the host writes. The
# second is the path Claude Code reads a machine-wide note from, before the
# user's own and whether or not the user's exists.
BWRAP_TOOLS = "/sticky"
TOOL_SCRIPT = "/usr/local/bin/sticky-request"
TOOL_BRIEF = "/etc/claude-code/CLAUDE.md"

# Where each agent reads standing instructions from, under its own home.
BRIEF_FILES = {"claude": ".claude/CLAUDE.md", "codex": ".codex/AGENTS.md"}


def tools_dir() -> str:
    return os.path.join(sandbox_dir(), "tools")


def tool_args(fence: Fence, agent_name: str) -> list[str]:
    """What mounts the asking script and the note into a container, from
    outside the agent's home.

    The agent's home is a host directory the agent arranges, and everything
    the host writes there has to be written without following a link the
    agent left. These two files are not written there at all: they live in
    `~/.sticky/sandbox/tools`, which no fence mounts writable, and arrive
    read-only - so the agent cannot change what its own instructions say,
    and the host has nothing to check.

    Codex has no machine-wide place for a note, so its note is mounted over
    the file in its home; `make_home` makes the directory for it.
    """
    if fence is not BWRAP and not fence.cli:
        return []
    tools = tools_dir()
    try:
        os.makedirs(tools, exist_ok=True)
        for name, text, mode in (
                ("sticky-request", REQUEST_SCRIPT, 0o755),
                ("brief.md", brief("sticky-request"), 0o644),
                ("brief-bwrap.md", brief(f"{BWRAP_TOOLS}/sticky-request"),
                 0o644)):
            path = os.path.join(tools, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    same = fh.read() == text
            except OSError:
                same = False
            if not same:
                with open(path + ".new", "w", encoding="utf-8") as fh:
                    fh.write(text)
                os.chmod(path + ".new", mode)
                os.replace(path + ".new", path)
    except OSError:
        return []
    if fence is BWRAP:
        # A namespace's /usr and /etc are the host's, read-only, with no
        # place to mount a file that is not already there. So the tools are
        # a directory of their own at the top of the new root, and the note
        # is bound over the file in the agent's home - by bubblewrap, from
        # inside, so nothing out here writes into that home.
        args = ["--ro-bind", tools, BWRAP_TOOLS]
        if agent_name in BRIEF_FILES:
            args += ["--ro-bind", f"{tools}/brief-bwrap.md",
                     os.path.join(real_home(), BRIEF_FILES[agent_name])]
        return args
    ro = ":ro,z" if relabel() else ":ro"
    args = ["-v", f"{tools}/sticky-request:{TOOL_SCRIPT}{ro}"]
    if agent_name == "claude":
        args += ["-v", f"{tools}/brief.md:{TOOL_BRIEF}{ro}"]
    elif agent_name in BRIEF_FILES:
        args += ["-v", f"{tools}/brief.md:{CONTAINER_HOME}/"
                       f"{BRIEF_FILES[agent_name]}{ro}"]
    return args


def equip_home(home: str) -> None:
    """Put the asking script, and the note that says it exists, in the home
    of an agent fenced by a namespace. A container gets both from outside
    its home instead: see `tool_args`.

    Written by the host into a directory the agent arranges, so neither
    file is written through a link: see `stays_in`.

    The script is ours and is rewritten every time, so a fix to it reaches a
    home made last month. The note is a marked block in a file that may hold
    the user's own instructions: the block is replaced, and nothing outside
    it is touched. Without the note the script is a thing no agent knows to
    run - what one does on finding a drive missing is report that it cannot
    do the job from here.
    """
    write_inside(home, os.path.join(home, "bin", "sticky-request"),
                 REQUEST_SCRIPT, 0o755)
    name = BRIEF_FILES.get(os.path.basename(home.rstrip("/")))
    if not name:
        return
    path = os.path.join(home, name)
    if not stays_in(home, path):
        return
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        text = ""
    if BRIEF_START in text and BRIEF_END in text:
        head, _, rest = text.partition(BRIEF_START)
        fresh = head + BRIEF.rstrip("\n") + rest.partition(BRIEF_END)[2]
    else:
        fresh = (text.rstrip("\n") + "\n\n" if text.strip() else "") + BRIEF
    if fresh != text:
        write_inside(home, path, fresh)


# What a request may hold. An agent writes these, so each is a bound on how
# much of the review screen it gets to fill.
REQUEST_BYTES = 64 * 1024
REQUEST_PATHS = 40
REQUEST_FILES = 20


def requests_for(home: str, project: str) -> list[dict]:
    """What the agent in `home` has asked for on behalf of `project`, oldest
    first: {"file", "why", "items": [(path, whether to write), ...]}.

    A home is shared by every fenced tab of one agent, so a request says
    which directory it was made from and a tab answers for the ones made
    under its own project. Anything that does not read as a request - a
    half-written file, a relative path - is passed over, not guessed at.
    """
    if not home:
        return []
    folder, found = os.path.join(home, REQUESTS), []
    here = os.path.abspath(project)
    real = os.path.realpath(here)
    # Read by the host from a directory the agent arranges: the folder has
    # to be a folder in that home and each request a plain file in it, or a
    # link would have this reading - and `settle` deleting - somewhere else.
    if os.path.islink(folder) or not stays_in(home, folder):
        return []
    try:
        names = sorted(os.listdir(folder))[:REQUEST_FILES]
    except OSError:
        return []
    for name in names:
        if name.endswith(".new"):
            continue
        try:
            path = os.path.join(folder, name)
            about = os.lstat(path)
            if not stat.S_ISREG(about.st_mode) \
                    or about.st_size > REQUEST_BYTES:
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                rows = fh.read().split("\n")
        except OSError:
            continue
        if len(rows) < 3 or not (under(rows[0], here)
                                 or under(os.path.realpath(rows[0]), real)):
            continue
        items, net, pkgs, shm, rebuild, own = [], [], [], "", False, False
        for row in rows[2:]:
            mode, tab, path = row.partition("\t")
            if tab and mode == "own":
                own = True
                continue
            if tab and mode == "rebuild":
                rebuild = True
                continue
            if tab and mode == "shm":
                if valid_shm(path.strip().lower()):
                    shm = path.strip().lower()
                continue
            if tab and mode == "pkg":
                if valid_package(path.strip()) \
                        and path.strip() not in pkgs:
                    pkgs.append(path.strip())
                continue
            if tab and mode in ("net", "repo", "repow", "pushref",
                                "pushall"):
                wanted = net_target(mode, path.strip())
                if wanted and wanted not in net:
                    net.append(wanted)
                continue
            # A path with a control character in it is not shown cleaned
            # up: what is granted has to be exactly what was read.
            if (tab and mode in ("read", "write") and path.startswith("/")
                    and path.isprintable()):
                items.append((os.path.normpath(path), mode == "write"))
        if items or net or pkgs or shm or rebuild or own:
            found.append({"file": os.path.join(folder, name),
                          "why": plain(rows[1].strip()),
                          "items": items[:REQUEST_PATHS],
                          "net": net[:REQUEST_PATHS],
                          "pkgs": pkgs[:REQUEST_PATHS], "shm": shm,
                          "rebuild": rebuild, "own": own})
    return found


def asked_for(waiting: list[dict]) -> list[tuple[str, bool]]:
    """Every path in every waiting request, once each. Asked for twice, a
    path is writable if either asking said so."""
    held: dict[str, bool] = {}
    for request in waiting:
        for path, write in request["items"]:
            held[path] = held.get(path, False) or write
    return list(held.items())


def settle(request: dict) -> None:
    """A request that has been answered, either way, is not asked again."""
    try:
        os.remove(request["file"])
    except OSError:
        pass


# ------------------------------------------------------------ the network
#
# A fence holds files. What an agent can read it can still send anywhere,
# unless the network is fenced as well - and that is this: the container is
# started with no network at all, and one socket in it leads to a proxy on
# the host (`netgate`) that lets through what the project's list names. A
# small forwarder inside turns the socket into an ordinary proxy address.

NET_SOCK = "/run/sticky-net.sock"
NET_ENTER = "/usr/local/bin/sticky-enter"
NET_FWD = "/usr/local/bin/sticky-netfwd"
NET_GITCONFIG = "/etc/gitconfig"

# What each agent has to reach to work at all, and so what a new list starts
# with - for that agent only. A tab running one of them has no business
# talking to the other's servers, and one running a local model has none
# talking to either.
AGENT_HOSTS = {
    # From Claude Code's own list of what it contacts (network-config in
    # its documentation): the API, the hosts signing in goes through
    # (with single sign-on and the two browser checks), update checks and
    # its own documentation. Left to be ticked, because each one sends
    # something out that the fence is there to hold back: telemetry and
    # error reports (Datadog), and claude.ai connectors
    # (mcp-proxy.anthropic.com), which reach mail, drives and the like.
    "claude": ["api.anthropic.com", "claude.ai", "claude.com",
               "platform.claude.com", "sso.claude.com",
               "hcaptcha.com", "*.hcaptcha.com",
               "challenges.cloudflare.com",
               "downloads.claude.ai", "code.claude.com"],
    "codex": ["api.openai.com", "auth.openai.com", "chatgpt.com"],
}

# Started before the agent in a container whose network is fenced: the
# forwarder, and a moment for it to be listening.
def enter_script(sock: str, forward: str) -> str:
    """What runs ahead of the agent where the network is fenced: the
    forwarder, and a moment for it to be listening."""
    port = netgate.FORWARDER_PORT
    return f"""\
#!/bin/sh
# Written by sticky-chat. Turns the socket to the host's gate into a proxy
# on 127.0.0.1:{port}, then runs the tab's command.
if [ -S {sock} ]; then
  python3 {forward} {sock} {port} >/dev/null 2>&1 &
  n=0
  while [ $n -lt 40 ] && ! python3 -c "import socket; socket.create_connection(('127.0.0.1', {port}), 1)" 2>/dev/null; do
    n=$((n + 1)); sleep 0.1
  done
fi
exec "$@"
"""


ENTER_SCRIPT = enter_script(NET_SOCK, NET_FWD)
BWRAP_SOCK = BWRAP_TOOLS + "-net.sock"


def net_file() -> str:
    return os.path.join(sandbox_dir(), "net")


def net_setting() -> str:
    """What was said about fencing the network: "on", "off", or "" if
    nothing was."""
    try:
        with open(net_file(), encoding="utf-8") as fh:
            said = fh.read().strip()
    except OSError:
        return ""
    return said if said in ("on", "off") else ""


def net_on() -> bool:
    """Whether new container tabs get a fenced network: yes, until told
    otherwise. A fence that holds files and lets everything read from them
    be sent anywhere is half a fence, and the half that is missing should
    not be the default."""
    return net_setting() != "off"


def set_net(on: bool) -> None:
    os.makedirs(sandbox_dir(), exist_ok=True)
    with open(net_file(), "w", encoding="utf-8") as fh:
        fh.write("on\n" if on else "off\n")


def attribution_file() -> str:
    return os.path.join(sandbox_dir(), "attribution")


def attribution() -> str | None:
    """The line fenced Claude tabs end their commits with, "" for none, or
    None where nothing was said and Claude Code's own stands."""
    try:
        with open(attribution_file(), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def set_attribution(text: str) -> str:
    """Say what fenced Claude tabs sign their commits with, and what was
    understood by it. `off` is no line at all and `default` is Claude Code's
    own `Co-Authored-By`, which a git host lists as a co-author; any other
    wording is only text in the message."""
    said = " ".join(text.split())
    os.makedirs(sandbox_dir(), exist_ok=True)
    if said.lower() == "default":
        try:
            os.unlink(attribution_file())
        except OSError:
            pass
    else:
        with open(attribution_file(), "w", encoding="utf-8") as fh:
            fh.write(("" if said.lower() == "off" else said) + "\n")
    sign_home(agent_home("claude"))
    now = attribution()
    return ("Claude Code's own line" if now is None
            else now or "no line")


def sign_home(home: str) -> None:
    """Carry that choice into the settings of a fenced Claude's home.

    Claude Code writes the line, so Claude Code is what is told: the commit
    is made in the box, and its message is part of its hash, which is why
    nothing further out - the git relay least of all - could reword it
    without every pushed commit becoming a different commit from the one in
    the repository it came from. Only the one key is ours; the rest of the
    file is the agent's own and is left as it was.
    """
    if os.path.basename(home.rstrip("/")) != "claude":
        return
    path = os.path.join(home, ".claude", "settings.json")
    if not os.path.isdir(home) or not stays_in(home, path):
        return
    try:
        with open(path, encoding="utf-8") as fh:
            held = json.load(fh)
    except OSError:
        held = {}
    except ValueError:
        return                          # not ours to repair
    if not isinstance(held, dict):
        return
    want, fresh = attribution(), dict(held)
    ours = fresh.get("attribution")
    ours = dict(ours) if isinstance(ours, dict) else {}
    if want is None:
        ours.pop("commit", None)
    else:
        ours["commit"] = want
    if ours:
        fresh["attribution"] = ours
    else:
        fresh.pop("attribution", None)
    if fresh != held:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        except OSError:
            return
        write_inside(home, path, json.dumps(fresh, indent=2) + "\n")


def net_dir() -> str:
    return os.path.join(sandbox_dir(), "netgate")


def socket_dir() -> str:
    """Where the gates' sockets are: somewhere short. A unix socket's path
    has about a hundred bytes, and a state directory on a network home has
    used most of them before the name starts."""
    return os.path.join("/tmp", f"sticky-net-{os.getuid()}")


def net_key(project: str, agent_name: str) -> str:
    """One list, and one gate, per project and agent: what a Claude tab may
    reach is not what a Codex tab on the same project may."""
    return hashlib.sha256("\0".join(
        (STATE_HOME, os.path.abspath(project), agent_name)
    ).encode("utf-8")).hexdigest()[:16]


def net_files(key: str) -> tuple[str, str, str]:
    """The list, the log of what was refused, and the socket, of one gate."""
    return (os.path.join(net_dir(), key + ".json"),
            os.path.join(net_dir(), key + ".denied"),
            os.path.join(socket_dir(), key + ".sock"))


def net_of(command: str) -> str:
    """The key of the gate a command line goes out through, or ""."""
    try:
        words = shlex.split(split_command(command)[0])
    except ValueError:
        return ""
    for word in words:
        # `-v sock:/run/...` for a container, `--bind sock /...` for a
        # namespace: either way a socket of ours, named for its gate.
        host = word.partition(":")[0]
        name = os.path.basename(host)
        if name.endswith(".sock") and os.path.dirname(host) == socket_dir():
            return name[:-len(".sock")]
    return ""


def _write_tool(name: str, text: str, mode: int = 0o644) -> str:
    """A file in the tools directory, rewritten only when it differs."""
    path = os.path.join(tools_dir(), name)
    os.makedirs(tools_dir(), exist_ok=True)
    try:
        with open(path, encoding="utf-8") as fh:
            if fh.read() == text:
                return path
    except OSError:
        pass
    with open(path + ".new", "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path + ".new", mode)
    os.replace(path + ".new", path)
    return path


def net_args(fence: Fence, project: str, agent_name: str) -> list[str]:
    """What fences a container's network, or nothing if that is off.

    No network, the socket, the forwarder started ahead of the command, and
    the proxy named in the environment. Git is pointed at the gate's relay
    by the system's git configuration, so a URL for one of the usual hosts
    is fetched through it with the host's credential and none in here.

    A list that does not exist yet is started with what this agent needs to
    reach its own service, and nothing else.
    """
    if (fence is not BWRAP and not fence.cli) or not net_on():
        return []
    key = net_key(project, agent_name)
    allow, _, sock = net_files(key)
    try:
        os.makedirs(net_dir(), exist_ok=True)
        if not os.path.exists(allow):
            netgate.save_allowlist(allow, {
                "hosts": list(AGENT_HOSTS.get(agent_name, [])), "repos": []})
        enter = _write_tool("sticky-enter", ENTER_SCRIPT, 0o755)
        _write_tool("sticky-enter-bwrap", enter_script(
            BWRAP_SOCK, f"{BWRAP_TOOLS}/sticky-netfwd"), 0o755)
        forward = _write_tool("sticky-netfwd", netgate.FORWARDER_SCRIPT)
        gitconf = _write_tool("gitconfig", netgate.git_config(
            port=netgate.FORWARDER_PORT))
    except OSError:
        return []
    if fence is BWRAP:
        # The same gate through the same socket. The tools directory is
        # already bound (`tool_args`); git is pointed at the relay by
        # naming the file it reads as the system's, since /etc is the
        # host's and cannot be given one. `refence` takes the network away
        # and puts the forwarder ahead of the agent when this is not empty.
        args = ["--bind", sock, BWRAP_SOCK,
                "--setenv", "GIT_CONFIG_SYSTEM", f"{BWRAP_TOOLS}/gitconfig"]
        for name, value in netgate.proxy_env().items():
            args += ["--setenv", name, value]
        return args
    ro, label = (":ro,z", ":z") if relabel() else (":ro", "")
    args = ["--network", "none", "--entrypoint", NET_ENTER,
            "-v", f"{sock}:{NET_SOCK}{label}",
            "-v", f"{enter}:{NET_ENTER}{ro}",
            "-v", f"{forward}:{NET_FWD}{ro}",
            "-v", f"{gitconf}:{NET_GITCONFIG}{ro}"]
    if sys.platform != "linux":
        # Off Linux the engine is in a virtual machine, and a socket shared
        # into it arrives owned by root with group access, whoever owns it
        # out here (seen with Docker Desktop on macOS: `Permission denied`
        # for the tab's own uid). The group is what lets the agent's account
        # connect; on Linux the socket is yours inside as it is outside.
        args += ["--group-add", "0"]
    for name, value in netgate.proxy_env().items():
        args += ["-e", f"{name}={value}"]
    return args


def gate_alive(sock: str) -> bool:
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1)
    try:
        probe.connect(sock)
        return True
    except OSError:
        return False
    finally:
        probe.close()


def ensure_gate(command: str, wait: float = 5.0) -> str:
    """Have the gate a command line goes out through running, before the
    tab is. "" when it is, or there is none to run; otherwise what is wrong.

    Before, because the engine mounts the socket when the container starts,
    and a socket that is not there yet is mounted as an empty directory.
    Its own process, detached: a gate outlives the command that started it
    and serves every tab of its project until the machine goes down, and a
    tab put back after that starts it again here.
    """
    key = net_of(command)
    if not key:
        return ""
    allow, denied, sock = net_files(key)
    if gate_alive(sock):
        return ""
    try:
        os.makedirs(socket_dir(), mode=0o700, exist_ok=True)
        os.makedirs(net_dir(), exist_ok=True)
        if os.path.isdir(sock) and not os.path.islink(sock):
            os.rmdir(sock)              # what an engine left for a socket
        package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(net_dir(), key + ".log"), "ab") as log:
            gate = subprocess.Popen(
                [sys.executable, "-m", "sticky_chat.netgate", sock, allow,
                 denied],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True, cwd="/",
                env={**os.environ, "PYTHONPATH": package})
        with open(os.path.join(net_dir(), key + ".pid"), "w",
                  encoding="utf-8") as fh:
            fh.write(f"{gate.pid}\n")
    except OSError as exc:
        return f"the network gate could not be started: {exc}"
    until = time.monotonic() + wait
    while time.monotonic() < until:
        if gate_alive(sock):
            return ""
        time.sleep(0.1)
    return ("the network gate did not come up; see "
            + os.path.join(net_dir(), key + ".log"))


def stop_gates() -> int:
    """Stop every gate this state directory started. How many were told.

    For `sticky-chat quit`: with no tab left there is nobody to let
    through, and a gate is started again by the next tab that needs one.
    Only a process that is still a gate is signalled - a number in a file
    outlives the process it named.
    """
    told = 0
    for path in glob.glob(os.path.join(net_dir(), "*.pid")):
        try:
            with open(path, encoding="utf-8") as fh:
                pid = int(fh.read().strip())
            what = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                                  capture_output=True, text=True,
                                  timeout=5).stdout
            if "sticky_chat.netgate" in what:
                os.kill(pid, signal.SIGTERM)
                told += 1
            os.remove(path)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return told


def net_target(mode: str, text: str):
    """One thing asked of the network, as `(kind, target, write)`, or None
    if it does not read as one. `mode` is the request's word for it: `net`
    for a host, `repo` to fetch a repository, `repow` to push to it."""
    if not text.isprintable() or len(text) > 200:
        return None
    if mode == "net":
        entry = netgate.parse_entry(text)
        return ("host", netgate.format_entry(*entry), False) if entry \
            else None
    # Also `pushref`, to change one ref a push was held over, and `pushall`,
    # to push anything at all to a repository.
    text, ref = text.split("://", 1)[-1], ""
    if mode == "pushref":
        text, colon, ref = text.partition(":")
        if not colon or not netgate.valid_ref_pattern(ref):
            return None
    host, slash, path = text.partition("/")
    repo = netgate.normalize_repo(path) if slash else None
    host = netgate.normalize_host(host)
    if not repo or not netgate.valid_name(host):
        return None
    if mode == "pushref":
        return ("ref", f"{host}/{repo}:{ref}", True)
    if mode == "pushall":
        return ("all", f"{host}/{repo}", True)
    return ("repo", f"{host}/{repo}", mode == "repow")


# What the two stronger kinds of push let through, in the words of the
# review - and of the list shown before a tab moves in, which says them of
# the same entries.
PUSH_REF_NOTE = "(any change to it)"
PUSH_ALL_NOTE = "(force, delete, tags: everything)"


def net_items(key: str, asked: list | tuple = ()) -> list[dict]:
    """A gate's list as rows for the checklist: what it lets through now,
    ticked; what was asked for, ticked; and what was tried and turned away
    since, not ticked - which is how a host nobody thought to ask for is
    found."""
    allow, denied, _ = net_files(key)
    current = netgate.load_allowlist(allow)

    def row(group, kind, target, write, on, held, action=""):
        return {"group": group, "label": target, "kind": kind,
                "mode": {"host": "connect", "ref": "push ref",
                         "all": "push any"}.get(
                             kind, "fetch+push" if write else "fetch"),
                "note": {"repo": "(new branches, and its own)" if write
                         else "",
                         "ref": f"(held: would {action} it)" if action
                         else PUSH_REF_NOTE,
                         "all": PUSH_ALL_NOTE}.get(
                             kind, ""),
                "on": on, "write": write, "held": held, "missing": False}

    items = [row("network: allowed now", "host", entry, False, True, True)
             for entry in current["hosts"]]
    for repo in current["repos"]:
        name = f"{repo['host']}/{repo['path']}"
        items.append(row("network: allowed now", "repo", name,
                         bool(repo.get("write")), True, True))
        for ref in repo.get("refs") or []:
            items.append(row("network: allowed now", "ref", f"{name}:{ref}",
                             True, True, True))
        if repo.get("all"):
            items.append(row("network: allowed now", "all", name, True,
                             True, True))
    have = {(item["kind"], item["label"]): item["write"] for item in items}

    def fresh(kind, target, write):
        return have.get((kind, target)) is None or (
            write and not have[(kind, target)])

    for kind, target, write in asked:
        if fresh(kind, target, write):
            items.append(row("network: asked for", kind, target, write,
                             True, False))
            have[(kind, target)] = write
    for item in netgate.recent_denials(denied, allowlist=current):
        kind, target = item.get("kind"), item.get("target", "")
        write = bool(item.get("write"))
        action = item.get("action") or ""
        if kind == "ref" and target.endswith(":*"):
            # A push the gate could not read: only "anything" lets it by.
            kind, target, action = "all", target[:-2], ""
        if kind in ("host", "repo", "ref", "all") \
                and fresh(kind, target, write):
            items.append(row("network: tried and refused", kind, target,
                             write, False, False, action))
            have[(kind, target)] = write
    return items


def reach(fence: Fence, project: str, agent_name: str,
          image: str = "") -> list[tuple]:
    """What a tab of `agent_name` on `project` is let reach behind `fence`,
    as (heading, what, how) rows: said before a tab is moved in, so that yes
    is said to a list and not to a word.

    Read off the same places the command line is composed from - the
    project, the agent's home, the project's grants, the gate's list - and
    writing nothing: a list that does not exist yet is shown as what it
    would be started with.

    All of it, or it is not a list to say yes to: a repository's entry is
    shown with the refs it may change and whether it may force and delete,
    the environment a namespace inherits is said to be the whole of it, and
    what is kept out is said apart from what was granted - which may be
    another project, or a network drive.
    """
    rows = [("folders", os.path.abspath(project), "read and write"),
            ("folders", "a home of its own, not yours",
             "kept in " + agent_home(agent_name).replace(
                 os.path.expanduser("~"), "~", 1))]
    grants = granted_rows(project)
    for path, write, _ in grants:
        rows.append(("folders", path,
                     "read and write" if write else "read only"))
    if shm_size(fence):
        rows.append(("memory", f"shared memory up to {shm_size(fence)}",
                     "/dev/shm, for data-loader workers"))
    # Which image, where it is not the one every project has: the list
    # under it is then that image's own, and a different one from the
    # shared list somebody may remember approving.
    image = image or image_for(project)
    if fence.uses_image and is_project_image(image):
        rows.append(("image", f"the {PROJECT_NAME}",
                     f"{image}, this project's own"))
    if fence.uses_image and packages(image):
        rows.append(("image", "with " + ", ".join(packages(image)),
                     "installed on request"))
    if fence is BWRAP:
        rows.append(("folders", "/usr, /etc and the system's programs",
                     "read only: this machine's own"))
    if (fence is BWRAP or fence.cli) and net_on():
        allow = net_files(net_key(project, agent_name))[0]
        if os.path.exists(allow):
            held = netgate.load_allowlist(allow)
        else:
            held = {"hosts": list(AGENT_HOSTS.get(agent_name, [])),
                    "repos": []}
        for host in held["hosts"]:
            rows.append(("network", host, "connect"))
        for repo in held["repos"]:
            name = f"{repo['host']}/{repo['path']}"
            rows.append(("network", name, "git fetch and push"
                         if repo.get("write") else "git fetch"))
            for ref in repo.get("refs") or []:
                rows.append(("network", f"{name}:{ref}",
                             f"git push ref {PUSH_REF_NOTE}"))
            if repo.get("all"):
                rows.append(("network", name,
                             f"git push any {PUSH_ALL_NOTE}"))
        if not held["hosts"] and not held["repos"]:
            rows.append(("network", "nothing", ""))
        rows.append(("network", "everything else", "refused"))
        rows.append(("not", "your git login and SSH keys",
                     "the gate adds them, outside"))
    else:
        rows.append(("network", "everything",
                     "not fenced: sticky-chat sandbox --net on fences it"))
    note = gpu_note(fence) if fence.cli or fence is BWRAP else ""
    if note:
        rows.append(("GPU", note, ""))
    if fence is BWRAP:
        # A namespace is started with the environment the tab has, and
        # nothing is taken out of it but the SSH agent's socket.
        rows.append(("passed in", "the tab's whole environment",
                     "every variable in it, keys and tokens too"))
    else:
        # The names `container_command` passes on, where they are set.
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                     "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
            if os.environ.get(name):
                rows.append(("passed in", name, "from your environment"))
    rows.append(("not", "the rest of your home, other projects, network "
                        "drives" + (" - apart from what is granted above"
                                    if grants else ""), ""))
    rows.append(("not", "programs running on this machine", ""))
    # What is kept out goes last, all of it: a row of what is let in that
    # came after one of these would read as kept out too - a GPU that is
    # passed in, listed under "cannot reach".
    return sorted(rows, key=lambda row: row[0] == "not")


def apply_net(key: str, item: dict, ticked: bool,
              read_only: bool = False) -> str:
    """Make one network row true of the gate's list. What happened to it:
    "granted", "withdrawn", or "" for no change. Read by the gate the next
    time something connects; nothing is restarted."""
    allow = net_files(key)[0]
    if item["kind"] == "host":
        if item["held"] and not ticked:
            return "withdrawn" if netgate.remove_host(allow, item["label"]) \
                else ""
        if not item["held"] and ticked:
            return "granted" if netgate.add_host(allow, item["label"]) else ""
        return ""
    host, _, repo = item["label"].partition("/")
    if item["kind"] in ("ref", "all"):
        if item["held"] == ticked or read_only:
            return ""
        if item["kind"] == "all":
            changed = netgate.allow_all(allow, host, repo, ticked)
        else:
            repo, _, ref = repo.partition(":")
            changed = (netgate.allow_ref if ticked else netgate.disallow_ref)(
                allow, host, repo, ref)
        return ("granted" if ticked else "withdrawn") if changed else ""
    if item["held"] and not ticked:
        return "withdrawn" if netgate.remove_repo(allow, host, repo) else ""
    if not item["held"] and ticked:
        return "granted" if netgate.add_repo(
            allow, host, repo, item["write"] and not read_only) else ""
    return ""


# --------------------------------------------------------------- the gpu


# Where a distribution keeps the driver's libraries. Looked in rather than
# asked of `ldconfig`, because the line is composed on every tab and a
# listing is a subprocess; and these are the directories a loader inside
# searches without being told, which is what lets a library mounted at its
# own path be found with no cache entry for it.
GPU_LIB_DIRS = ("/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu",
                "/usr/lib64")
GPU_LIB_NAMES = ("libcuda.so.", "libnvidia-", "libnvcuvid.so.",
                 "libnvoptix.so.")


def gpu_devices() -> list[str]:
    """The NVIDIA device nodes on this machine: the cards, the control node
    and the memory manager CUDA cannot start without. None off Linux."""
    if sys.platform != "linux":
        return []
    found = []
    for path in sorted(glob.glob("/dev/nvidia*")):
        try:
            if stat.S_ISCHR(os.stat(path).st_mode):
                found.append(path)
        except OSError:
            pass
    return found


def gpu_libraries() -> list[tuple[str, str]]:
    """The driver's libraries, as (the real file, the name a program asks
    for). The versioned file goes onto the soname - `libcuda.so.595.71.05`
    onto `libcuda.so.1` - because the soname is what gets loaded and
    mounting the host's symlink mounts nothing."""
    found = []
    for where in GPU_LIB_DIRS:
        try:
            names = sorted(os.listdir(where))
        except OSError:
            continue
        for name in names:
            # A soname: `.so.` and one number. The fully versioned files
            # are what these point at, not something to mount twice.
            _, dot, number = name.rpartition(".so.")
            if not (dot and number.isdigit()
                    and name.startswith(GPU_LIB_NAMES)):
                continue
            real = os.path.realpath(os.path.join(where, name))
            if os.path.isfile(real):
                found.append((real, os.path.join(where, name)))
    return found


def gpu_args(fence: Fence) -> list[str]:
    """What lets a fenced agent use this machine's NVIDIA card, in the
    fence's own words. Empty where there is no card.

    No toolkit and no administrator: the device nodes are everybody's to
    open, so a rootless engine can hand them over, and the driver's
    user-space half is a handful of host files mounted read-only where a
    loader looks. Checked on Ubuntu 24.04 with rootless podman: `nvidia-smi`
    wanted nvidia0, nvidiactl and libnvidia-ml, and a PyTorch matmul wanted
    nvidia-uvm and libcuda besides. Everything the driver ships is passed,
    because what a JIT path loads later is not worth finding out one failure
    at a time.

    A namespace needs only the devices: its /usr is the host's, so the
    libraries are already where they always were.

    Under WSL2 there are no such nodes and the words are `wsl_gpu_args`'s,
    which are experimental.
    """
    devices = gpu_devices()
    if not devices and fence is not OFF:
        # No device nodes is also what Windows looks like from inside
        # WSL2, where the card comes another way. Experimental.
        return wsl_gpu_args(gpu_route(fence))
    if not devices or fence is OFF:
        return []
    words: list[str] = []
    if fence is BWRAP:
        for path in devices:
            words += ["--dev-bind", path, path]
        return words
    if not fence.cli:
        return []
    for path in devices:
        words += ["--device", path]
    cuda = ""
    for real, name in gpu_libraries():
        words += ["-v", f"{real}:{name}:ro"]
        if os.path.basename(name).startswith("libcuda.so."):
            # The name with no number as well, which is what `dlopen` is
            # given by the programs that do not know the soname.
            words += ["-v", f"{real}:{name.rpartition('.so.')[0]}.so:ro"]
            cuda = os.path.dirname(name)
    if cuda:
        # The loader finds a library that is in its directory; a program
        # that asks `ldconfig -p` where it is does not, because the image's
        # cache was written before the file was mounted and the agent is not
        # root to write it again. Triton asks that way, and takes this
        # instead. Seen with rootless podman: a kernel's first compile stopped on
        # "libcuda.so cannot found".
        words += ["-e", f"TRITON_LIBCUDA_PATH={cuda}"]
    smi = shutil.which("nvidia-smi")
    if smi:
        words += ["-v", f"{os.path.realpath(smi)}:/usr/bin/nvidia-smi:ro"]
    return words


# ------------------------------------------------- the gpu, under windows
#
# EXPERIMENTAL, and written from documentation alone: on a Mac, with no
# NVIDIA card and no Windows in reach. Nothing below has opened a tab on
# real hardware. What the tests hold is the decision - which route, which
# words - and not that any of the routes ends in a working `nvidia-smi`.
#
# Under WSL2 sticky runs inside the Linux distribution, so the platform is
# "linux", and none of the above applies: there is no /dev/nvidia*. The
# card is the Windows driver's, reached through one paravirtual device,
# /dev/dxg, and the user-space half is mapped in by WSL under /usr/lib/wsl:
# `lib` holds libcuda.so.1, libnvidia-ml.so.1, libdxcore.so, libd3d12.so
# and nvidia-smi, `drivers` the Windows driver store they are links into.
WSL_DXG = "/dev/dxg"
WSL_LIB = "/usr/lib/wsl"
WSL_INTEROP = ("/proc/sys/fs/binfmt_misc/WSLInterop",
               "/proc/sys/fs/binfmt_misc/WSLInterop-late")
WSL_RELEASE = "/proc/sys/kernel/osrelease"
# What says the card behind /dev/dxg is an NVIDIA one. The device is there
# for any vendor's card, and asking an engine for NVIDIA's on a machine
# without one is a tab that will not open.
WSL_NVIDIA = ("lib/libnvidia-ml.so.1", "lib/libcuda.so.1")
# Where an engine reads Container Device Interface specs, which is how
# podman is told what "nvidia.com/gpu=all" means. The toolkit writes
# /var/run/cdi/nvidia.yaml; a spec made by hand usually goes to /etc/cdi.
CDI_DIRS = ("/etc/cdi", "/var/run/cdi")
CDI_KIND = "nvidia.com/gpu"
# A way out, since none of this has been run: `off` passes nothing, and
# `manual` skips the toolkit even where one is found. Read from the
# environment of whoever composes the line.
WSL_GPU_ENV = "STICKY_WSL_GPU"
# How long docker gets to say what runtimes it has. Short, because the line
# is composed while somebody waits for a tab; no answer is a no.
GPU_ASK_TIMEOUT = 3

_GPU_TOOLKIT: dict[str, bool] = {}
_GPU_ASKING = threading.Lock()


def on_wsl(release: str = WSL_RELEASE,
           interop: tuple[str, ...] = WSL_INTEROP,
           platform: str = "") -> bool:
    """Whether this Linux is one Windows is running: WSL's interop entry is
    registered, or the kernel calls itself Microsoft's. Either version of
    WSL answers yes; it is /dev/dxg, asked for separately, that only the
    second has."""
    if (platform or sys.platform) != "linux":
        return False
    if any(os.path.exists(path) for path in interop):
        return True
    try:
        with open(release, encoding="utf-8", errors="replace") as handle:
            return "microsoft" in handle.read(200).lower()
    except OSError:
        return False


def wsl_gpu(dxg: str = WSL_DXG, lib: str = WSL_LIB) -> bool:
    """Whether WSL2 is offering an NVIDIA card: the paravirtual device is
    there, and so is the NVIDIA half of what WSL maps in beside it."""
    try:
        if not stat.S_ISCHR(os.stat(dxg).st_mode):
            return False
    except OSError:
        return False
    return any(os.path.exists(os.path.join(lib, name))
               for name in WSL_NVIDIA)


def cdi_names_gpu(dirs: tuple[str, ...] = CDI_DIRS) -> bool:
    """Whether a CDI spec here describes NVIDIA's cards. Read as text and
    not parsed: the specs are YAML as often as JSON, there is no YAML in
    the standard library, and the kind is one unmistakable string."""
    for where in dirs:
        try:
            names = sorted(os.listdir(where))
        except OSError:
            continue
        for name in names:
            if not name.endswith((".yaml", ".yml", ".json")):
                continue
            try:
                with open(os.path.join(where, name), encoding="utf-8",
                          errors="replace") as handle:
                    # The kind is in the first lines; a megabyte is a spec
                    # with every library of the driver listed after it.
                    if CDI_KIND in handle.read(1 << 20):
                        return True
            except OSError:
                pass
    return False


def docker_takes_gpus(cli: str = DOCKER.cli, run=None,
                      timeout: float = GPU_ASK_TIMEOUT) -> bool:
    """Whether `docker run --gpus all` has something behind it: the daemon
    is Docker Desktop, which carries NVIDIA's runtime itself, or it lists
    an `nvidia` runtime, which is what installing the NVIDIA Container
    Toolkit and running `nvidia-ctk runtime configure` leaves behind.
    Anything else - no docker, no answer in time, an error - is a no."""
    try:
        done = (run or subprocess.run)(
            [cli, "info", "--format",
             "{{.OperatingSystem}}\n{{json .Runtimes}}"],
            capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode:
        return False
    system, _, runtimes = (done.stdout or "").partition("\n")
    return "Docker Desktop" in system or '"nvidia"' in runtimes


def gpu_toolkit(fence: Fence) -> bool:
    """Whether NVIDIA's toolkit is set up for this fence's engine. Asked of
    docker once per process and remembered, since asking is a round trip
    to the daemon; podman's answer is a directory listing and is not."""
    if fence.cli == PODMAN.cli:
        return cdi_names_gpu()
    if fence.cli != DOCKER.cli:
        return False
    with _GPU_ASKING:
        if fence.cli not in _GPU_TOOLKIT:
            _GPU_TOOLKIT[fence.cli] = docker_takes_gpus(fence.cli)
        return _GPU_TOOLKIT[fence.cli]


def gpu_route(fence: Fence) -> str:
    """Which way the card goes in, as one word. Empty when it does not.

    `devices` is the native Linux way above and always wins where there are
    /dev/nvidia* nodes. The rest are WSL2's and experimental: `toolkit`
    (docker's `--gpus all`), `cdi` (podman's CDI device), `manual` (the
    device and WSL's libraries by hand, for an engine with no toolkit), and
    `dxg` for the namespace fence, which needs only the device.
    """
    if fence is OFF or not (fence is BWRAP or fence.cli):
        return ""
    if gpu_devices():
        return "devices"
    wanted = os.environ.get(WSL_GPU_ENV, "").strip().lower()
    if wanted == "off" or not (on_wsl() and wsl_gpu()):
        return ""
    if fence is BWRAP:
        return "dxg"
    if wanted != "manual" and gpu_toolkit(fence):
        return "cdi" if fence.cli == PODMAN.cli else "toolkit"
    return "manual"


def wsl_gpu_args(route: str) -> list[str]:
    """The words for one of WSL2's routes. EXPERIMENTAL: see the top of
    this section; none of these lines has been run.

    `toolkit` and `cdi` are the supported ones. Docker's documentation and
    Microsoft's and NVIDIA's WSL guides all give `--gpus all` (and NVIDIA's
    says it is the only form WSL takes: no picking a card by index);
    NVIDIA's CDI page gives `--device nvidia.com/gpu=all` for podman. The
    toolkit then does what the manual route attempts, and knows which files
    of the driver store this driver version needs.

    `manual` is what Microsoft's WSLg container notes say a container
    needs for the vGPU: /dev/dxg, /usr/lib/wsl mounted, and
    /usr/lib/wsl/lib on LD_LIBRARY_PATH. Their example also passes `--gpus
    all`, so it is not shown standing alone; and the one public report of
    doing it by hand under podman (microsoft/WSL#8666) got `nvidia-smi` to
    see the card and a CUDA sample to find none. So: expect `nvidia-smi`,
    hope for CUDA, and install the toolkit if it matters. The whole
    directory is mounted rather than sonames as on Linux, because the files
    in `lib` lead into `drivers` and the pair only works together.

    `dxg` is the namespace's: its /usr and /etc are the host's, so the
    libraries and the loader's entry for them are already there.
    """
    if route == "toolkit":
        return ["--gpus", "all"]
    if route == "cdi":
        return ["--device", f"{CDI_KIND}=all"]
    if route == "dxg":
        return ["--dev-bind", WSL_DXG, WSL_DXG]
    if route != "manual":
        return []
    words = ["--device", WSL_DXG, "-v", f"{WSL_LIB}:{WSL_LIB}:ro",
             "-e", f"LD_LIBRARY_PATH={WSL_LIB}/lib"]
    smi = os.path.join(WSL_LIB, "lib", "nvidia-smi")
    if os.path.isfile(smi):
        words += ["-v", f"{smi}:/usr/bin/nvidia-smi:ro"]
    return words


def gpu_note(fence: Fence) -> str:
    """One line for `sticky-chat sandbox`: how the card reaches this fence,
    and that under WSL2 it is an untested way. Empty when it does not."""
    route = gpu_route(fence)
    if route == "devices":
        return (f"GPU access: {len(gpu_devices())} NVIDIA device files and "
                f"the host's driver libraries are passed in")
    how = {
        "toolkit": "through the NVIDIA Container Toolkit (--gpus all)",
        "cdi": f"through the NVIDIA Container Toolkit's CDI spec "
               f"(--device {CDI_KIND}=all)",
        "manual": f"by hand, with no NVIDIA Container Toolkit found: "
                  f"{WSL_DXG} and {WSL_LIB} are passed in, which may give "
                  f"nvidia-smi and not CUDA",
        "dxg": f"{WSL_DXG} is passed in",
    }.get(route, "")
    if not how:
        return ""
    return (f"GPU access (EXPERIMENTAL on WSL2, untested on real "
            f"hardware): {how}; {WSL_GPU_ENV}=off turns it off")


# --------------------------------------------------------- does it work here


# Filesystems that are somebody else's disk. A rootless engine keeps its
# images in your home, and an image store on one of these is slow at best:
# the layers are thousands of small files, and the overlay tricks an engine
# uses to stack them are things a network filesystem only partly does.
NETWORK_FS = frozenset({"nfs", "nfs4", "ceph", "cifs", "smb3", "lustre",
                        "gpfs", "beegfs", "afs", "glusterfs", "9p",
                        "fuse.sshfs", "fuse.ceph"})


def setting_of(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def filesystem_of(path: str) -> str:
    """The type of the filesystem `path` is on, from the kernel's own table.
    Empty where there is no such table, which is everywhere but Linux."""
    best, kind = "", ""
    try:
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                at = parts[1].replace("\\040", " ")
                if under(path, at) and len(at) >= len(best):
                    best, kind = at, parts[2]
    except OSError:
        return ""
    return kind


def what_to_do(fence: Fence, why: str) -> str:
    """What stands behind a fence that will not start, and who can move it.

    `unavailable` says what the program said, which is the line somebody
    searching will find. This is the next line: which setting of this machine
    produced it, read rather than guessed, and whether it is yours to change.
    Empty when there is nothing to add - "docker is not installed" needs no
    footnote.
    """
    if fence is not BWRAP or sys.platform != "linux" or not why \
            or "not installed" in why:
        return ""
    if setting_of("/proc/sys/user/max_user_namespaces") == "0":
        return ("blocked by this machine's settings "
                "(user.max_user_namespaces = 0); only an administrator can "
                "change that")
    if setting_of("/proc/sys/kernel/unprivileged_userns_clone") == "0":
        return ("blocked by this machine's settings "
                "(kernel.unprivileged_userns_clone = 0); only an "
                "administrator can change that")
    if setting_of(
            "/proc/sys/kernel/apparmor_restrict_unprivileged_userns") == "1":
        return ("blocked by this machine's AppArmor settings "
                "(kernel.apparmor_restrict_unprivileged_userns = 1); only an "
                "administrator can allow it, with the bwrap-userns-restrict "
                "profile from apparmor-profiles")
    return ""


def store_place(fence: Fence) -> tuple[str, str]:
    """Where a rootless engine keeps its images, and the file that says so.

    The file podman itself says it reads, because it is not always under
    ~/.config: a site that sets XDG_CONFIG_HOME moves it, and a setting
    written to the usual place is then a setting nobody reads. Two empty
    strings when the engine cannot be asked.
    """
    try:
        done = subprocess.run(
            [fence.cli, "info", "--format",
             "{{.Store.GraphRoot}}\t{{.Store.ConfigFile}}"],
            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return "", ""
    last = ((done.stdout or "").strip().splitlines()[-1:] or [""])[0]
    root, _, conf = last.partition("\t")
    root = root.strip()
    if done.returncode or not root.startswith("/"):
        return "", ""
    return root, conf.strip() or os.path.join(
        os.environ.get("XDG_CONFIG_HOME")
        or os.path.expanduser("~/.config"), "containers", "storage.conf")


# Where an image store is moved to, first that is a local disk with room.
STORE_HOMES = ("/var/tmp", "/tmp")


# Filesystems that are a disk in this machine, which is where images
# belong: not somebody else's (NETWORK_FS) and not memory (tmpfs).
LOCAL_FS = frozenset({"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs",
                      "jfs", "reiserfs", "bcachefs"})
STORE_ROOM = 8 * 1024 ** 3          # to be offered as a place for the store
BUILD_ROOM = 6 * 1024 ** 3          # under this, a build is not started


def store_candidates(mounts: str = "/proc/mounts") -> list[tuple[str, int]]:
    """Directories on this machine's own disks where images could be kept,
    as (path, bytes free), the roomiest first and one per disk.

    Found and not listed, because what a site calls its scratch disk is the
    site's business: every local filesystem in the kernel's table is looked
    at, and on each the first of a directory there in your name, the mount
    itself, and its `tmp` that you can write to. /var/tmp and /tmp speak
    for the system disk, in that order - /tmp is emptied at boot.
    """
    me = pwd.getpwuid(os.getuid()).pw_name
    places = [(home, os.path.join(home, f"{me}-containers"))
              for home in STORE_HOMES]
    try:
        with open(mounts, encoding="utf-8") as fh:
            rows = [line.split() for line in fh]
    except OSError:
        rows = []
    for parts in rows:
        if len(parts) < 3 or parts[2] not in LOCAL_FS:
            continue
        at = parts[1].replace("\\040", " ")
        places += [(os.path.join(at, me), os.path.join(at, me, "containers")),
                   (at, os.path.join(at, f"{me}-containers")),
                   (os.path.join(at, "tmp"),
                    os.path.join(at, "tmp", f"{me}-containers"))]
    found: dict[int, tuple[str, int]] = {}
    for base, target in places:
        try:
            if not (os.path.isdir(base)
                    and os.access(base, os.W_OK | os.X_OK)
                    and filesystem_of(base) in LOCAL_FS):
                continue
            disk = disk_of(base)
            free = shutil.disk_usage(base).free
        except OSError:
            continue
        if disk not in found and free >= STORE_ROOM:
            found[disk] = (target, free)
    return sorted(found.values(), key=lambda item: -item[1])


def disk_of(path: str) -> int:
    """Which disk a path is on, as the kernel numbers them."""
    return os.stat(path).st_dev


def store_room(fence: Fence) -> tuple[str, int | None]:
    """Where this engine's images are, and the bytes free there; None
    where that cannot be known."""
    root, _ = store_place(fence)
    at = root
    while at and at != "/" and not os.path.exists(at):
        at = os.path.dirname(at)
    try:
        return root, shutil.disk_usage(at).free if at else None
    except OSError:
        return root, None


def stale_file() -> str:
    return os.path.join(sandbox_dir(), "stale-images")


def sweep_images(cli: str, also: str = "") -> None:
    """Delete the images a newer build replaced, and scratch a dead build
    left behind.

    Every build of a day's agents leaves yesterday's image with no name,
    whole and a few gigabytes, and nothing of the engine's removes it. Only
    ours, by the id written down when it was replaced: `image prune` would
    take every unnamed image on the machine, which are not all sticky's. One
    a running tab still uses is refused by the engine and tried again next
    time.
    """
    try:
        with open(stale_file(), encoding="utf-8") as fh:
            held = [line.split() for line in fh if len(line.split()) == 2]
    except OSError:
        held = []
    if also:
        held.append([cli, also])
    keep = []
    for engine, image in held:
        if engine != cli:
            keep.append((engine, image))
            continue
        try:
            done = subprocess.run([cli, "rmi", image], capture_output=True,
                                  text=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            keep.append((engine, image))
            continue
        gone = "no such image" in (done.stderr or "").lower() \
            or "image not known" in (done.stderr or "").lower()
        if done.returncode and not gone:
            keep.append((engine, image))
    try:
        os.makedirs(sandbox_dir(), exist_ok=True)
        with open(stale_file(), "w", encoding="utf-8") as fh:
            fh.write("".join(f"{e} {i}\n" for e, i in dict.fromkeys(keep)))
    except OSError:
        pass
    # What a build killed halfway leaves in the engine's scratch place:
    # ours by owner, and old enough that no build still running wrote it.
    for folder in glob.glob("/var/tmp/container_images_storage*"):
        try:
            about = os.lstat(folder)
            if about.st_uid == os.getuid() \
                    and time.time() - about.st_mtime > 2 * 3600:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def image_id(image: str, cli: str) -> str:
    try:
        done = subprocess.run([cli, "image", "inspect", "--format",
                               "{{.Id}}", image], capture_output=True,
                              text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    found = (done.stdout or "").strip().splitlines()[-1:] or [""]
    return "" if done.returncode else found[0].strip()


def store_on_network(fence: Fence) -> str:
    """The kind of network filesystem this engine's store is on, or ""."""
    if not fence.keep_id or sys.platform != "linux":
        return ""
    root, _ = store_place(fence)
    kind = filesystem_of(root) if root else ""
    return kind if kind in NETWORK_FS else ""


def ids_unset(fence: Fence) -> bool:
    """Whether this engine has one user id to map and has not been told to
    make do with it.

    An image has files of a dozen accounts, and a rootless engine stands in
    for them with a range of spare ids the machine sets aside for you. An
    account from a directory service often has none. The engine can still
    hold an image - every file becomes yours - but only when its storage
    file says `ignore_chown_errors`; without it the first layer with
    somebody else's file is refused, in words about `lchown`.
    """
    if not fence.keep_id or not one_uid(fence.cli):
        return False
    _, conf = store_place(fence)
    try:
        with open(conf, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        text = ""
    return not re.search(r'^\s*ignore_chown_errors\s*=\s*"?true', text,
                         re.MULTILINE)


def ids_note(fence: Fence) -> str:
    """What to do about `ids_unset`, as a sentence, or ""."""
    if not ids_unset(fence):
        return ""
    return (f"{fence.cli} has one user id for your account on this machine "
            f"and is not set up to unpack an image with it: `sticky-chat "
            f"sandbox --fix` sets it up, and then the build works")


def store_target() -> str:
    """A local directory to keep images in, or "" if there is none: the
    usual places where they have room, and otherwise the roomiest of this
    machine's own disks."""
    name = f"{pwd.getpwuid(os.getuid()).pw_name}-containers"
    for home in STORE_HOMES:
        try:
            if (os.path.isdir(home) and os.access(home, os.W_OK)
                    and filesystem_of(home) not in NETWORK_FS
                    and shutil.disk_usage(home).free > STORE_ROOM):
                return os.path.join(home, name)
        except OSError:
            continue
    return (store_candidates()[:1] or [("", 0)])[0][0]


def move_store(fence: Fence, target: str = "") -> str:
    """Point a rootless engine's image store at a local disk. "" if it
    worked, and otherwise what went wrong.

    Writes the storage file the engine reads - the one it named, kept as
    `.before-sticky` if there was one - and then asks the engine where its
    store is, which is the only proof that the file was read. Nothing is
    deleted: images in the old store stay where they are, unused.

    `ignore_chown_errors` goes in when the account has one uid to map,
    because a base image cannot be unpacked without it there: its files
    belong to a dozen ids and there is one to give them.
    """
    root, conf = store_place(fence)
    if not root:
        return f"{fence.cli} would not say where its store is"
    target = target or store_target()
    if not target:
        return ("no local disk with 8 GB free was found in "
                + " or ".join(STORE_HOMES)
                + ": name one with `sticky-chat sandbox --fix DIR`")
    text = f'[storage]\ndriver = "overlay"\ngraphroot = "{target}"\n'
    if one_uid(fence.cli):
        text += '[storage.options.overlay]\nignore_chown_errors = "true"\n'
    try:
        os.makedirs(target, mode=0o700, exist_ok=True)
        os.makedirs(os.path.dirname(conf), exist_ok=True)
        if os.path.exists(conf) and not os.path.exists(
                conf + ".before-sticky"):
            os.replace(conf, conf + ".before-sticky")
        with open(conf, "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError as exc:
        return str(exc)
    now, _ = store_place(fence)
    if os.path.realpath(now or "/") != os.path.realpath(target):
        return (f"{conf} was written, but {fence.cli} still reports its "
                f"store at {now or 'nowhere'}; `{fence.cli} system reset` "
                f"empties the old store and makes it read the file again")
    return ""


def store_notes(fence: Fence) -> list[str]:
    """What is worth knowing about where a rootless engine keeps its images.

    Linux only, and only for an engine that maps uids itself: docker's store
    is the daemon's, somewhere under /var, and on macOS either engine keeps
    its store inside a virtual machine.
    """
    if not fence.keep_id or sys.platform != "linux":
        return []
    root, _ = store_place(fence)
    if not root:
        return []
    notes = []
    kind = filesystem_of(root)
    if kind in NETWORK_FS:
        # Not "slow": seen on CephFS, where the build got through apt and
        # then could not commit the layer - podman masks every mode to 700
        # on such a store, a package's `chmod 2775` fails against that, and
        # the directory it leaves cannot be read back.
        notes.append(f"the image store is on a network filesystem ({kind}, "
                     f"{root}), where builds fail; `sticky-chat sandbox "
                     f"--fix` moves it to a local disk")
    try:
        probe = root
        while probe != "/" and not os.path.exists(probe):
            probe = os.path.dirname(probe)
        free = shutil.disk_usage(probe).free
        if free < 3 * 1024 ** 3:
            notes.append(f"only {free / 1024 ** 3:.1f} GB free at the image "
                         f"store ({root}); the image requires about 1 GB")
    except OSError:
        pass
    return notes


def try_out(fence: Fence, agent: Agent, image: str = DEFAULT_IMAGE) -> str:
    """Start `fence` for real, once, and say what it did. Empty if it works.

    The only check that counts. Everything else `sticky-chat sandbox` reports
    is a reading of this machine - a program on the path, a daemon that
    answers, a sysctl - and a fence can pass all of them and still not hold a
    tab: a uid that does not map, a mount the engine will not make, a store
    it cannot write. So this composes the very line a tab would run, around a
    throwaway project of ours, and has the fence do the two things a tab
    needs of it: run a program, and write a file into the project that comes
    back owned by you.

    The line is a tab's line with the terminal taken off, because there is no
    terminal here and both engines refuse `-t` without one.
    """
    scratch = os.path.join(sandbox_dir(), f"try-{os.getpid()}")
    try:
        os.makedirs(scratch, exist_ok=True)
        line = refence("sh -c 'id -u; : > sticky-try'", fence, scratch,
                       agent, image)
        make_home(line)
        words = ["-i" if word == "-it" else word
                 for word in shlex.split(line)]
        try:
            done = subprocess.run(words, capture_output=True, text=True,
                                  timeout=120, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"it would not start: {exc}"
        made = os.path.join(scratch, "sticky-try")
        if done.returncode:
            said = [line.strip() for line in (done.stderr or "").splitlines()
                    if line.strip() and not line.startswith("WARN")]
            return (said[-1] if said
                    else f"it started and exited {done.returncode}")
        if not os.path.exists(made):
            return ("it ran, and the file it wrote into the project is not "
                    "there: the project is not reaching the fence")
        owner = os.stat(made).st_uid
        if owner != os.getuid():
            return (f"it ran, and what it wrote into the project belongs to "
                    f"uid {owner} rather than to you")
        return ""
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def refence(command: str, fence: Fence, project: str, agent: Agent,
            image: str = DEFAULT_IMAGE,
            extra: list[str] | None = None) -> str:
    """`command`, fenced the way `fence` says - whatever it was before.

    Taking the old fence off first is what makes "another tab like this one,
    but on the host" work: a tab opened beside a container inherits the
    container's whole command line, and changing the answer at the prompt
    has to leave the agent's own arguments alone while replacing everything
    in front of them.

    And where a project's grants go on: every line composed here carries
    them, so a tab opened, moved or restarted reaches what its project was
    let reach without any caller having to remember to say so.
    """
    inside = inner_command(command)
    if fence is OFF:
        return inside
    # What the project has been granted, ahead of what this one command
    # line asked for, so an argument of yours still has the last word.
    net = net_args(fence, project, agent.name)
    extra = [*gpu_args(fence), *shm_args(fence),
             *tool_args(fence, agent.name), *net,
             *grant_args(fence, granted_rows(project)), *(extra or [])]
    if fence is BWRAP:
        return bwrap_command(
            inside, project, agent, extra, share_net=not net,
            enter=f"{BWRAP_TOOLS}/sticky-enter-bwrap" if net else "")
    return container_command(inside, project, agent, fence, image,
                             extra)


def make_home(command: str) -> None:
    """Make the directory a fenced command line will mount as the agent's home.

    Before the tab and not while the line is being built, because a line is
    built in places that are only looking at it - and because a tab put back
    by `resume` replays a line nobody built today. Either engine would make
    the directory itself if it were missing, and on Linux docker would make it
    owned by root and rootless podman by a subuid, both of them homes the
    agent cannot write in. Bubblewrap
    """
    home = home_of(command)
    if home:
        try:
            os.makedirs(home, exist_ok=True)
        except OSError:
            pass                        # the engine will say it better
        problem = ensure_gate(command)
        if problem:
            print(f"sticky: {problem}", file=sys.stderr)
        sign_home(home)
        # A note for an agent that reads it from its home is mounted over a
        # file there, and a container engine would make the directory for it
        # as root. Made here instead, and not through a link. Claude Code in
        # a container needs none: its note is under /etc.
        name = BRIEF_FILES.get(os.path.basename(home.rstrip("/")), "")
        folder = os.path.join(home, os.path.dirname(name))
        if name and (fenced_by(command) == BWRAP.name
                     or not name.startswith(".claude/")) \
                and stays_in(home, folder):
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError:
                pass


def split_command(command: str) -> tuple[str, str]:
    """A command line as (what fences it, what it runs). Empty first half
    when nothing does.

    Everything that edits a command line goes through here first. Without it
    a conversation id put "at the front, where this agent takes its
    subcommand" lands on `docker run`, and a line asked which conversation it
    names answers with whatever `-e` happened to look like a flag.
    """
    try:
        words = shlex.split(command)
    except ValueError:
        return "", command
    for index, word in enumerate(words):
        if word.startswith(f"{FENCE_ENV}="):
            # The marker, and then however many words of its own the fence
            # puts after it: one for the container, the image, and none for
            # the namespace, which has already said `--`. The fence names
            # itself in the marker, so the line says where its own boundary
            # is rather than every caller having to know.
            #
            # A marker naming a fence this version has never heard of is
            # read the way the only fence that ever carried one was - one
            # word, an image - because a line split in the wrong place is a
            # line a conversation id lands in the middle of, and that fails
            # as a tab that will not open rather than as a wrong answer.
            named = fence_named(word.split("=", 1)[1])
            ends = index + 1 + (named.follows if named else DOCKER.follows)
            inner = words[ends:]
            if not inner:
                return "", command
            return (" ".join(shell_quote(w) for w in words[:ends]),
                    " ".join(shell_quote(w) for w in inner))
    return "", command


def inner_command(command: str) -> str:
    """What a command line runs, with any fence taken off the front."""
    return split_command(command)[1]


def rejoin(fence: str, command: str) -> str:
    return f"{fence} {command}" if fence else command


def follow_project(command: str, project: str) -> str:
    """A remembered command line, on the image its project runs in now.

    A tab put back by `resume` comes back on the line it was recorded
    with, image and all - and the project may have branched off onto a
    project-specific environment image since, or switched back. Only
    between the two kinds sticky itself chooses: an image you named is
    still the one you named. And only onto an image that is there, in
    that engine's store: a tab put back does not wait for a build, and
    the line it had is one that ran.
    """
    fence, inside = split_command(command)
    named = fence_named(fenced_by(command)) if fence and project else None
    if not named or not named.uses_image:
        return command
    words = shlex.split(fence)
    was, now = words[-1], image_for(project)
    if was == now or not (was == DEFAULT_IMAGE or is_project_image(was)) \
            or not image_built(now, named.cli):
        return command
    return rejoin(" ".join(shell_quote(w) for w in [*words[:-1], now]),
                  inside)


# What a container runs that is not a job: its init, and sticky's own way
# in and out of it.
BOX_PLUMBING = ("docker-init", "catatonit", "tini", "sticky-enter",
                "sticky-netfwd")


def box_of(cli: str, pane: str, project: str = "") -> str:
    """The id of the container a tab runs in, or "".

    By the pane's id, which the container was given as `TMUX_PANE`. A tab
    opened before that was passed has none, and is found only if it is the
    one container with this project mounted - two would be a guess."""
    def ask(*words):
        try:
            done = subprocess.run([cli, *words], capture_output=True,
                                  text=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return ""
        return done.stdout if done.returncode == 0 else ""

    ids = ask("ps", "-q", "--no-trunc", "--filter",
              "label=sticky-chat=agent").split()
    mounted = []
    for box in ids:
        told = ask("inspect", "--format",
                   "{{range .Config.Env}}{{println .}}{{end}}"
                   "{{range .Mounts}}{{println \"mount\" .Source}}{{end}}",
                   box).splitlines()
        if pane and f"TMUX_PANE={pane}" in told:
            return box
        if project and f"mount {os.path.abspath(project)}" in told \
                and not any(t.startswith("TMUX_PANE=") for t in told):
            mounted.append(box)
    return mounted[0] if len(mounted) == 1 else ""


def box_jobs(cli: str, box: str) -> list[tuple[str, str, str]]:
    """What runs in a container, as (pid, how long, command), without its
    plumbing. The two engines ask `ps` differently and answer alike."""
    words = (["top", box, "pid", "etime", "args"] if cli == "podman"
             else ["top", box, "-eo", "pid,etime,args"])
    try:
        done = subprocess.run([cli, *words], capture_output=True, text=True,
                              timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    jobs = []
    for line in done.stdout.splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        if any(word in parts[2] for word in BOX_PLUMBING) \
                or parts[2].startswith("ps "):
            continue
        jobs.append((parts[0], parts[1], parts[2]))
    return jobs


def fenced_by(command: str) -> str:
    """Which fence a command line carries, or empty. The name, as chosen."""
    fence, _ = split_command(command)
    if not fence:
        return OFF.name
    try:
        words = shlex.split(fence)
    except ValueError:
        return ""
    for word in words:
        if word.startswith(f"{FENCE_ENV}="):
            return word.split("=", 1)[1]
    return ""


def home_of(command: str) -> str:
    """The host directory a sandboxed command line uses as the agent's home.

    Empty for a tab that runs on the host, where the agent's home is yours
    and every caller already knows how to find it. This is what lets the
    sidebar read a containerised agent's transcript without knowing that
    there is a container: it is a path on this disk either way.
    """
    fence, _ = split_command(command)
    if not fence:
        return ""
    try:
        words = shlex.split(fence)
    except ValueError:
        return ""
    if f"{FENCE_ENV}={BWRAP.name}" in words:
        # The namespace fence has no `-v` and no fixed target to look for:
        # its home goes on top of yours, wherever that is. So both halves
        # are read off the line - what HOME was set to, and which directory
        # of ours was bound there - which is what keeps a line readable on a
        # machine whose $HOME has changed since it was written, and what
        # lets `real_home` fall back to /home/agent without anything here
        # needing to know that it did.
        return bound_at(words, setting(words, "HOME"))
    for index, word in enumerate(words):
        if word != "-v" or index + 1 >= len(words):
            continue
        # `src:dst` or `src:dst:options`, and the options are what `:z` on a
        # machine with SELinux adds - so the last word is only the target
        # when it is not one of them.
        parts = words[index + 1].split(":")
        if len(parts) > 2 and parts[-1] in ("z", "Z", "ro", "rw"):
            parts.pop()
        if len(parts) >= 2 and parts[-1] == CONTAINER_HOME:
            return ":".join(parts[:-1])
    return ""


def setting(words: list[str], name: str) -> str:
    """What `--setenv name` is set to on a bubblewrap command line."""
    for index, word in enumerate(words[:-2]):
        if word == "--setenv" and words[index + 1] == name:
            return words[index + 2]
    return ""


def bound_at(words: list[str], target: str) -> str:
    """The host directory a bubblewrap command line binds onto `target`.

    The first one, because ours is written before anything of yours and an
    argument of yours that binds over it has not changed where the agent's
    transcript is on this disk - which is the only thing the caller wants to
    know.
    """
    if not target:
        return ""
    for index, word in enumerate(words[:-2]):
        if word == "--bind" and words[index + 2] == target:
            return words[index + 1]
    return ""
