"""The fence around an agent, and what a fenced command line still allows.

The container itself is the engine's business. What is ours is the command
line: it has to say the same thing to the agent that an unfenced one did,
survive being edited by everything that edits command lines, and be readable
back - which fence, which home - by a sidebar that never sees the container.

Where podman is tested on its own it is because it is not docker underneath:
it is rootless, so who the container runs as is a thing the line has to say
out loud, and it keeps its own image store, so every question about the image
has an answer per engine. Everything else is asserted to be the same line,
which is the point of the table.

The namespace fence has a second reason to be tested here and tested hard.
Nobody has ever run it - bwrap is Linux only and this was written on a Mac -
so the composed line, the order of the binds and the boundary they parse back
to are the only part of it that anything checks at all. Everything below that
needs a kernel is one `@pytest.mark.integration` test that skips itself.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import time

import pytest

from conftest import LAUNCHER, SOCKET


@pytest.fixture(autouse=True)
def state_home(tmp_path, monkeypatch):
    """Nothing here writes into the state directory you are using.

    Building a command line does not touch the disk - the home is made when
    the tab is opened, not when the line is written - but `remember` does,
    and a test that changed what your next tab defaults to would be a test
    with a side effect nobody asked for."""
    import sticky_chat.sandbox as box

    monkeypatch.setattr(box, "STATE_HOME", str(tmp_path / "state"))
    # The network fence is on by default; here it is off unless a test
    # about it says on, so a line under test is the line it always was.
    os.makedirs(tmp_path / "state" / "sandbox", exist_ok=True)
    (tmp_path / "state" / "sandbox" / "net").write_text("off\n")


@pytest.fixture
def box(sticky, monkeypatch):
    found = sticky.sandbox if hasattr(sticky, "sandbox") else __import__(
        "sticky_chat.sandbox", fromlist=["sandbox"])
    # A build in a test is a stand-in for the engine, and is not to go
    # asking the real one where its store is. The test of this says so.
    if not hasattr(found, "real_build_scratch"):
        found.real_build_scratch = found.build_scratch
    monkeypatch.setattr(found, "build_scratch", lambda fence: "")
    monkeypatch.setattr(found, "disk_full", lambda fence: "")
    if not hasattr(found, "real_sweep_images"):
        found.real_sweep_images = found.sweep_images
        found.real_image_id = found.image_id
    monkeypatch.setattr(found, "sweep_images", lambda cli, also="": None)
    if not hasattr(found, "real_run_logged"):
        found.real_run_logged = found.run_logged

    def stand_in(command, env, quiet):
        """The build as the tests stand in for it: one call to `run`."""
        done = found.subprocess.run(command, capture_output=quiet,
                                    text=True, timeout=3600, env=env)
        return done.returncode, (getattr(done, "stderr", "") or ""
                                 ).strip().splitlines()[-5:]

    monkeypatch.setattr(found, "run_logged", stand_in)
    monkeypatch.setattr(found, "image_id", lambda image, cli: "")
    return found


def wrapped(box, sticky, command="claude --dangerously-skip-permissions",
            project="/Users/me/Code/thing"):
    return box.container_command(command, project, sticky.CLAUDE)


class TestWhatTheContainerCanReach:

    def test_the_project_is_mounted_at_its_own_path(self, box, sticky):
        """Not at /workspace. Every path either side names is then the same
        path - which matters most for the directory the agent files its
        transcript under, because that directory is named after the
        project's own path."""
        words = shlex.split(wrapped(box, sticky))
        mounts = [words[i + 1] for i, w in enumerate(words) if w == "-v"]
        assert "/Users/me/Code/thing:/Users/me/Code/thing" in mounts
        assert "-w" in words
        assert words[words.index("-w") + 1] == "/Users/me/Code/thing"

    def test_nothing_else_of_yours_goes_in(self, box, sticky):
        """Two mounts, and the second is a directory sticky made."""
        words = shlex.split(wrapped(box, sticky))
        mounts = [words[i + 1] for i, w in enumerate(words) if w == "-v"]
        assert len(mounts) == 2
        home = [m for m in mounts if m.endswith(f":{box.CONTAINER_HOME}")]
        assert home and home[0].startswith(box.sandbox_dir())
        assert os.path.expanduser("~/.ssh") not in " ".join(mounts)

    def test_it_runs_as_you(self, box, sticky):
        """A container writing into the bind mount as anybody else leaves
        files you cannot edit, and an agent that is root refuses to skip
        permission prompts."""
        words = shlex.split(wrapped(box, sticky))
        assert words[words.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"

    def test_a_labelled_mount_still_reads_back(self, box, sticky,
                                               monkeypatch):
        """On a machine with SELinux the mount carries `:z`, which is the
        difference between a project the container can read and a tab that
        comes up on an empty directory - and the home has to be findable
        through it, because that is where the transcript is."""
        monkeypatch.setattr(box, "relabel", lambda: ":z")
        line = box.container_command("claude", "/p/x", sticky.CLAUDE)
        assert " -v /p/x:/p/x:z " in f" {line} "
        assert box.home_of(line) == box.agent_home("claude")
        assert box.inner_command(line) == "claude"

    def test_a_secret_is_named_and_never_copied(self, box, sticky,
                                                monkeypatch):
        """`-e NAME` with no value: it is the host's environment that
        decides whether there is one, and the key itself never goes onto a
        command line that is written down in a window record."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
        line = wrapped(box, sticky)
        assert " -e ANTHROPIC_API_KEY " in f" {line} "
        assert "sk-secret" not in line


    def test_building_a_line_touches_nothing(self, box, sticky):
        """The home is made when a tab opens, not when a line is written -
        and lines are written by things that are only looking at them."""
        line = wrapped(box, sticky)
        assert not os.path.exists(box.agent_home("claude"))
        box.make_home(line)
        assert os.path.isdir(box.agent_home("claude"))


class TestTakingTheFenceOffAgain:

    def test_a_fenced_line_reads_back(self, box, sticky):
        line = wrapped(box, sticky)
        assert box.inner_command(line) == "claude --dangerously-skip-permissions"
        assert box.fenced_by(line) == "docker"
        assert box.home_of(line) == box.agent_home("claude")

    def test_a_plain_line_is_left_alone(self, box, sticky):
        plain = "claude --dangerously-skip-permissions"
        assert box.split_command(plain) == ("", plain)
        assert box.fenced_by(plain) == "off"
        assert box.home_of(plain) == "", "the home is yours, and known"

    def test_the_fence_can_be_swapped_for_another(self, box, sticky):
        """`C-g c` beside a container inherits the container's whole command
        line; answering `off` at the prompt has to leave the agent's own
        arguments alone while replacing everything in front of them."""
        line = wrapped(box, sticky)
        bare = box.refence(line, box.OFF, "/Users/me/Code/thing", sticky.CLAUDE)
        assert bare == "claude --dangerously-skip-permissions"
        again = box.refence(bare, box.DOCKER, "/Users/me/Code/thing",
                            sticky.CLAUDE)
        assert again.startswith("docker run") and again.endswith(bare)
        assert box.refence(line, box.DOCKER, "/Users/me/Code/thing",
                           sticky.CLAUDE) == again, \
            "and fencing a fenced line is the same line, not a longer one"

    def test_a_conversation_id_lands_on_the_agent(self, box, sticky):
        """The one that would break silently: an id put where this agent
        takes its subcommand - first, before anything else - lands on
        `docker run` and the tab dies as it opens."""
        for agent in (sticky.CLAUDE, sticky.CODEX):
            line = box.container_command(agent.command, "/p", agent)
            named = sticky.with_words(line, ["--session-id", "abc"], agent)
            assert box.inner_command(named).startswith(agent.command.split()[0])
            assert "--session-id abc" in box.inner_command(named)
            assert "--session-id" not in box.split_command(named)[0]

    def test_asking_what_it_names_asks_the_agents_half(self, box, sticky):
        line = box.container_command("claude --session-id abc", "/p",
                                     sticky.CLAUDE)
        assert sticky.session_named(line, sticky.CLAUDE) == "abc"
        assert sticky.names_a_session(line, sticky.CLAUDE)
        dropped = sticky.without_session(line, sticky.CLAUDE)
        assert box.fenced_by(dropped) == "docker", "still fenced"
        assert box.inner_command(dropped) == "claude"

    def test_a_sandboxed_tab_comes_back_sandboxed(self, box, sticky):
        """What `resume` and `C-g o` replay is the recorded command line."""
        line = box.container_command("claude", "/p", sticky.CLAUDE)
        back = sticky.resume_command({"command": line, "agent": "claude",
                                      "session": "1234", "agent_session": ""})
        assert box.fenced_by(back) == "docker"
        assert box.inner_command(back) == "claude --resume 1234"


class TestWhichFenceATabGets:

    def args(self, **fields):
        return argparse.Namespace(**{"sandbox": "", "agent_cmd": None,
                                     "sandbox_image": "", "sandbox_arg": [],
                                     **fields})

    def test_a_command_you_named_is_left_alone(self, sticky):
        """`--agent-cmd` is the one case where we have no idea what the
        words mean, so a default fence does not go around them."""
        got = sticky.fence_tab("weird --thing", "/p", sticky.CLAUDE,
                               self.args(agent_cmd="weird --thing"))
        assert got == "weird --thing"

    def test_a_tab_opened_beside_another_keeps_its_fence(self, sticky):
        line = "claude --dangerously-skip-permissions"
        assert sticky.fence_tab(line, "/p", sticky.CLAUDE, self.args(),
                                inherited=True) == line

    def test_a_fence_nobody_asked_for_steps_aside(self, sticky, monkeypatch,
                                                  capsys):
        """The default is a preference. A preference should not be able to
        make `sticky-chat start` fail on a laptop where docker is down."""
        monkeypatch.setattr(sticky.commands, "default_fence", lambda: "docker")
        monkeypatch.setattr(sticky.commands, "unavailable",
                            lambda fence: "the docker daemon is not running")
        got = sticky.fence_tab("claude", "/p", sticky.CLAUDE, self.args())
        assert got == "claude"
        assert "not running" in capsys.readouterr().err

    def test_a_fence_you_asked_for_stops_the_tab(self, sticky, monkeypatch):
        """Opening it unfenced instead would be the one outcome nobody
        asked for."""
        monkeypatch.setattr(sticky.commands, "unavailable",
                            lambda fence: "docker is not installed")
        with pytest.raises(SystemExit):
            sticky.fence_tab("claude", "/p", sticky.CLAUDE,
                             self.args(sandbox="docker"))

    def test_an_unknown_fence_is_a_mistake_worth_stopping_for(self, sticky):
        with pytest.raises(SystemExit):
            sticky.fence_tab("claude", "/p", sticky.CLAUDE,
                             self.args(sandbox="chroot"))

    def test_the_agents_own_sandbox_flag_is_pointed_at_the_dashes(
            self, sticky, capsys):
        """`--sandbox danger-full-access` is codex's flag, and sticky's
        parser takes the name first. The answer is `--`, and the message
        says so rather than listing four fences that are not what was
        meant."""
        with pytest.raises(SystemExit):
            sticky.fence_tab("codex", "/p", sticky.CODEX,
                             self.args(sandbox="danger-full-access"))
        said = capsys.readouterr().err
        assert "-- --sandbox danger-full-access" in said
        assert "reaches the agent untouched" in said

    def test_off_takes_a_fence_off(self, sticky, box):
        line = box.container_command("claude", "/p", sticky.CLAUDE)
        assert sticky.fence_tab(line, "/p", sticky.CLAUDE,
                                self.args(sandbox="off")) == "claude"


class TestRememberingTheAnswer:

    def test_what_you_said_last_time_is_the_next_default(self, box):
        assert box.remembered() == ""
        box.remember("off")
        assert box.remembered() == "off"
        assert box.default_fence() == "off"
        box.remember("docker")
        assert box.default_fence() == "docker"

    def test_a_fence_that_does_not_exist_is_not_remembered(self, box):
        box.remember("chroot")
        assert box.remembered() == ""

    def test_the_dockerfile_is_yours_once_it_exists(self, box):
        """It is a file rather than a string so that you can add your
        toolchain to it, and a build that reverted your edits would be
        worse than no file at all."""
        path = box.write_dockerfile()
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\nRUN echo mine\n")
        assert box.write_dockerfile() == path
        with open(path, encoding="utf-8") as fh:
            assert "RUN echo mine" in fh.read()


class TestTheDefaultFenceAsksBeforeItBuilds:
    """The default is the strongest fence to be had, and a build is asked for.

    This is here because the first version of it got it wrong and shipped:
    `default_fence` inferred the answer from what the machine could run, so
    `sticky-chat start` on a machine with a container engine up went away for
    minutes pulling a base image and building one, for a fence nobody had
    asked for. The two halves of the fix are asserted apart - what an unasked
    tab gets, and what happens when the image it would need is not there -
    because they failed together and either one alone would have been enough
    to be caught by.
    """

    def args(self, **fields):
        return argparse.Namespace(**{"sandbox": "", "agent_cmd": None,
                                     "sandbox_image": "", "sandbox_arg": [],
                                     **fields})

    def ready(self, sticky, monkeypatch, built=False, answer=None):
        """A machine where every fence could be had, and a note of whether
        anything asked to build."""
        done = []
        monkeypatch.setattr(sticky.commands, "unavailable", lambda fence: "")
        monkeypatch.setattr(sticky.commands, "unreachable",
                            lambda *a, **k: "")
        monkeypatch.setattr(sticky.commands, "image_built",
                            lambda *a, **k: built)
        monkeypatch.setattr(sticky.commands, "build_when_ready",
                            lambda *a, **k: done.append("built") or "")
        if answer is not None:
            monkeypatch.setattr(sticky.commands, "ask",
                                lambda question, choices:
                                done.append(question) or answer)
        return done

    def test_a_fence_that_could_be_had_is_the_default_until_told(self, box,
                                                              monkeypatch):
        monkeypatch.setattr(box, "unavailable", lambda fence: "")
        assert box.suggested_fence() == "podman", "there is one to be had"
        assert box.default_fence() == "podman", "fenced unless told not to"
        box.remember("off")
        assert box.default_fence() == "off", "and off is an answer too"

    def test_the_answer_on_record_is_the_default(self, box, monkeypatch):
        monkeypatch.setattr(box, "unavailable", lambda fence: "")
        box.remember("podman")
        assert box.default_fence() == "podman"

    def test_an_unasked_tab_opens_on_the_host(self, sticky, monkeypatch):
        """And asks no engine anything on the way: a start that has to wait
        for a daemon to answer before the first pane comes up is the other
        half of what was wrong with inferring this."""
        done = self.ready(sticky, monkeypatch)
        got = sticky.fence_tab("claude", "/p", sticky.CLAUDE, self.args())
        assert got == "claude"
        assert done == []

    def test_a_remembered_fence_asks_before_it_builds(self, sticky,
                                                      monkeypatch, capsys):
        """`n` leaves the tab unfenced rather than leaving it unopened: a
        remembered answer is a preference, and the image is a thing you can
        build later with one line, which is the line it prints."""
        done = self.ready(sticky, monkeypatch, answer="n")
        sticky.sandbox.remember("docker")
        got = sticky.fence_tab("claude", "/p", sticky.CLAUDE, self.args())
        assert got == "claude"
        assert "built" not in done, "nothing was built"
        assert "Build it now?" in done[0]
        said = capsys.readouterr().err
        assert "not fenced" in said and "sandbox --build docker" in said

    def test_enter_is_a_yes(self, sticky, monkeypatch):
        """The fence is the answer on record, so the image it needs is what
        was asked for: `y` is offered first, and first is what Enter takes."""
        asked = []
        done = self.ready(sticky, monkeypatch)
        monkeypatch.setattr(sticky.commands, "ask",
                            lambda question, choices:
                            asked.append(choices) or choices[0])
        sticky.sandbox.remember("docker")
        got = sticky.fence_tab("claude", "/p", sticky.CLAUDE, self.args())
        assert asked == ["y/n"]
        assert done == ["built"]
        assert sticky.sandbox.fenced_by(got) == "docker"

    def test_no_terminal_to_ask_at_is_a_no(self, sticky, monkeypatch,
                                           capsys):
        """`ask` answers nothing when there is no tty, and nothing is not
        yes. This is the path a script takes."""
        done = self.ready(sticky, monkeypatch)
        sticky.sandbox.remember("docker")
        assert not sys.stdin.isatty(), "the premise of the test"
        got = sticky.fence_tab("claude", "/p", sticky.CLAUDE, self.args())
        assert got == "claude"
        assert done == []
        assert "not fenced" in capsys.readouterr().err

    def test_saying_yes_builds_it_and_fences_the_tab(self, sticky,
                                                     monkeypatch):
        done = self.ready(sticky, monkeypatch, answer="y")
        sticky.sandbox.remember("docker")
        got = sticky.fence_tab("claude", "/p", sticky.CLAUDE, self.args())
        assert "built" in done
        assert got.startswith("docker run")

    def test_a_fence_you_named_is_not_asked_about(self, sticky, monkeypatch):
        """Naming a container is asking for the image it runs in. The
        question is for the answer that came off a file, not for the one on
        the command line in front of you."""
        done = self.ready(sticky, monkeypatch,
                          answer=None)   # `ask` left real: calling it fails
        monkeypatch.setattr(sticky.commands, "ask",
                            lambda *a: pytest.fail("asked anyway"))
        got = sticky.fence_tab("claude", "/p", sticky.CLAUDE,
                               self.args(sandbox="docker"))
        assert "built" in done
        assert got.startswith("docker run")

    def test_a_built_image_is_not_asked_about_either(self, sticky,
                                                     monkeypatch):
        """The question is about the minutes, and there are none to spend
        when the image is already in the store."""
        self.ready(sticky, monkeypatch, built=True)
        monkeypatch.setattr(sticky.commands, "ask",
                            lambda *a: pytest.fail("asked anyway"))
        sticky.sandbox.remember("docker")
        got = sticky.fence_tab("claude", "/p", sticky.CLAUDE, self.args())
        assert got.startswith("docker run")


class TestAptInsideARootlessContainer:
    """The Dockerfile's one concession to how podman maps uids.

    apt drops to the `_apt` user to fetch, and a rootless container whose uid
    map holds a single id cannot: `setgroups 65534 failed - Operation not
    permitted`, then `Method http has died unexpectedly`, and a build that
    ends at step 2 having pulled the base image for nothing. Met on a machine
    whose home is on NFS and whose /etc/subuid has no ranges in it.
    """

    def test_apt_is_told_to_fetch_as_root(self, box):
        text = box.DOCKERFILE
        assert 'APT::Sandbox::User "root"' in text
        assert text.index("apt.conf.d") < text.index("apt-get update"), \
            "and told before the first fetch, not after it"

    def test_the_file_on_disk_says_it_too(self, box):
        """The template is what a new machine gets; the file is what builds.
        An older machine keeps its own file, which is the point of the file -
        and is why this was worth saying out loud in the docs."""
        with open(box.write_dockerfile(), encoding="utf-8") as fh:
            assert 'APT::Sandbox::User "root"' in fh.read()


class TestMoreThanOneEngine:
    """docker and podman, and the one place they really differ: who the
    container runs as.

    Everything else a line says is asserted to be the same line, because a
    fence is meant to be a row in a table rather than a branch - the day that
    stops being true is the day `split_command`, `home_of` and `fenced_by`
    each have to be told which engine wrote the line they are reading.
    """

    def both(self, box, sticky, command="claude", project="/p"):
        return (box.container_command(command, project, sticky.CLAUDE,
                                      box.DOCKER),
                box.container_command(command, project, sticky.CLAUDE,
                                      box.PODMAN))

    def test_podman_is_a_row_in_the_table(self, box):
        assert box.fence_named("podman") is box.PODMAN
        assert box.PODMAN in box.FENCES
        assert "podman" in box.fence_choices()
        assert box.PODMAN.cli == "podman" and box.PODMAN.needs == "podman"

    def test_a_fence_without_an_engine_asks_for_no_program(self, box):
        """`cli` and `needs` are two questions, which is why they are two
        fields: a fence that fences without a container to run has something
        to install and nothing to type `run` at."""
        assert box.OFF.cli == "" and box.OFF.needs == ""

    def test_the_line_differs_only_in_the_engine_and_the_mapping(self, box,
                                                                sticky):
        """The one assertion that keeps the two honest. Everything a line is
        later asked - which fence, which home, which conversation - is read
        back off words that are in the same places.

        Three words may differ and no others: the engine at the front, the
        mapping that makes rootless podman run as you, and the marker, which
        names the fence rather than the engine because that is the word `C-g b`
        reads to know what it is taking off."""
        docker, podman = self.both(box, sticky)
        assert podman.split(" ", 1)[0] == "podman"

        def bones(line):
            words = shlex.split(line.split(" ", 1)[1])
            return [w for w in words
                    if w != "--userns" and not w.startswith("keep-id")
                    and not w.startswith(f"{box.FENCE_ENV}=")]

        assert bones(podman) == bones(docker)

    def test_rootless_podman_is_told_to_keep_your_uid(self, box, sticky):
        """The whole of what makes podman not docker. Without this the
        container runs as a subuid of yours - uid 501 inside is 100500 out -
        and the files the agent writes into your project come back owned by a
        number you have no account for; without the `--user` beside it the
        agent is root, and Claude Code will not skip permission prompts as
        root. Spelled out rather than the bare `keep-id` because on macOS the
        user podman maps is the Linux account inside its machine VM, whose gid
        is not the one the image's `agent` was built with."""
        docker, podman = self.both(box, sticky)
        words = shlex.split(podman)
        assert words[words.index("--userns") + 1] == \
            f"keep-id:uid={os.getuid()},gid={os.getgid()}"
        assert words[words.index("--user") + 1] == \
            f"{os.getuid()}:{os.getgid()}"
        assert "--userns" not in shlex.split(docker), \
            "docker's daemon is root and calls keep-id an error"

    def test_root_is_not_told_to_keep_an_id_it_already_has(self, box, sticky,
                                                          monkeypatch):
        """podman refuses `keep-id` outright for the root user, and a fence
        that asked for it there would be a tab that will not start."""
        monkeypatch.setattr(box.os, "getuid", lambda: 0)
        monkeypatch.setattr(box.os, "getgid", lambda: 0)
        line = box.container_command("claude", "/p", sticky.CLAUDE, box.PODMAN)
        assert "--userns" not in shlex.split(line)

    def test_an_account_with_one_uid_runs_as_the_containers_root(
            self, box, sticky, monkeypatch):
        """A managed Linux box with no /etc/subuid range for you: podman's
        map is one line, container root is you and there is nobody else to
        be. `keep-id` cannot be had there and `--user <you>` would name a
        number that is not mapped, so neither is said - and the agent is told
        the root it finds itself as is a fenced one, which is what Claude
        Code asks before it will skip permission prompts as root."""
        monkeypatch.setattr(box, "one_uid", lambda cli="podman": True)
        line = box.container_command(
            "claude --dangerously-skip-permissions", "/p", sticky.CLAUDE,
            box.PODMAN)
        words = shlex.split(line)
        assert "--user" not in words and "--userns" not in words
        assert "IS_SANDBOX=1" in words
        assert box.fenced_by(line) == "podman"
        assert box.inner_command(line) == \
            "claude --dangerously-skip-permissions"

    def test_docker_is_never_asked_how_many_uids_it_has(self, box, sticky,
                                                        monkeypatch):
        """Its daemon is root and obeys `--user`; the question is podman's."""
        monkeypatch.setattr(box, "one_uid", lambda cli="podman": True)
        words = shlex.split(box.container_command("claude", "/p",
                                                  sticky.CLAUDE, box.DOCKER))
        assert "--user" in words and "IS_SANDBOX=1" not in words

    def test_one_uid_is_read_off_the_map_podman_would_use(self, box,
                                                          monkeypatch):
        """Not out of /etc/subuid: ranges can come from a directory, and the
        map is the answer that counts. One line of one id is the case; the
        usual two lines are not, and neither is an engine that says nothing."""
        class Done:
            def __init__(self, out, code=0):
                self.stdout, self.returncode = out, code

        monkeypatch.setattr(box.sys, "platform", "linux")
        monkeypatch.setattr(box.os, "getuid", lambda: 4242)
        for out, code, want in (
                ("         0      4242          1\n", 0, True),
                ("         0      4242          1\n"
                 "         1     100000      65536\n", 0, False),
                ("", 125, False)):
            box._ONE_UID.clear()
            monkeypatch.setattr(box.subprocess, "run",
                                lambda *a, _o=out, _c=code, **k: Done(_o, _c))
            assert box.one_uid("podman") is want
        box._ONE_UID.clear()

    def test_the_image_builds_where_a_uid_cannot_be_given_away(self, box):
        """With one uid, `chown <you>` inside the build is a number that is
        not mapped and fails; a build that ended there would end a fence that
        otherwise works."""
        assert "(chown $UID:$GID /home/agent || true)" in box.DOCKERFILE

    def test_a_podman_line_reads_back_like_any_other(self, box, sticky):
        """The marker carries the fence's name, so the pane knows which box it
        is in and `C-g b` knows what it is taking off."""
        _, podman = self.both(box, sticky,
                              command="claude --dangerously-skip-permissions")
        assert box.fenced_by(podman) == "podman"
        assert box.inner_command(podman) == \
            "claude --dangerously-skip-permissions"
        assert box.home_of(podman) == box.agent_home("claude")

    def test_both_engines_share_one_home(self, box, sticky):
        """Decided rather than fallen into: both are made to run as you, so a
        login written in a docker tab is a login a podman tab can use, and
        moving a tab between them carries no conversation because the
        conversation is already where the agent will look."""
        docker, podman = self.both(box, sticky)
        assert box.home_of(docker) == box.home_of(podman)

    def test_a_tab_moves_straight_from_one_engine_to_the_other(self, box,
                                                              sticky):
        """`refence` takes the old fence off before putting the new one on, so
        docker to podman is one move and not two."""
        docker, podman = self.both(box, sticky)
        fresh = {fence.name: box.refence("claude", fence, "/p", sticky.CLAUDE)
                 for fence in (box.DOCKER, box.PODMAN)}
        assert box.refence(docker, box.PODMAN, "/p",
                           sticky.CLAUDE) == fresh["podman"]
        assert box.refence(podman, box.DOCKER, "/p",
                           sticky.CLAUDE) == fresh["docker"]
        assert box.refence(podman, box.OFF, "/p", sticky.CLAUDE) == "claude"

    def test_a_conversation_id_still_lands_on_the_agent(self, box, sticky):
        """The failure that would break silently, asked of podman too: the
        `--userns` argument is another word in front of the agent's own, and a
        parser that counted words rather than finding the marker would put the
        id on `podman run`."""
        line = box.container_command("claude", "/p", sticky.CLAUDE, box.PODMAN)
        named = sticky.with_words(line, ["--session-id", "abc"], sticky.CLAUDE)
        assert box.inner_command(named) == "claude --session-id abc"
        assert "--session-id" not in box.split_command(named)[0]
        assert box.fenced_by(named) == "podman"
        assert box.home_of(named) == box.agent_home("claude")

    def test_a_podman_tab_comes_back_a_podman_tab(self, box, sticky):
        line = box.container_command("claude", "/p", sticky.CLAUDE, box.PODMAN)
        back = sticky.resume_command({"command": line, "agent": "claude",
                                      "session": "1234", "agent_session": ""})
        assert box.fenced_by(back) == "podman"
        assert box.inner_command(back) == "claude --resume 1234"


class TestAskingWhatThisMachineCanRun:

    def probe(self, box, monkeypatch, answers):
        """Stand in for the engines, and record what was typed at them."""
        asked = []

        def fake(command, **kw):
            asked.append(list(command))
            code = 0 if answers.get(command[0], False) else 1
            return subprocess.CompletedProcess(command, code, "", "")

        monkeypatch.setattr(box, "_DAEMON", {})
        monkeypatch.setattr(box.subprocess, "run", fake)
        monkeypatch.setattr(box.shutil, "which",
                            lambda name: f"/usr/bin/{name}")
        return asked

    def test_the_probe_asks_for_no_field_only_one_of_them_has(self, box,
                                                             monkeypatch):
        """The bug this replaced: `info --format {{.ServerVersion}}` is a
        docker key, podman's info has no such field, and a template that
        cannot execute makes podman exit non-zero - so a probe reading only
        the exit status called a running engine down and the fence was never
        offered."""
        asked = self.probe(box, monkeypatch, {"podman": True})
        assert box.daemon_running("podman") is True
        assert asked == [["podman", "info"]]

    def test_each_engine_is_asked_on_its_own(self, box, monkeypatch):
        """One cached boolean for the machine would have had podman inherit
        docker's answer: offered a fence that cannot start, and a tab whose
        pane dies as it opens."""
        self.probe(box, monkeypatch, {"docker": True})
        assert box.unavailable(box.DOCKER) == ""
        assert "podman machine start" in box.unavailable(box.PODMAN)
        assert box.suggested_fence() == "docker"

    def test_an_engine_that_is_down_is_said_so_in_its_own_words(self, box,
                                                               monkeypatch):
        """The fix is not the same fix: docker has a daemon to start and
        podman, off Linux, has a virtual machine."""
        self.probe(box, monkeypatch, {})
        assert box.unavailable(box.DOCKER) == \
            "the docker daemon is not running"
        assert "machine" in box.unavailable(box.PODMAN)

    def test_a_missing_program_is_said_before_anything_is_asked(self, box,
                                                               monkeypatch):
        self.probe(box, monkeypatch, {})
        monkeypatch.setattr(box.shutil, "which", lambda name: None)
        assert box.unavailable(box.PODMAN) == "podman is not installed"

    def test_podman_alone_is_the_one_that_gets_suggested(self, box,
                                                         monkeypatch):
        """A machine with one engine should not have to be told which."""
        self.probe(box, monkeypatch, {"podman": True})
        assert box.suggested_fence() == "podman"
        assert box.engine_named() is box.PODMAN

    def test_warming_up_asks_every_engine_at_once(self, box, monkeypatch):
        """They are independent round trips and the prompt prints all of them,
        so waiting for one before starting the next would cost the second of
        keystrokes this was written to save."""
        self.probe(box, monkeypatch, {"docker": True, "podman": True})
        box.warm_up()
        for _ in range(100):
            if len(box._DAEMON) == 2:
                break
            time.sleep(0.05)
        assert box._DAEMON == {"docker": True, "podman": True}


class TestTwoStoresAndOneTag:
    """Each engine keeps its own images, so the same tag is two images and
    every question about one carries the engine being asked."""

    def asked(self, box, monkeypatch, out=""):
        seen = []

        def fake(command, **kw):
            seen.append(list(command))
            return subprocess.CompletedProcess(command, 0, out, "")

        monkeypatch.setattr(box.subprocess, "run", fake)
        return seen

    def test_the_image_is_asked_of_the_engine_that_will_run_it(self, box,
                                                              monkeypatch):
        """Asking docker whether a podman tab can start answers yes and then
        respawns the pane onto a `podman run` of an image that is not there -
        and a pane whose command dies takes its window and the sidebar."""
        seen = self.asked(box, monkeypatch, out="abc123\n")
        assert box.image_built("sticky-agent:latest", "podman")
        assert seen == [["podman", "image", "ls", "-q", "sticky-agent:latest"]]

    def test_the_probe_for_the_agent_runs_in_that_engine_too(self, box,
                                                             monkeypatch):
        seen = self.asked(box, monkeypatch, out="/usr/local/bin/claude\n")
        assert box.runs_in_image("sticky-agent:latest", "claude", [], "podman")
        assert seen[0][0] == "podman"

    def test_a_build_fills_one_store_from_the_one_dockerfile(self, box,
                                                             monkeypatch):
        """podman reads the file docker wrote, with the same build arguments,
        because the account it bakes in is the uid both engines are then told
        to run as."""
        seen = self.asked(box, monkeypatch)
        assert box.build_image("sticky-agent:latest", "podman") == ""
        assert seen[0][:2] == ["podman", "build"]
        assert box.dockerfile_path() in seen[0]
        assert f"UID={os.getuid()}" in seen[0]

    def test_a_build_says_which_store_it_is_filling(self, box, monkeypatch):
        """`--build` on its own means the engine a new tab would open in,
        which on a one-engine machine is the only answer there was; named, it
        is whichever you said."""
        monkeypatch.setattr(box, "unavailable", lambda fence: "")
        box.remember("podman")
        assert box.engine_named("") is box.PODMAN
        assert box.engine_named("docker") is box.DOCKER
        assert box.engine_named("off") is None, "nothing to build for no fence"
        assert box.engine_named("chroot") is None

    def test_a_machine_with_no_engine_is_told_what_is_missing(self, box,
                                                              monkeypatch):
        """Rather than being asked to rephrase: the answer names docker so
        that `unavailable` can say it is not installed."""
        monkeypatch.setattr(box, "unavailable", lambda fence: "nothing here")
        assert box.engine_named("") is box.DOCKER


class TestCarryingAConversationAcross:
    """Boxing a running tab restarts the agent, and an agent restarted in a
    container looks for its conversation in the container's home - where
    there has never been one. This is the copy that stops `--resume` coming
    back as a new conversation wearing the old notes."""

    def written(self, home, sticky, session, project="/Users/me/Code/thing",
                text="before"):
        path = sticky.conversation_file(sticky.CLAUDE, project, session,
                                        str(home))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_the_conversation_goes_where_the_agent_will_look(self, box,
                                                            sticky, tmp_path):
        """Same project path either side, so the directory the agent files it
        under is the same name - a copy, not a translation."""
        host, boxed = tmp_path / "host", tmp_path / "boxed"
        self.written(host, sticky, "abc")
        carried, why = box.carry_history(sticky.CLAUDE, "/Users/me/Code/thing",
                                        "abc", str(host), str(boxed))
        assert carried and not why
        landed = sticky.conversation_file(sticky.CLAUDE,
                                         "/Users/me/Code/thing", "abc",
                                         str(boxed))
        with open(landed, encoding="utf-8") as fh:
            assert fh.read() == "before"

    def test_the_hour_in_the_box_comes_back_out(self, box, sticky, tmp_path):
        host, boxed = tmp_path / "host", tmp_path / "boxed"
        self.written(host, sticky, "abc", text="before")
        there = self.written(boxed, sticky, "abc", text="before\nand after")
        os.utime(there, (time.time() + 10, time.time() + 10))
        carried, why = box.carry_history(sticky.CLAUDE, "/Users/me/Code/thing",
                                        "abc", str(boxed), str(host))
        assert carried and not why
        with open(sticky.conversation_file(
                sticky.CLAUDE, "/Users/me/Code/thing", "abc",
                str(host)), encoding="utf-8") as fh:
            assert fh.read() == "before\nand after"

    def test_an_older_copy_does_not_overwrite_a_newer_one(self, box, sticky,
                                                          tmp_path):
        """Newer wins, or unboxing twice would put back what the box had
        already carried on from."""
        host, boxed = tmp_path / "host", tmp_path / "boxed"
        old = self.written(host, sticky, "abc", text="stale")
        self.written(boxed, sticky, "abc", text="current")
        os.utime(old, (time.time() - 600, time.time() - 600))
        assert box.carry_history(sticky.CLAUDE, "/Users/me/Code/thing", "abc",
                                 str(host), str(boxed)) == (True, "")
        with open(sticky.conversation_file(
                sticky.CLAUDE, "/Users/me/Code/thing", "abc",
                str(boxed)), encoding="utf-8") as fh:
            assert fh.read() == "current"

    def test_a_tab_with_nothing_said_yet_moves_freely(self, box, sticky,
                                                     tmp_path):
        assert box.carry_history(sticky.CLAUDE, "/p", "abc",
                                 str(tmp_path / "host"),
                                 str(tmp_path / "boxed")) == (True, "")

    def test_a_shell_has_nothing_to_carry(self, box, sticky, tmp_path):
        """It writes nothing down, so there is nothing to lose."""
        carried, why = box.carry_history(sticky.SHELL, "/p", "tab-abc123",
                                        "", str(tmp_path))
        assert carried and not why

    def test_a_conversation_nobody_can_name_stops_the_move(self, box, sticky,
                                                           tmp_path):
        """codex keeps its history in a database that cannot be named from an
        id, and a bare --continue tab has no id at all. Arriving without the
        conversation looks like success and is not."""
        for agent in (sticky.CODEX, sticky.CLAUDE):
            session = "tab-abc123" if agent is sticky.CLAUDE else "some-id"
            carried, why = box.carry_history(agent, "/p", session, "",
                                            str(tmp_path))
            assert not carried, agent.name
            assert "cannot be carried" in why


def wait_for(look, gone: bool = False, tries: int = 40):
    """Poll `look` until it answers, or stops answering. Engines are slow."""
    answer = look()
    for _ in range(tries):
        if bool(answer) is not gone:
            return answer
        time.sleep(0.3)
        answer = look()
    return answer


def engine_ready(cli: str = "docker") -> bool:
    """Whether this engine is here with the image already built in its store.

    Per engine, because the stores are separate: a machine that has built the
    image for docker has not built it for podman, and the podman tests have to
    skip rather than spend four minutes building one inside a test."""
    if not shutil.which(cli):
        return False
    try:
        done = subprocess.run([cli, "image", "ls", "-q",
                               "sticky-agent:latest"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool(done.stdout.strip())


@pytest.mark.integration
@pytest.mark.skipif(not engine_ready("docker"),
                    reason="needs docker and `sticky-chat sandbox --build`")
def test_a_fenced_tab_is_a_tab_like_any_other(tmux, server, run_sticky,
                                              project):
    """The whole point, end to end: tmux runs the container as the pane's
    command, so the pane is a pane, the sidebar is beside it, and the only
    thing that changed is what the agent can reach.

    A shell rather than an agent, because a container with no login in it
    would spend this test on a sign-in screen. What is being tested is the
    pane, and a pane does not know what is drawing into it."""
    before = boxes()
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--sandbox", "docker",
                      "--agent-cmd", "bash --norc -i").strip()
    assert pane, "the tab did not open"
    try:
        tmux("send-keys", "-t", pane, "pwd; ls /Users 2>&1 | head -1", "Enter")
        want = project.rstrip("/")
        for _ in range(40):
            screen = tmux("capture-pane", "-p", "-t", pane).replace("\n", "")
            if want in screen:
                break
            time.sleep(0.3)
        assert want in screen, "the project is not where it says it is"
        home = tmux("show-options", "-pqv", "-t", pane, "@sticky_home").strip()
        assert home and os.path.isdir(home), "the agent's home is on this disk"
        partner = tmux("show-options", "-pqv", "-t", pane,
                       "@sticky_partner").strip()
        assert partner, "and it has a sidebar, like any other tab"
        mine = wait_for(lambda: boxes() - before)
        assert mine, "the tab is a container"
    finally:
        tmux("kill-window", "-t", pane)
    assert not wait_for(lambda: mine & boxes(), gone=True), \
        "and closing the tab takes the container with it"


def boxes(cli: str = "docker") -> set[str]:
    """The sticky containers running right now, in one engine's own store.

    A set, and compared against what was there before, because a machine
    running this suite is a machine with sticky tabs open on it: "none at
    all" is not a thing a test may assert."""
    return set(subprocess.run([cli, "ps", "--filter", "label=sticky-chat",
                               "-q"], capture_output=True,
                              text=True).stdout.split())


@pytest.mark.integration
@pytest.mark.skipif(not engine_ready("docker"),
                    reason="needs docker and `sticky-chat sandbox --build`")
def test_a_boxed_tab_is_granted_a_folder_without_closing(
        tmux, server, run_sticky, project, tmp_path_factory):
    """`sticky-chat grant`, and `C-g G`. The folder is not there, the grant
    is made, and the same pane - same sidebar, a new container - has it,
    read-only. Taking it back takes it out again."""
    data = str(tmp_path_factory.mktemp("granted").resolve())
    with open(os.path.join(data, "seen.txt"), "w") as fh:
        fh.write("from outside\n")

    def shows(keys, *wanted):
        tmux("send-keys", "-t", pane, "clear; " + keys, "Enter")
        screen = ""
        for _ in range(50):
            screen = tmux("capture-pane", "-p", "-t", pane).replace("\n", "")
            if any(word in screen for word in wanted):
                return screen
            time.sleep(0.3)
        return screen

    before = boxes()
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--agent-cmd", "bash --norc -i",
                      "--sandbox", "docker").strip()
    assert pane
    try:
        first = wait_for(lambda: boxes() - before)
        assert first, "the tab is a container"
        partner = tmux("show-options", "-pqv", "-t", pane,
                       "@sticky_partner").strip()
        look = f"cat {data}/seen.txt"
        assert "No such file" in shows(look, "No such file", "from outside")

        run_sticky("grant", data, "--pane", pane)
        second = wait_for(lambda: boxes() - before - first)
        assert second, "restarted, in a container of its own"
        assert "from outside" in shows(look, "from outside", "No such file")
        said = shows(f"touch {data}/new 2>&1", "Read-only", "denied")
        assert "Read-only" in said or "denied" in said, said
        assert not os.path.exists(os.path.join(data, "new"))
        assert tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_partner").strip() == partner, \
            "and the same sidebar beside it"
        assert not wait_for(lambda: first & boxes(), gone=True), \
            "the container it left is gone"

        run_sticky("grant", data, "--revoke", "--pane", pane)
        wait_for(lambda: boxes() - before - first - second)
        assert "No such file" in shows(look, "No such file", "from outside")
    finally:
        tmux("kill-window", "-t", pane)
        run_sticky("grant", data, "--revoke", "--project", project,
                   check=False)


@pytest.mark.integration
@pytest.mark.skipif(not engine_ready("docker"),
                    reason="needs docker and `sticky-chat sandbox --build`")
def test_an_agent_asks_from_inside_and_one_key_answers(
        tmux, server, run_sticky, project, tmp_path_factory):
    """The whole of the semi-automatic route: the script the fence leaves in
    the agent's home, the request it writes, the answer `C-g G` gives, and
    the same pane coming back with the folder in it."""
    data = str(tmp_path_factory.mktemp("asked").resolve())
    with open(os.path.join(data, "seen.txt"), "w") as fh:
        fh.write("from outside\n")

    def shows(keys, *wanted):
        tmux("send-keys", "-t", pane, "clear; " + keys, "Enter")
        screen = ""
        for _ in range(50):
            screen = tmux("capture-pane", "-p", "-t", pane).replace("\n", "")
            if any(word in screen for word in wanted):
                return screen
            time.sleep(0.3)
        return screen

    before = boxes()
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--agent-cmd", "bash --norc -i",
                      "--sandbox", "docker").strip()
    assert pane
    try:
        first = wait_for(lambda: boxes() - before)
        assert first
        home = tmux("show-options", "-pqv", "-t", pane, "@sticky_home").strip()
        said = shows(f"sticky-request {data} --why for the test",
                     "Asked.", "No such file")
        assert "Asked." in said, said
        waiting = wait_for(lambda: os.listdir(
            os.path.join(home, ".sticky-requests"))
            if os.path.isdir(os.path.join(home, ".sticky-requests")) else [])
        assert len(waiting) == 1
        request = os.path.join(home, ".sticky-requests", waiting[0])


        def review():
            """The floating pane the sidebar opened, once it is asking."""
            for row in tmux("list-panes", "-t", pane, "-F",
                            "#{pane_id} #{@sticky_role}").splitlines():
                found, _, role = row.partition(" ")
                if role == "note" and "answer>" in tmux(
                        "capture-pane", "-p", "-t", found):
                    return found
            return ""

        asking = wait_for(review, tries=60)
        assert asking, "the review opened by itself"
        screen = tmux("capture-pane", "-p", "-J", "-t", asking)
        assert data in screen.replace("\n", "") \
            and "restarts this tab" in " ".join(screen.split())
        tmux("send-keys", "-t", asking, "-l", "yes go ahead")
        tmux("send-keys", "-t", asking, "Enter")
        assert wait_for(lambda: "not one of the answers" in tmux(
            "capture-pane", "-p", "-t", asking)), "a sentence is not a yes"
        tmux("send-keys", "-t", asking, "-l", "y")
        tmux("send-keys", "-t", asking, "Enter")
        assert wait_for(lambda: boxes() - before - first), "restarted"
        assert "from outside" in shows(f"cat {data}/seen.txt",
                                       "from outside", "No such file")
        assert not os.path.exists(request), "and it is not asked again"
        # The outcome is typed at the agent once its input box is up. A
        # shell has none, so two rules are drawn to stand in for one.
        tmux("send-keys", "-t", pane,
             "clear; printf '%s\\n> \\n%s\\n' ──────────────── ────────────────",
             "Enter")
        told = wait_for(lambda: "your access changed" in tmux(
            "capture-pane", "-p", "-J", "-t", pane), tries=60)
        assert told, tmux("capture-pane", "-p", "-t", pane)
        assert data in tmux("capture-pane", "-p", "-J", "-t",
                            pane).replace("\n", "")
    finally:
        tmux("kill-window", "-t", pane)
        run_sticky("grant", data, "--revoke", "--project", project,
                   check=False)


@pytest.mark.integration
@pytest.mark.skipif(not engine_ready("docker"),
                    reason="needs docker and `sticky-chat sandbox --build`")
def test_a_running_tab_moves_into_a_box_and_back(tmux, server, run_sticky,
                                                 project):
    """`C-g B` and `C-g b`. The pane is respawned rather than replaced, which
    is what keeps the window, the sidebar and everything hung off the pane
    while what is running inside it changes."""
    before = boxes()
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--agent-cmd", "bash --norc -i").strip()
    assert pane
    try:
        partner = tmux("show-options", "-pqv", "-t", pane,
                       "@sticky_partner").strip()
        run_sticky("refence", "--sandbox", "docker", "--pane", pane)
        for _ in range(40):
            if tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_home").strip():
                break
            time.sleep(0.3)
        home = tmux("show-options", "-pqv", "-t", pane, "@sticky_home").strip()
        assert home and os.path.isdir(home), "it is in a box"
        mine = wait_for(lambda: boxes() - before)
        assert mine, "with a container behind it"
        assert tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_partner").strip() == partner, \
            "and the same sidebar beside it"
        tmux("send-keys", "-t", pane, "ls /Users 2>&1 | head -1", "Enter")
        for _ in range(40):
            screen = tmux("capture-pane", "-p", "-t", pane).replace("\n", "")
            if "No such file" in screen or "cannot access" in screen:
                break
            time.sleep(0.3)
        assert "No such file" in screen or "cannot access" in screen, screen

        run_sticky("refence", "--sandbox", "off", "--pane", pane)
        for _ in range(40):
            if not tmux("show-options", "-pqv", "-t", pane,
                        "@sticky_home").strip():
                break
            time.sleep(0.3)
        assert not tmux("show-options", "-pqv", "-t", pane,
                        "@sticky_home").strip(), "and back out again"
        assert tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_partner").strip() == partner
        # And the container went with it. A docker client killed outright
        # leaves its container running, so unboxing has to ask it to stop.
        assert not wait_for(lambda: mine & boxes(), gone=True), \
            "unboxing left the container behind"
    finally:
        tmux("kill-window", "-t", pane)


@pytest.mark.integration
@pytest.mark.skipif(not engine_ready("docker"),
                    reason="needs docker and `sticky-chat sandbox --build`")
def test_a_tab_can_be_boxed_from_inside_itself(tmux, server, run_sticky,
                                               project, sticky_home):
    """The one move a tab cannot make on its own.

    Restarting the pane kills everything in it, so a `refence` run *in* the
    tab is cut short by its own work: the pane came back in a container while
    the options still said it was on the host - a tab in a box that sticky
    could not tell from one that had never moved, so `C-g b` would not take
    it out again. tmux does it instead, which is what the key binding has
    always done."""
    before = boxes()
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--agent-cmd", "bash --norc -i").strip()
    assert pane
    try:
        inside = (f"STICKY_HOME={sticky_home} {sys.executable} "
                  f"{LAUNCHER} refence --sandbox docker "
                  f"--socket {SOCKET} --pane {pane}")
        tmux("send-keys", "-t", pane, inside, "Enter")
        home = wait_for(lambda: tmux("show-options", "-pqv", "-t", pane,
                                     "@sticky_home").strip())
        assert home, "it moved, and said so"
        assert wait_for(lambda: boxes() - before), "with a container behind it"
        line = tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_agent_cmd").strip()
        assert "STICKY_SANDBOX=docker" in line, \
            "and the line it would be put back from is the fenced one"
    finally:
        tmux("kill-window", "-t", pane)
    assert not wait_for(lambda: (boxes() - before) & boxes(), gone=True)


@pytest.mark.integration
@pytest.mark.skipif(not engine_ready("docker"),
                    reason="needs docker and `sticky-chat sandbox --build`")
def test_a_tab_that_cannot_be_boxed_keeps_running(tmux, server, run_sticky,
                                                  project, tmp_path):
    """Every check happens before anything is killed: an image that is not
    there, or an agent that is not in it, has to leave the tab exactly as it
    was rather than respawn a pane onto a command that dies - which would
    take the window and the sidebar with it.

    The agent here is a script outside the project, so the container cannot
    see it: only the project is mounted."""
    outside = tmp_path / "agent.sh"
    outside.write_text("#!/bin/sh\nexec bash --norc -i\n")
    outside.chmod(0o755)
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--agent-cmd", str(outside)).strip()
    assert pane
    try:
        with pytest.raises(RuntimeError, match="not built"):
            run_sticky("refence", "--sandbox", "docker", "--pane", pane,
                       "--sandbox-image", "sticky-nosuch:latest")
        with pytest.raises(RuntimeError, match="has no"):
            run_sticky("refence", "--sandbox", "docker", "--pane", pane)
        assert tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_home").strip() == "", "it did not move"
        assert tmux("display-message", "-p", "-t", pane,
                    "#{pane_dead}").strip() in ("0", ""), "and it is alive"
        assert tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_partner").strip(), "sidebar still beside it"
    finally:
        tmux("kill-window", "-t", pane)


@pytest.mark.integration
@pytest.mark.skipif(not engine_ready("podman"),
                    reason="needs podman, its machine up, and "
                           "`sticky-chat sandbox --build podman`")
def test_a_podman_tab_runs_as_you_and_writes_files_you_own(
        tmux, server, run_sticky, project):
    """The one thing podman could get wrong that docker cannot.

    Rootless podman has already put us in a user namespace before `run` is
    typed, so a container that is not told to keep our uid runs either as root
    - where Claude Code refuses to skip permission prompts - or as a subuid,
    where every file the agent writes into the bind-mounted project comes back
    owned by 100500 and cannot be edited afterwards. Both of those are quiet
    failures: the tab opens, the agent draws, and the damage is found later.
    So this asks the pane, from inside the container, who it is and what it
    left behind.

    A shell rather than an agent, because a container with no login in it
    would spend this test on a sign-in screen."""
    before = boxes("podman")
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--sandbox", "podman",
                      "--agent-cmd", "bash --norc -i").strip()
    assert pane, "the tab did not open"
    try:
        tmux("send-keys", "-t", pane,
             "echo WHO=$(id -u):$(id -g); touch written-inside; "
             "ls /Users 2>&1 | head -1; echo DONE", "Enter")
        for _ in range(60):
            screen = tmux("capture-pane", "-p", "-t", pane)
            if "\nDONE" in screen:
                break
            time.sleep(0.3)
        assert "\nDONE" in screen, screen
        assert f"WHO={os.getuid()}:{os.getgid()}" in screen, \
            f"the container is not running as you:\n{screen}"
        assert "WHO=0:0" not in screen, \
            "the agent is root in there, and will not skip permission prompts"
        assert ("No such file" in screen or "cannot access" in screen), \
            f"the rest of your disk is visible from in there:\n{screen}"
        wrote = os.path.join(project, "written-inside")
        assert os.path.exists(wrote), "the project is not writable from inside"
        assert os.stat(wrote).st_uid == os.getuid(), \
            "it wrote a file you do not own"
        home = tmux("show-options", "-pqv", "-t", pane, "@sticky_home").strip()
        assert home and os.path.isdir(home), "the agent's home is on this disk"
        assert tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_partner").strip(), "and it has a sidebar"
        mine = wait_for(lambda: boxes("podman") - before)
        assert mine, "the tab is a podman container"
    finally:
        tmux("kill-window", "-t", pane)
    assert not wait_for(lambda: mine & boxes("podman"), gone=True), \
        "and closing the tab takes the container with it"


@pytest.mark.integration
@pytest.mark.skipif(not engine_ready("podman"),
                    reason="needs podman, its machine up, and "
                           "`sticky-chat sandbox --build podman`")
def test_a_running_tab_moves_into_a_podman_box_and_back(tmux, server,
                                                        run_sticky, project):
    """`C-g B`'s work, done to podman. The pane is respawned rather than
    replaced, and a `podman run` client asked to stop has to forward that to
    its container the way a docker client does - or unboxing would leave a
    container running with nothing attached to it."""
    before = boxes("podman")
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--sandbox", "off",
                      "--agent-cmd", "bash --norc -i").strip()
    assert pane
    try:
        partner = tmux("show-options", "-pqv", "-t", pane,
                       "@sticky_partner").strip()
        run_sticky("refence", "--sandbox", "podman", "--pane", pane)
        home = wait_for(lambda: tmux("show-options", "-pqv", "-t", pane,
                                     "@sticky_home").strip())
        assert home and os.path.isdir(home), "it is in a box"
        line = tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_agent_cmd").strip()
        assert "STICKY_SANDBOX=podman" in line, \
            "and the line it would be put back from says which box"
        mine = wait_for(lambda: boxes("podman") - before)
        assert mine, "with a podman container behind it"
        assert tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_partner").strip() == partner, \
            "and the same sidebar beside it"

        run_sticky("refence", "--sandbox", "off", "--pane", pane)
        for _ in range(60):
            if not tmux("show-options", "-pqv", "-t", pane,
                        "@sticky_home").strip():
                break
            time.sleep(0.3)
        assert not tmux("show-options", "-pqv", "-t", pane,
                        "@sticky_home").strip(), "and back out again"
        assert not wait_for(lambda: mine & boxes("podman"), gone=True), \
            "unboxing left the container behind"
    finally:
        tmux("kill-window", "-t", pane)


@pytest.fixture
def at_home(monkeypatch):
    """A home to hide, and a state directory inside it.

    Both pinned, because the namespace fence puts our home on top of yours
    and the interesting thing about the pair is that the source is under the
    target - which is true on a real machine and would not be true of a
    tmp_path. Nothing is written either side of it: these are strings on a
    command line."""
    monkeypatch.setenv("HOME", "/home/me")
    monkeypatch.setattr("sticky_chat.sandbox.STATE_HOME", "/home/me/.sticky")
    return "/home/me"


def namespaced(box, sticky, command="claude --dangerously-skip-permissions",
               project="/home/me/Code/thing"):
    return box.bwrap_command(command, project, sticky.CLAUDE)


def binds(words, flag="--bind"):
    """Every (source, target) the line binds with `flag`."""
    return [(words[i + 1], words[i + 2])
            for i, word in enumerate(words[:-2]) if word == flag]


class TestWhatTheNamespaceFenceCanReach:
    """Untested in the only sense that matters - no kernel has ever been
    handed one of these lines - so what can be checked is checked: which
    paths are on it, which way round, and read-only or not."""

    def test_the_project_is_bound_writable_at_its_own_path(self, box, sticky,
                                                           at_home):
        """Not at /workspace, and not read-only: the same reasoning as the
        container, and the agent has to be able to write the code."""
        words = shlex.split(namespaced(box, sticky))
        here = "/home/me/Code/thing"
        assert (here, here) in binds(words)
        assert (here, here) not in binds(words, "--ro-bind")
        assert words[words.index("--chdir") + 1] == here

    def test_the_system_is_bound_read_only(self, box, sticky, at_home):
        """The point of this fence is the host's own toolchain, so /usr is in
        there - and the cost of that is that /usr is in there, which is why
        every one of them is read-only."""
        words = shlex.split(namespaced(box, sticky))
        every = binds(words, "--ro-bind") + binds(words, "--ro-bind-try")
        for path in box.MUST_BIND:
            assert (path, path) in binds(words, "--ro-bind"), path
        for path in box.MAY_BIND:
            # `-try`, because which of these a distribution has is its own
            # business and a bind of something absent is a fence that will
            # not start.
            assert (path, path) in binds(words, "--ro-bind-try"), path
        writable = [target for _, target in binds(words)]
        assert not [t for t in writable if any(t == p for p, _ in every)]

    def test_your_home_is_covered_by_one_of_ours(self, box, sticky, at_home):
        """The whole fence in one line: your home's own path, with a
        directory of ours on top of it, and HOME pointing at it so the two
        answers to "where is ~" agree."""
        words = shlex.split(namespaced(box, sticky))
        assert (box.agent_home("claude"), "/home/me") in binds(words)
        assert words[words.index("--setenv") + 1:
                     words.index("--setenv") + 3] == ["HOME", "/home/me"]
        assert "/home/me/.ssh" not in words
        assert box.home_of(namespaced(box, sticky)) == box.agent_home("claude")

    def test_the_home_goes_on_before_the_project(self, box, sticky, at_home):
        """The bug this order is the fix for: projects live under your home,
        and a home bound after the project hides it. Nothing about the line
        says so once the words are in the wrong order, so it is said here."""
        words = shlex.split(namespaced(box, sticky))
        order = [target for _, target in binds(words)]
        assert order.index("/home/me") < order.index("/home/me/Code/thing")

    def test_the_home_we_bind_lives_inside_the_home_it_covers(self, box,
                                                              sticky,
                                                              at_home):
        """Which sounds circular and is not: bwrap resolves a bind's source
        against the host's root, which it has pivoted aside, so covering a
        path cannot hide what lives under it. Worth pinning, because the day
        somebody "fixes" this by moving the sandbox directory is the day the
        reason for the order above is lost too."""
        assert box.agent_home("claude").startswith(at_home + "/")

    def test_a_machine_with_no_home_gets_the_container_s(self, box, sticky,
                                                         monkeypatch):
        """Nothing to hide, so there is nothing to hide it behind: the agent
        gets ours at the fixed path the container uses. It still parses,
        because the target is read off the line rather than assumed."""
        monkeypatch.delenv("HOME", raising=False)
        monkeypatch.setattr(box.os.path, "expanduser", lambda path: path)
        line = namespaced(box, sticky)
        assert box.real_home() == box.CONTAINER_HOME
        assert (box.agent_home("claude"), box.CONTAINER_HOME) \
            in binds(shlex.split(line))
        assert box.home_of(line) == box.agent_home("claude")

    def test_the_network_is_shared_and_nothing_else_is(self, box, sticky,
                                                       at_home):
        """`--unshare-all` and then the network back, because the agent's
        whole job is a conversation with an API. And `--die-with-parent`,
        which is what closing the tab has instead of a drain."""
        words = shlex.split(namespaced(box, sticky))
        assert words.index("--unshare-all") < words.index("--share-net")
        assert "--die-with-parent" in words

    def test_there_is_no_new_session(self, box, sticky, at_home):
        """setsid would leave the pane's session, and with it the pty's
        foreground process group: Ctrl-C would stop reaching the agent,
        which is the one key an agent tab cannot do without. What
        `--new-session` guards against needs a terminal shared with a
        process outside the fence, and this pane has none."""
        assert "--new-session" not in shlex.split(namespaced(box, sticky))

    def test_the_hosts_tmp_and_processes_are_not_in_there(self, box, sticky,
                                                          at_home):
        """A /tmp of its own is also how the tmux server's socket stops
        being something the agent can find and talk to."""
        words = shlex.split(namespaced(box, sticky))
        assert words[words.index("--tmpfs") + 1] == "/tmp"
        assert words[words.index("--proc") + 1] == "/proc"
        assert words[words.index("--dev") + 1] == "/dev"

    def test_a_secret_is_not_named_because_it_does_not_have_to_be(
            self, box, sticky, at_home, monkeypatch):
        """The other way round from docker, which names each variable it
        lets through: a namespace inherits the environment whole, so the key
        arrives without being written onto a line that gets stored. The one
        that is taken away is the agent socket, which is not in there."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
        line = namespaced(box, sticky)
        assert "sk-secret" not in line and "ANTHROPIC_API_KEY" not in line
        words = shlex.split(line)
        assert words[words.index("--unsetenv") + 1] == "SSH_AUTH_SOCK"

    def test_your_own_arguments_come_last(self, box, sticky, at_home):
        """So that an argument of yours can widen what we decided - which is
        how a toolchain that is not under /usr gets in."""
        line = box.bwrap_command("claude", "/p", sticky.CLAUDE,
                                 ["--ro-bind-try", "/nix", "/nix"])
        words = shlex.split(line)
        assert words[words.index("/nix") - 1] == "--ro-bind-try"
        assert words.index("--chdir") < words.index("/nix")
        assert box.inner_command(line) == "claude"

    def test_no_image_is_named_anywhere_on_it(self, box, sticky, at_home):
        """There is nothing to build, which is most of the reason this fence
        exists: the compilers in there are the ones you already have."""
        assert box.DEFAULT_IMAGE not in namespaced(box, sticky)
        assert not box.BWRAP.uses_image


class TestTakingTheNamespaceOffAgain:

    def test_a_namespaced_line_reads_back(self, box, sticky, at_home):
        line = namespaced(box, sticky)
        assert box.inner_command(line) == \
            "claude --dangerously-skip-permissions"
        assert box.fenced_by(line) == "bwrap"
        assert box.home_of(line) == box.agent_home("claude")

    def test_the_marker_is_the_last_word_of_the_fence(self, box, sticky,
                                                      at_home):
        """Where docker has an image after it. bwrap ends its own arguments
        with `--` and the marker is the `env NAME=value` that follows, which
        is the whole reason `Fence.follows` exists."""
        fence, inside = box.split_command(namespaced(box, sticky))
        assert shlex.split(fence)[-3:] == ["--", "/usr/bin/env",
                                           "STICKY_SANDBOX=bwrap"]
        assert inside == "claude --dangerously-skip-permissions"
        assert box.BWRAP.follows == 0 and box.DOCKER.follows == 1

    def test_a_conversation_id_lands_on_the_agent(self, box, sticky, at_home):
        """The failure this whole split exists to stop, now with a second
        shape of fence in front of it: an id put first, where codex takes
        its subcommand, must land on the agent and not on bwrap."""
        for agent in (sticky.CLAUDE, sticky.CODEX):
            line = box.bwrap_command(agent.command, "/p", agent)
            named = sticky.with_words(line, ["--session-id", "abc"], agent)
            assert box.inner_command(named).startswith(
                agent.command.split()[0])
            assert "--session-id abc" in box.inner_command(named)
            assert "--session-id" not in box.split_command(named)[0]
            assert box.fenced_by(named) == "bwrap"

    def test_asking_what_it_names_asks_the_agents_half(self, box, sticky,
                                                       at_home):
        line = box.bwrap_command("claude --session-id abc", "/p",
                                 sticky.CLAUDE)
        assert sticky.session_named(line, sticky.CLAUDE) == "abc"
        assert sticky.names_a_session(line, sticky.CLAUDE)
        dropped = sticky.without_session(line, sticky.CLAUDE)
        assert box.fenced_by(dropped) == "bwrap", "still fenced"
        assert box.inner_command(dropped) == "claude"
        assert box.home_of(dropped) == box.agent_home("claude")

    def test_one_fence_can_be_swapped_for_another(self, box, sticky, at_home):
        """All three ways round, because `C-g B` and the prompt both do it
        to a line that already has a fence on it."""
        here = "/home/me/Code/thing"
        boxed = box.container_command("claude", here, sticky.CLAUDE)
        namely = box.bwrap_command("claude", here, sticky.CLAUDE)
        assert box.refence(boxed, box.BWRAP, here, sticky.CLAUDE) == namely
        assert box.refence(namely, box.DOCKER, here, sticky.CLAUDE) == boxed
        assert box.refence(namely, box.OFF, here, sticky.CLAUDE) == "claude"
        assert box.refence(namely, box.BWRAP, here, sticky.CLAUDE) == namely

    def test_a_namespaced_tab_comes_back_namespaced(self, box, sticky,
                                                    at_home):
        line = box.bwrap_command("claude", "/p", sticky.CLAUDE)
        back = sticky.resume_command({"command": line, "agent": "claude",
                                      "session": "1234",
                                      "agent_session": ""})
        assert box.fenced_by(back) == "bwrap"
        assert box.inner_command(back) == "claude --resume 1234"
        assert box.home_of(back) == box.agent_home("claude")

    def test_a_marker_we_do_not_recognise_still_splits(self, box):
        """A line written by a version with a fence this one has never heard
        of. Read as the only fence that ever carried a marker was - one word
        after it, an image - because a line split in the wrong place is a
        line an id lands in the middle of."""
        line = ("runner run -e STICKY_SANDBOX=nosuchfence some:image "
                "claude --resume abc")
        assert box.inner_command(line) == "claude --resume abc"
        assert box.fenced_by(line) == "nosuchfence"

    def test_the_docker_line_is_word_for_word_what_it_was(self, box, sticky,
                                                          monkeypatch):
        """The generalisation that let a second fence in went through
        `split_command`, `home_of` and `refence`, which are the three things
        the first fence is made of. So the first fence's line is pinned
        whole: not a word moved, and one added since on purpose - the
        pane's id, which is how `C-g j` finds the container again."""
        monkeypatch.setattr(box, "relabel", lambda: "")
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                     "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        assert box.container_command("claude -c", "/Users/me/Code/thing",
                                  sticky.CLAUDE) == (
            "docker run --rm -it --init --label sticky-chat=agent "
            "-v /Users/me/Code/thing:/Users/me/Code/thing "
            "-w /Users/me/Code/thing "
            f"-v {box.agent_home('claude')}:/home/agent "
            "-e HOME=/home/agent "
            f"--user {os.getuid()}:{os.getgid()} "
            "-e TERM -e COLORTERM -e LANG -e LC_ALL -e TMUX_PANE "
            "-e CLAUDE_CODE_TMUX_SESSION -e CLAUDE_CODE_TMUX_PREFIX "
            "-e STICKY_SANDBOX=docker sticky-agent:latest claude -c")

    def test_the_namespace_line_is_word_for_word_this(self, box, sticky,
                                                      at_home):
        """The same pinning for the fence nobody has run, which is the only
        record of what was intended: if a flag here is wrong, this is where
        the correction gets made and seen."""
        assert namespaced(box, sticky, "claude -c") == (
            "bwrap --unshare-all --share-net --die-with-parent "
            "--ro-bind /usr /usr --ro-bind /etc /etc "
            "--ro-bind-try /bin /bin --ro-bind-try /sbin /sbin "
            "--ro-bind-try /lib /lib --ro-bind-try /lib32 /lib32 "
            "--ro-bind-try /lib64 /lib64 --ro-bind-try /opt /opt "
            "--ro-bind-try /sys /sys "
            "--ro-bind-try /run/systemd/resolve /run/systemd/resolve "
            "--ro-bind-try /run/resolvconf /run/resolvconf "
            "--ro-bind-try /run/NetworkManager /run/NetworkManager "
            "--proc /proc --dev /dev --tmpfs /tmp "
            "--bind /home/me/.sticky/sandbox/claude /home/me "
            "--setenv HOME /home/me "
            "--setenv DISABLE_AUTOUPDATER 1 --unsetenv SSH_AUTH_SOCK "
            "--bind /home/me/Code/thing /home/me/Code/thing "
            "--chdir /home/me/Code/thing "
            "-- /usr/bin/env STICKY_SANDBOX=bwrap claude -c")


class TestWhetherTheNamespaceFenceCanBeHad:

    def test_a_mac_is_told_what_it_is_rather_than_what_is_missing(
            self, box, monkeypatch):
        """Saying "bwrap is not installed" here would send somebody looking
        for a package that does not exist. It is a Linux fence, and saying
        that is the difference between a sentence and ten minutes."""
        monkeypatch.setattr(box.sys, "platform", "darwin")
        why = box.unavailable(box.BWRAP)
        assert "Linux" in why and "not installed" not in why

    def test_on_linux_it_asks_the_kernel_and_says_what_it_said(
            self, box, monkeypatch):
        """There is no one setting to read - Debian had a sysctl, Ubuntu has
        an AppArmor profile, a setuid bwrap needs neither - so it runs the
        thing, and what comes back is bwrap's own first line."""
        monkeypatch.setattr(box, "_NAMESPACES", [])
        monkeypatch.setattr(box.sys, "platform", "linux")
        monkeypatch.setattr(box.shutil, "which", lambda name: "/usr/bin/bwrap")
        calls = []

        class Done:
            returncode = 1
            stdout = ""
            stderr = "bwrap: No permissions to creating new namespace\n"

        def fake(command, **kw):
            calls.append(command)
            return Done()

        monkeypatch.setattr(box.subprocess, "run", fake)
        assert box.unavailable(box.BWRAP) == \
            "bwrap: No permissions to creating new namespace"
        assert box.unavailable(box.BWRAP), "and it is still refused"
        assert len(calls) == 1, "asked once and kept: a prompt waits on this"
        assert calls[0][0] == "bwrap" and "--unshare-all" in calls[0]

    def test_a_willing_kernel_is_also_remembered(self, box, monkeypatch):
        monkeypatch.setattr(box, "_NAMESPACES", [])
        monkeypatch.setattr(box.sys, "platform", "linux")
        monkeypatch.setattr(box.shutil, "which", lambda name: "/usr/bin/bwrap")
        calls = []

        class Done:
            returncode = 0
            stdout = ""
            stderr = ""

        monkeypatch.setattr(box.subprocess, "run",
                            lambda command, **kw: calls.append(1) or Done())
        assert box.unavailable(box.BWRAP) == ""
        assert box.unavailable(box.BWRAP) == ""
        assert len(calls) == 1

    def test_a_linux_with_neither_offers_neither(self, box, monkeypatch):
        """And the suggestion falls all the way through to no fence rather
        than to one that would take the tab with it."""
        monkeypatch.setattr(box.sys, "platform", "linux")
        monkeypatch.setattr(box.shutil, "which", lambda name: None)
        why = box.unavailable(box.BWRAP)
        assert why == "bwrap is not installed (the package is called " \
                      "bubblewrap)", "the program and the package differ"
        assert box.suggested_fence() == "off"
        assert box.default_fence() == "off"

    def test_the_container_is_preferred_where_there_is_a_choice(
            self, box, monkeypatch):
        """It fences more: a namespace shares the host's /usr, its kernel and
        its uid, and a container shares only the last two."""
        monkeypatch.setattr(box, "unavailable", lambda fence: "")
        assert box.suggested_fence() == "podman"

    def test_a_fence_nobody_has_run_is_never_the_default(self, box,
                                                         monkeypatch):
        """Offered by the prompt, chosen by hand, and remembered after that.
        A default that breaks the first tab somebody opens after an upgrade
        is worse than no default at all - and the whole of the fix is
        `tested=True`, the day a tab has been through it."""
        monkeypatch.setattr(box, "unavailable",
                            lambda fence: "" if fence is box.BWRAP else "no")
        assert not box.BWRAP.tested
        assert box.suggested_fence() == "off"
        box.remember("bwrap")
        assert box.default_fence() == "bwrap", "once you have said so"

    def test_the_help_says_which_one_is_unproven(self, box):
        """The way `agent_choices` says it of a profile nobody has run."""
        assert "bwrap (untested)" in box.fence_choices()
        assert "docker (untested)" not in box.fence_choices()

    def test_every_fence_is_offered_with_its_own_reason(self, box):
        """What the third line of the new-tab prompt is built from: one row
        per fence, its blurb, and why it cannot be used here."""
        assert [fence.name for fence in box.FENCES] == ["off", "docker",
                                                        "podman", "bwrap"]
        assert box.fence_named("bwrap") is box.BWRAP
        assert "bwrap" in box.fence_choices()
        assert box.unavailable(box.OFF) == ""


class TestWhetherTheAgentIsInThere:
    """The namespace fence runs the host's own binary, so "is the agent in
    there" is a question about paths - and the answer is no more often than
    it looks, because an agent installed by npm or by Claude's own installer
    lives under the home this fence replaces."""

    def test_a_program_under_usr_is_in_there(self, box):
        assert box.unreachable(box.BWRAP, "/usr/local/bin/claude", "/p") == ""

    def test_a_program_under_your_home_is_not(self, box, at_home):
        why = box.unreachable(box.BWRAP, "/home/me/.local/bin/claude", "/p")
        assert why and "would not be there" in why
        assert "the home bwrap replaces" in why, "which is why, precisely"
        assert "sticky-chat grant /home/me/.local/bin" in why, \
            "and it says how to let it in"

    def test_a_program_in_the_project_is_in_there(self, box, tmp_path):
        """A repository's own `./bin/agent` is bound writable with the rest
        of the project, so it is as much in there as /usr is."""
        agent = tmp_path / "bin" / "agent"
        agent.parent.mkdir()
        agent.write_text("#!/bin/sh\n")
        assert box.unreachable(box.BWRAP, str(agent), str(tmp_path)) == ""

    def test_an_argument_of_yours_lets_it_in(self, box, at_home):
        """`--sandbox-arg --ro-bind` is exactly how a toolchain outside
        these roots gets in, so a path you bound counts as an answer."""
        program = "/home/me/.local/bin/claude"
        assert box.unreachable(box.BWRAP, program, "/p",
                               ["--ro-bind", "/home/me/.local",
                                "/home/me/.local"]) == ""

    def test_a_program_in_none_of_the_roots_is_not_in_there(self, box,
                                                            at_home):
        """A toolchain in /srv or /nix is not refused because it is odd but
        because nothing binds it, and the message says which of the two
        things went wrong - that being the difference between reading it and
        reading it twice."""
        why = box.unreachable(box.BWRAP, "/srv/tools/agent", "/p")
        assert "none of the directories" in why
        assert "sticky-chat grant /srv/tools" in why

    def test_a_program_nobody_has_gets_no_opinion(self, box):
        """A tab that would not have started unfenced either is not the
        fence's failure to report."""
        assert box.unreachable(box.BWRAP, "no-such-program-anywhere",
                               "/p") == ""

    def test_the_fence_that_has_an_image_answers_elsewhere(self, box, sticky):
        """`runs_in_image` starts a container to find out, which is a second
        and a key you pressed on purpose - not a thing to do on every tab."""
        assert box.unreachable(box.DOCKER, "/home/me/bin/claude", "/p") == ""
        assert box.unreachable(box.OFF, "/home/me/bin/claude", "/p") == ""

    def test_it_asks_of_the_agents_half_of_a_fenced_line(self, box, sticky,
                                                         at_home):
        """Because that is what it is handed: `cmd_refence` asks about a tab
        that is already behind one fence and about to be behind another."""
        line = box.container_command("/home/me/.local/bin/claude", "/p",
                                  sticky.CLAUDE)
        assert box.unreachable(box.BWRAP, line, "/p")


class TestWhichFenceANamespacedTabGets:

    def args(self, **fields):
        return argparse.Namespace(**{"sandbox": "", "agent_cmd": None,
                                     "sandbox_image": "", "sandbox_arg": [],
                                     **fields})

    def test_nothing_is_built_for_a_fence_that_has_no_image(self, sticky, box,
                                                            monkeypatch):
        """A first tab that went away for three minutes to build an image it
        would never run would be hard to forgive."""
        def never(*args, **fields):
            raise AssertionError("a namespace has no image to build")

        monkeypatch.setattr(sticky.commands, "build_when_ready", never)
        monkeypatch.setattr(sticky.commands, "unavailable", lambda fence: "")
        got = sticky.fence_tab("/bin/sh", "/p", sticky.CLAUDE,
                               self.args(sandbox="bwrap"))
        assert box.fenced_by(got) == "bwrap"
        assert box.inner_command(got) == "/bin/sh"

    def test_an_agent_outside_the_fence_stops_a_tab_that_asked_for_it(
            self, sticky, monkeypatch):
        """Rather than opening a pane on a command that is not there, which
        dies and takes the window and the sidebar with it."""
        monkeypatch.setattr(sticky.commands, "unavailable", lambda fence: "")
        with pytest.raises(SystemExit):
            sticky.fence_tab("/home/me/.local/bin/claude", "/p", sticky.CLAUDE,
                             self.args(sandbox="bwrap"))

    def test_an_agent_outside_the_fence_makes_a_default_step_aside(
            self, sticky, monkeypatch, capsys):
        """The same rule the missing daemon gets: a preference may not stop a
        tab from opening."""
        monkeypatch.setattr(sticky.commands, "default_fence", lambda: "bwrap")
        monkeypatch.setattr(sticky.commands, "unavailable", lambda fence: "")
        got = sticky.fence_tab("/home/me/.local/bin/claude", "/p",
                               sticky.CLAUDE, self.args())
        assert got == "/home/me/.local/bin/claude"
        assert "bwrap sandbox" in capsys.readouterr().err


def bwrap_ready() -> bool:
    """Whether this machine can run the namespace fence at all.

    Which no machine this was written on could, so everything below is the
    part of the feature nobody has seen work. It is here so that the first
    Linux box to run the suite is the thing that finds out, rather than a
    tab somebody was trying to work in.
    """
    if sys.platform != "linux" or not shutil.which("bwrap"):
        return False
    try:
        done = subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--unshare-all", "--share-net",
             "--die-with-parent", "true"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def namespaces() -> set[str]:
    """The sticky namespace fences running right now, by pid.

    A set, compared against what was there before, for the same reason
    `boxes` is one: a machine running this suite is a machine with tabs open
    on it.
    """
    done = subprocess.run(["pgrep", "-f", "STICKY_SANDBOX=bwrap"],
                          capture_output=True, text=True)
    return set(done.stdout.split())


@pytest.mark.integration
@pytest.mark.skipif(not bwrap_ready(),
                    reason="needs Linux and bubblewrap")
def test_a_namespaced_tab_is_a_tab_like_any_other(tmux, server, run_sticky,
                                                  project):
    """The whole point, end to end, for the fence that has never run: tmux
    starts bwrap as the pane's command, so the pane is a pane and the sidebar
    is beside it, and what changed is only what the agent can reach.

    A shell rather than an agent, because what is being tested is the pane
    and a pane does not know what is drawing into it. Three things are asked
    of it: the project is where it says it is, $HOME is the directory sticky
    made and not the one you live in - proved by a file put there from out
    here, which is also the proof that the transcript would be readable from
    out here - and the fence goes when the tab does.
    """
    before = namespaces()
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--sandbox", "bwrap",
                      "--agent-cmd", "bash --norc -i").strip()
    assert pane, "the tab did not open"
    try:
        home = ""
        for _ in range(40):
            home = tmux("show-options", "-pqv", "-t", pane,
                        "@sticky_home").strip()
            if home:
                break
            time.sleep(0.3)
        assert home and os.path.isdir(home), "the agent's home is on this disk"
        with open(os.path.join(home, "sentinel"), "w", encoding="utf-8") as fh:
            fh.write("ours\n")
        tmux("send-keys", "-t", pane,
             "pwd; cat $HOME/sentinel; ls $HOME/.ssh 2>&1 | tail -1", "Enter")
        want = project.rstrip("/")
        screen = ""
        for _ in range(40):
            screen = tmux("capture-pane", "-p", "-t", pane).replace("\n", "")
            if "ours" in screen:
                break
            time.sleep(0.3)
        assert want in screen, "the project is not where it says it is"
        assert "ours" in screen, "$HOME is not the directory sticky made"
        partner = tmux("show-options", "-pqv", "-t", pane,
                       "@sticky_partner").strip()
        assert partner, "and it has a sidebar, like any other tab"
        mine = wait_for(lambda: namespaces() - before)
        assert mine, "the tab is a namespace"
    finally:
        tmux("kill-window", "-t", pane)
    # `--die-with-parent`, which is what this fence has instead of a drain and
    # a forwarded signal.
    assert not wait_for(lambda: mine & namespaces(), gone=True), \
        "closing the tab left the fence running"


@pytest.mark.integration
@pytest.mark.skipif(not bwrap_ready(),
                    reason="needs Linux and bubblewrap")
def test_a_running_tab_moves_into_a_namespace_and_back(tmux, server,
                                                       run_sticky, project):
    """`C-g B` and `C-g b` again, for the other fence. The pane is respawned
    rather than replaced, so the window, the sidebar and everything hung off
    the pane stay while what is running inside changes."""
    before = namespaces()
    pane = run_sticky("start", project, "--detach", "--agent", "shell",
                      "--agent-cmd", "bash --norc -i").strip()
    assert pane
    try:
        partner = tmux("show-options", "-pqv", "-t", pane,
                       "@sticky_partner").strip()
        run_sticky("refence", "--sandbox", "bwrap", "--pane", pane)
        home = wait_for(lambda: tmux("show-options", "-pqv", "-t", pane,
                                     "@sticky_home").strip())
        assert home and os.path.isdir(home), "it is in a namespace"
        mine = wait_for(lambda: namespaces() - before)
        assert mine, "with a bwrap behind it"
        assert tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_partner").strip() == partner, \
            "and the same sidebar beside it"
        line = tmux("show-options", "-pqv", "-t", pane,
                    "@sticky_agent_cmd").strip()
        assert "STICKY_SANDBOX=bwrap" in line, \
            "and the line it would be put back from is the fenced one"

        run_sticky("refence", "--sandbox", "off", "--pane", pane)
        for _ in range(40):
            if not tmux("show-options", "-pqv", "-t", pane,
                        "@sticky_home").strip():
                break
            time.sleep(0.3)
        assert not tmux("show-options", "-pqv", "-t", pane,
                        "@sticky_home").strip(), "and back out again"
        assert not wait_for(lambda: mine & namespaces(), gone=True), \
            "unfencing left the old one running"
    finally:
        tmux("kill-window", "-t", pane)


class TestWhatAProjectHasBeenGranted:
    """A fence holds the project and nothing else; the list is how one more
    folder gets in, and it belongs to the project rather than to a tab."""

    def test_a_grant_is_read_only_until_it_is_said_otherwise(self, box,
                                                             tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        assert box.grant("/p", str(data)) == ""
        assert box.granted("/p") == [(str(data), False)]
        assert box.grant("/p", str(data), write=True) == ""
        assert box.granted("/p") == [(str(data), True)], \
            "one row per path: saying it again changes it"
        assert box.granted("/q") == [], "and it is this project's alone"

    def test_what_is_not_there_and_the_whole_disk_are_refused(self, box,
                                                              tmp_path):
        assert "no such path" in box.grant("/p", str(tmp_path / "nope"))
        assert "whole disk" in box.grant("/p", "/")
        assert box.granted("/p") == []

    def test_a_grant_can_be_taken_back(self, box, tmp_path):
        box.grant("/p", str(tmp_path))
        assert box.revoke("/p", str(tmp_path)) is True
        assert box.revoke("/p", str(tmp_path)) is False
        assert box.granted("/p") == []

    def test_each_fence_is_told_in_its_own_words(self, box, tmp_path,
                                                 monkeypatch):
        """The same path at the same path, and read-only is the fence's own
        spelling of it."""
        monkeypatch.setattr(box, "relabel", lambda: "")
        ro, rw = str(tmp_path / "ro"), str(tmp_path / "rw")
        os.mkdir(ro), os.mkdir(rw)
        held = [(ro, False), (rw, True), (str(tmp_path / "gone"), False)]
        assert box.grant_args(box.DOCKER, held) == \
            ["-v", f"{ro}:{ro}:ro", "-v", f"{rw}:{rw}"]
        assert box.grant_args(box.PODMAN, held) == \
            box.grant_args(box.DOCKER, held)
        assert box.grant_args(box.BWRAP, held) == \
            ["--ro-bind", ro, ro, "--bind", rw, rw]

    def test_a_labelled_machine_labels_a_grant_too(self, box, tmp_path,
                                                   monkeypatch):
        monkeypatch.setattr(box, "relabel", lambda: ":z")
        ro = os.path.join(os.path.realpath(tmp_path), "ro")
        rw = os.path.join(os.path.realpath(tmp_path), "rw")
        os.mkdir(ro), os.mkdir(rw)
        assert box.grant_args(box.PODMAN, [(ro, False), (rw, True)]) == \
            ["-v", f"{ro}:{ro}:ro,z", "-v", f"{rw}:{rw}:z"]

    def test_every_line_composed_for_the_project_carries_them(
            self, box, sticky, tmp_path, monkeypatch):
        """Opened, moved or restarted: `refence` is where they go on, so no
        caller has to remember - and the line still reads back."""
        monkeypatch.setattr(box, "relabel", lambda: "")
        data = str(tmp_path / "data")
        os.mkdir(data)
        box.grant("/p", data)
        for fence in (box.DOCKER, box.PODMAN, box.BWRAP):
            line = box.refence("claude --resume abc", fence, "/p",
                               sticky.CLAUDE)
            words = shlex.split(line)
            assert f"{data}:{data}:ro" in words or any(
                words[at:at + 3] == ["--ro-bind", data, data]
                for at in range(words.index("--chdir"), len(words)))
            assert box.fenced_by(line) == fence.name
            assert box.inner_command(line) == "claude --resume abc"
        assert data not in box.refence("claude", box.DOCKER, "/q",
                                       sticky.CLAUDE)
        assert box.refence("claude", box.OFF, "/p", sticky.CLAUDE) == "claude"

    def test_a_granted_folder_is_somewhere_the_agent_can_be(self, box,
                                                            tmp_path,
                                                            monkeypatch):
        """bwrap replaces your home, and an agent installed under it is not
        in there - until its folder is granted."""
        home = tmp_path / "home"
        tools = home / ".local" / "bin"
        tools.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        program = str(tools / "claude")
        assert box.unreachable(box.BWRAP, program, "/p")
        box.grant("/p", str(tools))
        assert box.unreachable(box.BWRAP, program, "/p") == ""


class TestWhetherAFenceWorksHere:

    def test_a_refused_namespace_is_traced_to_the_setting_behind_it(
            self, box, monkeypatch):
        """bwrap says "setting up uid map: Permission denied"; what is worth
        adding is which switch on this machine said so, and whose it is."""
        monkeypatch.setattr(box.sys, "platform", "linux")
        on = {"/proc/sys/kernel/apparmor_restrict_unprivileged_userns": "1"}
        monkeypatch.setattr(box, "setting_of", lambda path: on.get(path, ""))
        said = box.what_to_do(box.BWRAP, "bwrap: setting up uid map: "
                                         "Permission denied")
        assert "AppArmor" in said and "administrator" in said
        assert box.what_to_do(box.BWRAP, "") == ""
        assert box.what_to_do(box.DOCKER, "docker is not installed") == ""
        on.clear()
        on["/proc/sys/user/max_user_namespaces"] = "0"
        assert "max_user_namespaces" in box.what_to_do(box.BWRAP, "refused")

    def test_trying_it_runs_a_tabs_own_line_without_the_terminal(
            self, box, sticky, monkeypatch):
        """The check that counts: the fence is started for real, and what it
        wrote into the project has to come back yours."""
        seen = {}

        class Done:
            returncode, stdout, stderr = 0, "0\n", "WARN[0000] slow\n"

        def run(words, **kwargs):
            seen["words"] = words
            project = words[words.index("-w") + 1]
            open(os.path.join(project, "sticky-try"), "w").close()
            return Done()

        monkeypatch.setattr(box.subprocess, "run", run)
        assert box.try_out(box.PODMAN, sticky.CLAUDE) == ""
        assert "-it" not in seen["words"] and "-i" in seen["words"]
        assert seen["words"][0] == "podman"
        assert not [name for name in os.listdir(box.sandbox_dir())
                    if name.startswith("try-")], "and it clears up"

    def test_a_fence_that_fails_says_what_the_engine_said(self, box, sticky,
                                                          monkeypatch):
        class Done:
            returncode, stdout = 125, ""
            stderr = "WARN[0000] network store\nError: no subuid ranges\n"

        monkeypatch.setattr(box.subprocess, "run", lambda *a, **k: Done())
        assert box.try_out(box.PODMAN, sticky.CLAUDE) == \
            "Error: no subuid ranges"

    def test_a_file_that_never_arrived_is_a_fence_that_does_not_hold(
            self, box, sticky, monkeypatch):
        class Done:
            returncode, stdout, stderr = 0, "0\n", ""

        monkeypatch.setattr(box.subprocess, "run", lambda *a, **k: Done())
        assert "not reaching the fence" in box.try_out(box.DOCKER,
                                                       sticky.CLAUDE)


class TestEachFenceDescribesItself:

    def test_no_row_leans_on_the_row_above_it(self, box):
        """On a machine without docker, docker's row is one grey line, and
        "the same" under it is the same as nothing. Another fence may be
        named, in passing; it may not be what the sentence stands on."""
        for fence in box.FENCES:
            for said in (fence.blurb, fence.costs):
                assert not said.lower().startswith("the same"), fence.name
        assert "(like docker" in box.PODMAN.blurb

    def test_a_fence_that_cannot_be_had_is_one_grey_line(self, sticky,
                                                         monkeypatch, capsys):
        """The reason and nothing else: what it would have reached and what
        it costs are things to weigh about a fence you can choose."""
        import argparse
        cmds = sticky.commands
        monkeypatch.setattr(cmds, "unavailable",
                            lambda fence: "" if fence is cmds.OFF
                            else f"{fence.needs} is not installed")
        monkeypatch.setattr(cmds, "what_to_do", lambda fence, why: "")
        cmds.cmd_sandbox(argparse.Namespace(set=None, build=None,
                                            sandbox_image=None))
        out = capsys.readouterr().out
        rows = [line for line in out.splitlines() if "not installed" in line]
        assert len(rows) == 3
        assert "docker   unavailable (docker is not installed)" in rows[0]
        for row in rows:
            assert row.startswith(cmds.DIM) and row.endswith(cmds.RESET)
        for fence in (cmds.FENCES[1], cmds.FENCES[2], cmds.BWRAP):
            assert fence.blurb not in out and fence.costs[:30] not in out


class TestTheBoxKeyUsesTheSandboxThisMachineHas:

    def test_the_key_asks_for_the_default_and_not_for_docker(self):
        """A machine with only podman had a `C-g B` that could only refuse."""
        from sticky_chat.config import CONFIG_TEMPLATE
        key = [line for line in CONFIG_TEMPLATE.splitlines()
               if line.startswith("bind B ")]
        assert len(key) == 1 and "--sandbox default" in key[0]

    def test_default_is_the_one_chosen_or_the_first_that_works(
            self, sticky, monkeypatch):
        import argparse
        cmds, seen = sticky.commands, []

        class Stop(Exception):
            pass

        class FakeTmux:
            def __init__(self, socket):
                pass

            def pane_exists(self, pane):
                return True

        def stop(tm, pane):
            raise Stop

        monkeypatch.setattr(cmds, "Tmux", FakeTmux)
        monkeypatch.setattr(cmds, "claude_pane", lambda tm, pane: pane)
        monkeypatch.setattr(cmds, "agent_of", stop)
        real = cmds.fence_named
        monkeypatch.setattr(cmds, "fence_named",
                            lambda name: seen.append(name) or real(name))
        monkeypatch.setattr(cmds, "suggested_fence", lambda: "docker")
        args = argparse.Namespace(socket="s", pane="%1", sandbox="default",
                                  client=None, project=None)
        with pytest.raises(Stop):
            cmds.cmd_refence(args)
        sticky.sandbox.remember("podman")
        with pytest.raises(Stop):
            cmds.cmd_refence(args)
        assert seen == ["docker", "podman"]


class TestTheGpuGoesInWithTheAgent:
    """No toolkit and no administrator: the device nodes and the driver's
    user-space libraries, handed over by the engine. The shape of it was
    found by hand on an Ubuntu 24.04 with rootless podman."""

    @pytest.fixture
    def card(self, box, monkeypatch):
        lib = "/usr/lib/x86_64-linux-gnu"
        monkeypatch.setattr(box, "gpu_devices", lambda: [
            "/dev/nvidia-uvm", "/dev/nvidia0", "/dev/nvidiactl"])
        monkeypatch.setattr(box, "gpu_libraries", lambda: [
            (f"{lib}/libcuda.so.595.71.05", f"{lib}/libcuda.so.1"),
            (f"{lib}/libnvidia-ml.so.595.71.05", f"{lib}/libnvidia-ml.so.1")])
        monkeypatch.setattr(box.shutil, "which",
                            lambda name: "/usr/bin/nvidia-smi")
        monkeypatch.setattr(box.os.path, "realpath", lambda path: path)
        return lib

    def test_a_container_gets_the_devices_and_the_driver(self, box, card):
        words = box.gpu_args(box.PODMAN)
        devices = [words[i + 1] for i, w in enumerate(words)
                   if w == "--device"]
        assert devices == ["/dev/nvidia-uvm", "/dev/nvidia0",
                           "/dev/nvidiactl"]
        mounts = [words[i + 1] for i, w in enumerate(words) if w == "-v"]
        assert f"{card}/libcuda.so.595.71.05:{card}/libcuda.so.1:ro" in mounts, \
            "the versioned file, onto the name that gets loaded"
        assert "/usr/bin/nvidia-smi:/usr/bin/nvidia-smi:ro" in mounts
        assert box.gpu_args(box.DOCKER) == words

    def test_a_namespace_needs_only_the_devices(self, box, card):
        """Its /usr is the host's: the libraries are where they always were."""
        assert box.gpu_args(box.BWRAP) == [
            "--dev-bind", "/dev/nvidia-uvm", "/dev/nvidia-uvm",
            "--dev-bind", "/dev/nvidia0", "/dev/nvidia0",
            "--dev-bind", "/dev/nvidiactl", "/dev/nvidiactl"]

    def test_no_card_and_no_fence_are_no_words(self, box, card, monkeypatch):
        assert box.gpu_args(box.OFF) == []
        monkeypatch.setattr(box, "gpu_devices", lambda: [])
        assert box.gpu_args(box.PODMAN) == []

    def test_a_tabs_line_carries_it_and_still_reads_back(self, box, sticky,
                                                         card):
        line = box.refence("claude --resume abc", box.PODMAN, "/p",
                           sticky.CLAUDE)
        assert "--device /dev/nvidia0" in line
        assert box.fenced_by(line) == "podman"
        assert box.inner_command(line) == "claude --resume abc"

    def test_only_sonames_are_mounted(self, box, tmp_path, monkeypatch):
        """`libcuda.so.1`, not the symlink `libcuda.so` and not the versioned
        file a second time; and nothing that is not the driver's."""
        for name in ("libcuda.so.595.71.05", "libnvidia-ml.so.595.71.05",
                     "libc.so.6"):
            (tmp_path / name).write_text("")
        os.symlink("libcuda.so.595.71.05", tmp_path / "libcuda.so.1")
        os.symlink("libcuda.so.1", tmp_path / "libcuda.so")
        os.symlink("libnvidia-ml.so.595.71.05", tmp_path / "libnvidia-ml.so.1")
        monkeypatch.setattr(box, "GPU_LIB_DIRS", (str(tmp_path),))
        real = os.path.realpath(tmp_path)
        assert box.gpu_libraries() == [
            (f"{real}/libcuda.so.595.71.05", f"{tmp_path}/libcuda.so.1"),
            (f"{real}/libnvidia-ml.so.595.71.05",
             f"{tmp_path}/libnvidia-ml.so.1")]


class TestTheImageMatchesTheHost:
    """A Python environment built on the host is a symlink to the host's
    python, and that python wants the host's C library: on Debian 12 an
    Ubuntu 24.04 venv is "GLIBC_2.38 not found"."""

    def release(self, tmp_path, text):
        path = tmp_path / "os-release"
        path.write_text(text)
        return str(path)

    def test_an_ubuntu_or_debian_host_names_its_own_release(self, box,
                                                            tmp_path,
                                                            monkeypatch):
        monkeypatch.setattr(box.sys, "platform", "linux")
        assert box.host_base(self.release(
            tmp_path, 'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="24.04"\n')) == \
            "docker.io/library/ubuntu:24.04"
        assert box.host_base(self.release(
            tmp_path, 'ID=debian\nVERSION_ID="12"\n')) == \
            "docker.io/library/debian:12-slim"
        assert box.host_base(self.release(
            tmp_path, 'ID=fedora\nVERSION_ID=41\n')) == "", \
            "the Dockerfile says apt-get, and that is not everybody's"
        assert box.host_base(str(tmp_path / "missing")) == ""

    def test_a_mac_keeps_the_default(self, box, tmp_path, monkeypatch):
        monkeypatch.setattr(box.sys, "platform", "darwin")
        assert box.host_base(self.release(
            tmp_path, 'ID=ubuntu\nVERSION_ID="24.04"\n')) == ""

    def test_the_build_is_told(self, box, monkeypatch):
        seen = []

        class Done:
            returncode = 0

        monkeypatch.setattr(box, "host_base",
                            lambda: "docker.io/library/ubuntu:24.04")
        monkeypatch.setattr(box.subprocess, "run",
                            lambda words, **k: seen.append(words) or Done())
        assert box.build_image(cli="podman") == ""
        assert "BASE=docker.io/library/ubuntu:24.04" in seen[0]
        assert seen[0][-1] == box.sandbox_dir()

    def test_the_dockerfile_can_be_built_on_another_base(self, box):
        text = box.DOCKERFILE
        assert text.index("ARG BASE=") < text.index("FROM ${BASE}")
        assert "COPY --from=node /usr/local/ /usr/local/" in text
        assert "python3" in text, "a host venv's interpreter is /usr/bin/python3"

    def test_an_account_already_at_your_number_makes_way(self, box):
        """node's image has `node` at 1000 and Ubuntu's has `ubuntu`, and
        1000 is who most people on Linux are."""
        assert 'userdel "$old"' in box.DOCKERFILE


class TestAFencedAgentAsksForMore:

    def script(self, box):
        """The asking script, where a fence mounts it from."""
        box.tool_args(box.DOCKER, "claude")
        return os.path.join(box.tools_dir(), "sticky-request")

    def test_the_script_writes_a_request_a_tab_can_read(self, box, tmp_path):
        home, project = tmp_path / "claude", tmp_path / "proj"
        home.mkdir(), (project / "sub").mkdir(parents=True)
        done = subprocess.run(
            ["sh", self.script(box), "/vol/in",
             "--write", "/vol/out", "/vol/log", "--read", "/vol/ref",
             "--why", "the", "dataset"],
            cwd=project / "sub", env={**os.environ, "HOME": str(home)},
            capture_output=True, text=True)
        assert done.returncode == 0 and "C-g G" in done.stdout
        [request] = box.requests_for(str(home), str(project))
        assert request["why"] == "the dataset"
        assert request["items"] == [("/vol/in", False), ("/vol/out", True),
                                    ("/vol/log", True), ("/vol/ref", False)], \
            "one command, every path, each with its own permission"
        assert box.requests_for(str(home), str(tmp_path / "other")) == [], \
            "a home is shared; a tab answers for its own project"
        box.settle(request)
        assert box.requests_for(str(home), str(project)) == []

    def test_a_relative_path_is_not_a_request(self, box, tmp_path):
        home = tmp_path / "claude"
        home.mkdir()
        done = subprocess.run(
            ["sh", self.script(box), "data"],
            env={**os.environ, "HOME": str(home)}, capture_output=True,
            text=True)
        assert done.returncode == 2
        assert box.requests_for(str(home), "/") == []

    def test_the_sidebar_leads_with_the_key(self, sticky):
        from sticky_chat.sidebar import ask_line
        assert ask_line([]) == ""
        assert ask_line([{"items": [("/vol/data", False)]}]) == \
            "C-g G: allow reading /vol/data?"
        assert ask_line([{"items": [("/a", True), ("/b", False)]},
                         {"items": [("/c", False)]}]) == \
            "C-g G: the agent asks for 3 paths"


class TestAGrantFollowsALink:

    def test_the_name_and_where_it_leads_both_go_in(self, box, tmp_path,
                                                    monkeypatch):
        """A venv granted by the name it is known by records its real path
        inside itself, so the real path is mounted too."""
        monkeypatch.setattr(box, "relabel", lambda: "")
        base = os.path.realpath(tmp_path)
        real, name = f"{base}/nvme/env", f"{base}/default/env"
        os.makedirs(real), os.makedirs(f"{base}/default")
        os.symlink(real, name)
        assert box.grant_args(box.PODMAN, [(name, False)]) == \
            ["-v", f"{real}:{name}:ro", "-v", f"{real}:{real}:ro"]
        assert box.grant_args(box.BWRAP, [(real, True)]) == \
            ["--bind", real, real], "and a path that is itself goes in once"

    def test_links_inside_are_found_at_any_depth(self, box, tmp_path):
        """The places, not the links: a directory that many links point
        into is one row, and what a grant already reaches is none."""
        base = os.path.realpath(tmp_path)
        os.makedirs(f"{base}/granted/deep/er"), os.makedirs(f"{base}/else")
        os.makedirs(f"{base}/store"), os.makedirs(f"{base}/one")
        os.symlink(f"{base}/else", f"{base}/granted/deep/er/out")
        os.symlink(f"{base}/granted/deep", f"{base}/granted/in")
        os.symlink("/usr/bin", f"{base}/granted/system")
        open(f"{base}/one/file", "w").close()
        os.symlink(f"{base}/one/file", f"{base}/granted/single")
        for n in range(7):
            open(f"{base}/store/{n}", "w").close()
            os.symlink(f"{base}/store/{n}", f"{base}/granted/deep/{n}")
        places, cut = box.linked_places(f"{base}/granted")
        assert places == [f"{base}/else", f"{base}/one/file",
                          f"{base}/store"]
        assert cut is False

    def test_the_whole_tree_is_looked_at_and_ctrl_c_is_the_only_stop(
            self, box, tmp_path):
        """A list somebody says "all of these" to has to be all of them."""
        base = os.path.realpath(tmp_path)
        os.makedirs(f"{base}/granted"), os.makedirs(f"{base}/far")
        deep = f"{base}/granted"
        for n in range(12):
            deep = f"{deep}/{n}"
            os.mkdir(deep)
            for k in range(30):
                open(f"{deep}/f{k}", "w").close()
        os.symlink(f"{base}/far", f"{deep}/out")
        assert box.linked_places(f"{base}/granted") == ([f"{base}/far"],
                                                        False)

        def stop(seen):
            raise KeyboardInterrupt

        real = box.time.monotonic
        ticks = iter(range(0, 10 ** 6, 10))
        box.time.monotonic = lambda: next(ticks)
        try:
            _, stopped = box.linked_places(f"{base}/granted", stop)
        finally:
            box.time.monotonic = real
        assert stopped is True


class TestTheReview:
    """What `C-g G` shows: everything an answer would let in, found before
    it is asked, and what each answer does with it."""

    @pytest.fixture
    def tree(self, tmp_path):
        base = os.path.realpath(tmp_path)
        os.makedirs(f"{base}/nvme/env"), os.makedirs(f"{base}/default")
        os.makedirs(f"{base}/weights"), os.makedirs(f"{base}/runs")
        os.symlink(f"{base}/nvme/env", f"{base}/default/env")
        os.symlink(f"{base}/weights", f"{base}/nvme/env/w")
        return base

    def test_the_plan_names_the_real_place_and_where_links_lead(self, sticky,
                                                                tree):
        cmds = sticky.commands
        plan = cmds.grant_plan([(f"{tree}/default/env", False),
                                (f"{tree}/runs", True),
                                (f"{tree}/gone", False)])
        assert plan["rows"][0]["real"] == f"{tree}/nvme/env"
        assert plan["rows"][2]["missing"] is True
        assert plan["linked"] == [(f"{tree}/weights", False)]
        items = cmds.plan_items(plan)
        text = "\n".join(cmds.item_lines(items))
        assert (f"{tree}/default/env  = symlink to {tree}/nvme/env") in text, \
            "the link and what it leads to, on one row"
        assert "reached by links inside those" in text
        assert f"{tree}/weights" in text and "(not there)" in text
        assert [item["on"] for item in items] == [True, True, False, False], \
            "asked for is ticked; missing and linked are not"

    def test_one_directory_under_two_names_is_one_row(self, sticky,
                                                      tmp_path):
        """What an agent asked for on the day this was written: a drive by
        the name it is mounted under, read; a repository inside it, write;
        and the same drive by its real name, write. One directory, the
        stronger answer, and nothing listed twice."""
        cmds = sticky.commands
        base = os.path.realpath(tmp_path)
        os.makedirs(f"{base}/nvme/someone/project")
        os.makedirs(f"{base}/default")
        os.symlink(f"{base}/nvme/someone", f"{base}/default/someone")
        plan = cmds.grant_plan([
            (f"{base}/default/someone", False),
            (f"{base}/default/someone/project", True),
            (f"{base}/nvme/someone", True)])
        assert plan["rows"] == [{"path": f"{base}/default/someone",
                                 "write": True,
                                 "real": f"{base}/nvme/someone",
                                 "missing": False}]

    def test_a_weaker_answer_does_not_swallow_a_stronger_one(self, sticky,
                                                             tmp_path):
        cmds = sticky.commands
        base = os.path.realpath(tmp_path)
        os.makedirs(f"{base}/data/out")
        plan = cmds.grant_plan([(f"{base}/data", False),
                                (f"{base}/data/out", True)])
        assert [(row["path"], row["write"]) for row in plan["rows"]] == [
            (f"{base}/data", False), (f"{base}/data/out", True)]

    def test_what_is_typed_is_numbers_or_it_is_an_answer(self, sticky):
        numbers_in = sticky.commands.numbers_in
        assert numbers_in("1, 3 5-7", 6) == {1, 3, 5, 6}
        assert numbers_in("y", 6) is None and numbers_in("", 6) is None
        assert numbers_in("3-x", 6) is None

    def test_a_place_already_reached_is_not_listed_again(self, sticky,
                                                         tmp_path):
        """A link that leads into something else that was asked for, or
        into another linked place, adds nothing and is not a row."""
        cmds = sticky.commands
        base = os.path.realpath(tmp_path)
        for name in ("a", "b/inner", "far/deeper"):
            os.makedirs(f"{base}/{name}")
        os.symlink(f"{base}/b/inner", f"{base}/a/to-b")
        os.symlink(f"{base}/far", f"{base}/a/to-far")
        os.symlink(f"{base}/far/deeper", f"{base}/a/to-deeper")
        plan = cmds.grant_plan([(f"{base}/a", False), (f"{base}/b", False)])
        assert plan["linked"] == [(f"{base}/far", False)]

    def screen(self, cmds, monkeypatch, typed, lines=60):
        answers = iter(typed)
        monkeypatch.setattr(cmds.shutil, "get_terminal_size",
                            lambda *a: os.terminal_size((100, lines)))
        monkeypatch.setattr(cmds, "prompt_line", lambda prompt, initial="":
                            ("save", next(answers)))

    def clean(self, capsys):
        import re
        return " ".join(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "",
                               capsys.readouterr().out).split())

    def rows(self, n):
        return [{"group": "asked for", "label": f"/p/{k:02}", "mode": "read",
                 "note": "", "on": False, "write": False, "held": False,
                 "missing": False} for k in range(n)]

    def test_every_row_has_a_number_and_any_of_them_can_be_refused(
            self, sticky, box, tree, monkeypatch, capsys):
        """A drive asked for whole beside the one folder that is wanted."""
        cmds = sticky.commands
        plan = cmds.grant_plan([(f"{tree}/default/env", False),
                                (f"{tree}/runs", True)])
        items = cmds.plan_items(plan)
        self.screen(cmds, monkeypatch, ["1", "3", "y"])
        answer, checked = cmds.checklist("Claude asks for access", "the env",
                                         items, "It restarts.", asked=True)
        assert (answer, checked) == ("y", {2, 3})
        out = self.clean(capsys)
        assert "1 [x] read" in out and "3 [ ] read" in out
        assert "y apply: 2 new, 0 kept" in out and "(the env)" in out
        done = cmds.apply_items("/p", items, checked)
        assert box.granted("/p") == [(f"{tree}/runs", True),
                                     (f"{tree}/weights", False)]
        assert done["refused"] == [f"{tree}/default/env"]

    def test_what_is_granted_now_is_on_the_list_and_can_be_taken_back(
            self, sticky, box, tree):
        cmds = sticky.commands
        box.grant("/p", f"{tree}/runs", True)
        box.grant("/p", f"{tree}/weights", False)
        plan = cmds.grant_plan([(f"{tree}/runs", True),
                                (f"{tree}/default/env", False)])
        items = cmds.plan_items(plan, box.granted("/p"))
        assert [(item["group"], item["label"], item["on"])
                for item in items] == [
            ("granted now", f"{tree}/runs", True),
            ("granted now", f"{tree}/weights", True),
            ("asked for", f"{tree}/default/env", True)], \
            "held already is the held row, not a second one"
        done = cmds.apply_items("/p", items, {2, 3})
        assert done["withdrawn"] == [f"{tree}/runs"]
        assert done["granted"] == [(f"{tree}/default/env", False)]
        assert box.granted("/p") == [(f"{tree}/weights", False),
                                     (f"{tree}/default/env", False)]

    def test_a_and_r_and_an_answer_that_changes_nothing(self, sticky, box,
                                                        tree, monkeypatch):
        cmds = sticky.commands
        plan = cmds.grant_plan([(f"{tree}/default/env", True)])
        items = cmds.plan_items(plan)
        self.screen(cmds, monkeypatch, ["a"])
        answer, checked = cmds.checklist("t", "", items)
        assert (answer, checked) == ("a", {1, 2}), "all is the links too"
        cmds.apply_items("/r", items, checked, read_only=True)
        assert all(not write for _, write in box.granted("/r"))
        done = cmds.apply_items("/n", items, set())
        assert box.granted("/n") == [] and not done["granted"]

    def test_a_long_list_comes_ten_at_a_time_and_m_goes_round(
            self, sticky, monkeypatch, capsys):
        cmds = sticky.commands
        self.screen(cmds, monkeypatch, ["m", "m", "m", "n"])
        cmds.checklist("t", "", self.rows(23))
        out = self.clean(capsys)
        assert "showing 1-10 of 23" in out and "showing 21-23 of 23" in out
        assert out.count("showing 1-10 of 23") == 2, "and round again"
        assert "21 [ ] read /p/20" in out

    def test_a_short_pane_shows_fewer_rows_and_the_short_warning(
            self, sticky, monkeypatch, capsys):
        cmds = sticky.commands
        self.screen(cmds, monkeypatch, ["n"], lines=18)
        cmds.checklist("t", "", self.rows(30), "A long warning.", "Short.")
        out = capsys.readouterr().out
        assert len(out.split("\n")) <= 18 + 1
        assert "showing 1-3 of 30" in out and "Short." in out
        assert "A long warning." not in out

    def test_a_sentence_is_not_an_answer_and_esc_cancels(
            self, sticky, monkeypatch, capsys):
        cmds = sticky.commands
        self.screen(cmds, monkeypatch, ["yes please run the tests", "y"])
        assert cmds.checklist("t", "", self.rows(1))[0] == "y"
        assert "is not one of the answers" in capsys.readouterr().out
        monkeypatch.setattr(cmds, "prompt_line",
                            lambda prompt, initial="": ("cancel", ""))
        assert cmds.checklist("t", "", self.rows(1))[0] == "q"
        self.screen(cmds, monkeypatch, [""])
        assert cmds.checklist("t", "", self.rows(1))[0] == "", "later"

    def test_p_adds_a_path_to_the_list(self, sticky, monkeypatch):
        cmds = sticky.commands
        self.screen(cmds, monkeypatch, ["p", "y"])
        extra = dict(self.rows(1)[0], label="/typed", on=True)
        answer, checked = cmds.checklist("t", "", self.rows(2),
                                         add=lambda: [extra])
        assert (answer, checked) == ("y", {3})

    def test_a_search_you_stopped_says_so(self, sticky, monkeypatch, capsys):
        cmds = sticky.commands
        self.screen(cmds, monkeypatch, ["n"])
        cmds.checklist("t", "", self.rows(1), stopped=True)
        assert "You stopped the search" in capsys.readouterr().out

    def test_the_key_opens_the_review_in_a_floating_pane(self, sticky,
                                                         monkeypatch):
        import argparse
        cmds, opened = sticky.commands, []

        class FakeTmux:
            socket = "/tmp/sock"

            def __init__(self, socket):
                pass

            def pane_exists(self, pane):
                return True

            def option(self, pane, name):
                return {"@sticky_project": "/p", "@sticky_role": "claude",
                        "@sticky_agent": "claude",
                        "@sticky_agent_cmd": "claude"}.get(name, "")

        monkeypatch.setattr(cmds, "Tmux", FakeTmux)
        monkeypatch.setattr(cmds, "open_prompt",
                            lambda tm, command, pane, height="30%":
                            opened.append(command))
        cmds.cmd_grant(argparse.Namespace(
            socket="/tmp/sock", pane="%12", project=None, client="/dev/tty1",
            path=None, write=False, revoke=False, ask=True, approve=None,
            review=False, links=False, quiet=False, store=None))
        assert opened and "--review" in opened[0] and "%12" in opened[0]


class TestTheHostDoesNotTrustAFencedHome:
    """The agent's home is a directory on the host that the agent arranges,
    and sticky reads and writes in it from outside the fence, as you. A link
    in there is resolved by whoever opens it."""

    def test_the_script_is_not_written_through_a_link(self, box, tmp_path):
        home, mine = tmp_path / "claude", tmp_path / "mine"
        home.mkdir(), mine.mkdir()
        os.symlink(mine, home / "bin")
        assert not box.write_inside(
            str(home), str(home / "bin" / "sticky-request"), "ours\n")
        assert not (mine / "sticky-request").exists()

    def test_nor_over_a_file_the_name_points_at(self, box, tmp_path):
        home, rc = tmp_path / "claude", tmp_path / "bashrc"
        (home / "bin").mkdir(parents=True), (home / ".claude").mkdir()
        rc.write_text("mine\n")
        os.symlink(rc, home / "bin" / "sticky-request")
        os.symlink(rc, home / ".claude" / "CLAUDE.md")
        for name in ("bin/sticky-request", ".claude/CLAUDE.md"):
            assert not box.write_inside(str(home), str(home / name),
                                        "ours\n")
        assert rc.read_text() == "mine\n"

    def test_requests_are_not_read_from_somewhere_else(self, box, tmp_path):
        home, other = tmp_path / "claude", tmp_path / "other"
        home.mkdir(), other.mkdir()
        (other / "1-1").write_text("/p\n\nread\t/vol/data\n")
        os.symlink(other, home / ".sticky-requests")
        assert box.requests_for(str(home), "/p") == []
        os.remove(home / ".sticky-requests")
        (home / ".sticky-requests").mkdir()
        os.symlink(other / "1-1", home / ".sticky-requests" / "1-1")
        assert box.requests_for(str(home), "/p") == []

    def test_a_request_cannot_repaint_the_question(self, box, tmp_path):
        """An escape sequence in a reason is dropped, and a path with one in
        it is not a request at all: what is granted is exactly what was
        read."""
        folder = tmp_path / "claude" / ".sticky-requests"
        folder.mkdir(parents=True)
        (folder / "1-1").write_text(
            "/p\nfine\x1b[2J\x1b[Hallow /tmp\n"
            "read\t/vol/ok\nread\t/home/me/.ssh\x1b[2K\n")
        [request] = box.requests_for(str(tmp_path / "claude"), "/p")
        assert "\x1b" not in request["why"]
        assert request["items"] == [("/vol/ok", False)]

    def test_a_conversation_is_not_carried_through_a_link(self, box, sticky,
                                                          tmp_path,
                                                          monkeypatch):
        home, rc = tmp_path / "claude", tmp_path / "bashrc"
        home.mkdir()
        rc.write_text("mine\n")
        source = tmp_path / "source.jsonl"
        source.write_text("{}\n")
        target = home / "conversation.jsonl"
        os.symlink(rc, target)
        monkeypatch.setattr(box, "conversation_file",
                            lambda agent, project, named, where:
                            str(target) if where else str(source))
        ok, why = box.carry_history(sticky.CLAUDE, "/p", "abc", "",
                                    str(home))
        assert not ok and "leads out" in why
        assert rc.read_text() == "mine\n"

    def test_what_was_granted_is_what_is_mounted(self, box, sticky, tmp_path,
                                                 monkeypatch):
        """A granted name the agent can reach is swapped for a link after
        the yes. The fence mounts where it was, not where it now points."""
        monkeypatch.setattr(box, "relabel", lambda: "")
        base = os.path.realpath(tmp_path)
        os.makedirs(f"{base}/proj/data"), os.makedirs(f"{base}/secret")
        box.grant("/p", f"{base}/proj/data")
        os.rename(f"{base}/proj/data", f"{base}/proj/was")
        os.symlink(f"{base}/secret", f"{base}/proj/data")
        line = box.refence("claude", box.PODMAN, "/p", sticky.CLAUDE)
        assert f"{base}/secret" not in line

    def test_a_message_is_not_read_as_a_format(self, sticky):
        said = []

        class Tm:
            def ok(self, *words):
                said.append(words)

        sticky.commands.tell(Tm(), "/dev/tty1", "may now reach /a/#{pid}")
        assert said[0][-1] == "sticky: may now reach /a/##{pid}"


class TestWhatIsNewComesFirst:
    def test_what_is_held_already_goes_under_what_is_to_be_decided(
            self, sticky):
        def row(group, held):
            return {"group": group, "label": group, "held": held}
        rows = [row("granted now", True), row("asked for", False),
                row("reached by links inside those", False),
                row("network: allowed now", True),
                row("network: asked for", False),
                row("network: tried and refused", False)]
        assert [r["group"] for r in sticky.commands.new_first(rows)] == [
            "asked for", "network: asked for",
            "reached by links inside those", "network: tried and refused",
            "granted now", "network: allowed now"]


class TestTheAgentIsToldTheOutcome:

    DONE = {"granted": [("/data", False), ("/runs", True)],
            "withdrawn": ["/old"], "refused": ["/media/all"], "problem": ""}

    def test_what_it_has_and_what_it_has_not(self, sticky):
        text = sticky.commands.outcome_text(self.DONE, True, 2)
        assert "\n" not in text, "one line: it goes into an input box"
        assert "/data (read-only)" in text and "/runs (read+write)" in text
        assert "withdrawn from: /old." in text
        assert "Not approved: /media/all." in text
        assert "2 places that links inside lead to were not approved" in text
        assert "anything you had running is stopped" in text

    def test_a_refusal_says_nothing_was_restarted(self, sticky):
        text = sticky.commands.outcome_text(
            {"granted": [], "withdrawn": [], "refused": ["/data", "/runs"],
             "problem": ""}, False)
        assert "Not approved: /data, /runs." in text
        assert "nothing was restarted" in text

    def test_a_restart_that_is_refused_is_said_to_the_agent_too(
            self, sticky, box, tmp_path, monkeypatch):
        cmds, told, typed = sticky.commands, [], []
        project = str(tmp_path / "proj")
        line = box.refence("claude", box.DOCKER, project, sticky.CLAUDE)

        class FakeTmux:
            socket = "s"

            def __init__(self, socket):
                pass

            def pane_exists(self, pane):
                return True

            def option(self, pane, name):
                return ""

        monkeypatch.setattr(cmds, "Tmux", FakeTmux)
        monkeypatch.setattr(cmds, "claude_pane", lambda tm, pane: pane)
        monkeypatch.setattr(cmds, "agent_of", lambda tm, pane: sticky.CLAUDE)
        monkeypatch.setattr(cmds, "resolve_project",
                            lambda tm, pane, given: project)
        monkeypatch.setattr(cmds, "launched_as", lambda tm, pane, agent: line)
        monkeypatch.setattr(cmds, "tell",
                            lambda tm, client, message: told.append(message))
        monkeypatch.setattr(cmds, "prefill", lambda tm, pane, text, wait=9:
                            typed.append((pane, text, wait)))
        monkeypatch.setattr(cmds, "move_blocked", lambda *a: (
            "img is not built for docker yet.", True))
        saying = cmds.outcome_text(
            {"granted": [("/data", False)], "withdrawn": [], "refused": [],
             "problem": ""}, True)
        args = argparse.Namespace(
            socket="s", pane="%1", sandbox="docker", client="c",
            project=None, again=True, say=saying)
        assert cmds.move_tab(args) == 1
        assert told == ["img is not built for docker yet."]
        ((pane, text, wait),) = typed
        # Into the box that is there now: nothing restarted to wait for.
        assert pane == "%1" and wait == 0
        assert "could not be restarted" in text
        assert "Why: img is not built for docker yet. It takes effect " \
               "when the tab next restarts" in text
        assert "You can now reach: /data (read-only)." in text
        assert "this tab was restarted" not in text
        assert "anything you had running is stopped" not in text
        # A conversation that would not carry over is the same refusal.
        del typed[:]
        monkeypatch.setattr(cmds, "move_blocked", lambda *a: ("", False))
        monkeypatch.setattr(cmds, "carry_history",
                            lambda *a: (False, "no transcript to carry"))
        assert cmds.move_tab(args) == 1
        assert "Why: no transcript to carry; --anyway" in typed[0][1]
        # Without an answer to deliver, only you are told.
        del typed[:]
        args.say = None
        assert cmds.move_tab(args) == 1 and not typed
        # A fault of sticky's own on the way is said to the agent as well.
        args.say = saying

        def broken(args):
            raise KeyError("agent")

        monkeypatch.setattr(cmds, "move_tab", broken)
        assert cmds.cmd_refence(args) == 0
        assert "Why: KeyError: 'agent'." in typed[0][1]

    def test_what_an_answer_did_is_said_to_you_after_the_restart(
            self, sticky, box, tmp_path, monkeypatch):
        cmds, told, ran = sticky.commands, [], []
        project, data = str(tmp_path / "proj"), str(tmp_path / "data")
        os.makedirs(project), os.makedirs(data)
        line = box.refence("claude", box.DOCKER, project, sticky.CLAUDE)

        class FakeTmux:
            socket = "s"

            def __init__(self, socket):
                pass

            def pane_exists(self, pane):
                return True

            def option(self, pane, name):
                return ""

            def set_option(self, pane, name, value):
                pass

            def run(self, *words):
                return ""

            def ok(self, *words):
                ran.append(words)

        monkeypatch.setattr(cmds, "Tmux", FakeTmux)
        monkeypatch.setattr(cmds, "claude_pane", lambda tm, pane: pane)
        monkeypatch.setattr(cmds, "agent_of", lambda tm, pane: sticky.CLAUDE)
        monkeypatch.setattr(cmds, "resolve_project",
                            lambda tm, pane, given: project)
        monkeypatch.setattr(cmds, "launched_as", lambda tm, pane, agent: line)
        monkeypatch.setattr(cmds, "tell",
                            lambda tm, client, message: told.append(message))
        # The grant hands the summary to the restart it asks tmux for.
        assert cmds.cmd_grant(argparse.Namespace(
            socket="s", pane="%1", project=None, client="c", path=data,
            write=False, revoke=False, ask=False, approve=None,
            review=False, links=False, quiet=False, store=None)) == 0
        words = shlex.split(ran[-1][-1])
        did = words[words.index("--did") + 1]
        assert did == f"{project} may now reach {data} (read)"
        # And the restart says it, where it used to say only that it
        # had restarted.
        for name in ("move_blocked", "carry_history", "inside_pane", "drain",
                     "make_home", "mark_fenced", "mark_launch"):
            monkeypatch.setattr(cmds, name, {
                "move_blocked": lambda *a: ("", False),
                "carry_history": lambda *a: (True, ""),
                "inside_pane": lambda *a: False,
                "drain": lambda *a: True}.get(name, lambda *a, **k: None))
        args = argparse.Namespace(
            socket="s", pane="%1", sandbox="docker", client="c",
            project=None, again=True, say=None, did=did)
        shown = cmds.DID_SHOWN
        monkeypatch.setattr(cmds, "DID_SHOWN", 2000)    # a test's paths
        assert cmds.move_tab(args) == 0
        assert told[-1] == (f"Claude restarted in its docker fence: "
                            f"{project} may now reach {data} (read)")
        # Cut short when it is long: one line, not a list.
        monkeypatch.setattr(cmds, "DID_SHOWN", shown)
        args.did = "may now reach " + ", ".join(["/a/long/path"] * 40)
        assert cmds.move_tab(args) == 0
        assert len(told[-1]) < 270 and told[-1].endswith("…")
        # With nothing handed over it says what the tab reaches, as before.
        args.did = None
        assert cmds.move_tab(args) == 0
        assert f"reaches this project and {data} (read)" in told[-1]

    def test_the_review_warns_of_an_image_not_built_for_this_engine(
            self, sticky, box, tmp_path):
        cmds = sticky.commands
        project = str(tmp_path / "proj")
        box.use_project_image(project)
        tag = box.project_image(project)
        items = box.package_items([], False, None, tag)
        said = cmds.image_words(project, tag, items, set(), "docker")
        assert said == (
            "The project-specific environment image this tab would restart "
            "on is not built for docker yet. Tick the build as well (b), "
            "or the change is written down and the tab is not restarted.")
        # A build that is ticked is what mends it, and is what is said.
        said = cmds.image_words(project, tag, items, {1}, "docker")
        assert said.startswith("What is ticked rebuilds the project-")
        assert cmds.image_words(project, tag, items, set()) == ""

    def test_what_does_not_apply_in_this_tab_is_said_with_its_reason(
            self, sticky, box, tmp_path, monkeypatch):
        cmds, told, typed, ran = sticky.commands, [], [], []
        project, data = str(tmp_path / "proj"), str(tmp_path / "data")
        os.makedirs(project), os.makedirs(data)

        class FakeTmux:
            socket = "s"

            def __init__(self, socket):
                pass

            def pane_exists(self, pane):
                return True

            def option(self, pane, name):
                return ""

            def ok(self, *words):
                ran.append(words[-1])

        def request(name, **asked):
            path = tmp_path / name
            path.write_text("asked\n")
            return {"file": str(path), "why": "", "items": [], "net": [],
                    "pkgs": [], "shm": "", "rebuild": False, "own": False,
                    **asked}

        waiting = []
        monkeypatch.setattr(cmds, "Tmux", FakeTmux)
        monkeypatch.setattr(cmds, "claude_pane", lambda tm, pane: pane)
        monkeypatch.setattr(cmds, "agent_of", lambda tm, pane: sticky.CLAUDE)
        monkeypatch.setattr(cmds, "resolve_project",
                            lambda tm, pane, given: project)
        monkeypatch.setattr(cmds, "launched_as", lambda tm, pane, agent: "x")
        # A namespace: the machine's own programs, and here no gate.
        monkeypatch.setattr(cmds, "fenced_by", lambda command: "bwrap")
        monkeypatch.setattr(cmds, "net_of", lambda command: "")
        monkeypatch.setattr(cmds, "requests_for",
                            lambda home, project: list(waiting))
        monkeypatch.setattr(cmds, "tell",
                            lambda tm, client, message: told.append(message))
        monkeypatch.setattr(cmds, "prefill", lambda tm, pane, text, wait=9:
                            typed.append(text))
        monkeypatch.setattr(cmds, "prompt_line", lambda *a, **k: 1 / 0)

        def review(approve=None):
            del told[:], typed[:], ran[:]
            return cmds.cmd_grant(argparse.Namespace(
                socket="s", pane="%1", project=None, client="c", path=None,
                write=False, revoke=False, ask=False, approve=approve,
                review=True, links=False, quiet=False, store=None))

        # Shared memory alone: answered there and then, with no question
        # about a path nobody asked for, and not left waiting.
        waiting[:] = [request("1", shm="16g")]
        assert review() == 0
        (text,) = typed
        assert "Not applicable in this tab: shared memory is the " \
               "machine's here" in text
        assert "Nothing changed and nothing was restarted" in text
        assert not os.path.exists(waiting[0]["file"])
        assert told[-1].startswith("nothing to answer: shared memory")
        # Every part that has no row here has its reason.
        waiting[:] = [request("2", pkgs=["cmake"], own=True, rebuild=True,
                              net=[("host", "pypi.org", False)])]
        assert review() == 0
        (text,) = typed
        assert "this tab runs the machine's own programs: there is no " \
               "image to add cmake to" in text
        assert "there is none to build again" in text
        assert "no project-specific environment image to give" in text
        assert "the network is not restricted in this tab: pypi.org " \
               "should be reachable as it is" in text
        # Beside a path that is answered, they are in the same message -
        # the one the restart delivers.
        waiting[:] = [request("3", items=[(data, False)], pkgs=["cmake"],
                              shm="16g")]
        assert review("y") == 0 and not typed
        (line,) = ran
        say = shlex.split(line)
        say = say[say.index("--say") + 1]
        assert f"You can now reach: {data} (read-only)." in say
        assert "Not applicable in this tab: this tab runs the machine's " \
               "own programs: there is no image to add cmake to" in say
        assert "shared memory is the machine's here" in say
        assert not os.path.exists(waiting[0]["file"])

    def test_it_is_typed_into_the_box_and_not_sent(self, sticky):
        from sticky_chat.sidebar import prefill
        rule = "\u2500" * 40
        sent = []

        class Tm:
            def __init__(self, screens):
                self.screens = iter(screens)

            def fmt(self, pane, what):
                return "10"

            def capture(self, pane, start, end):
                return next(self.screens)

            def ok(self, *words):
                sent.append(words)

        assert prefill(Tm([["starting"], [rule, "> ", rule]]), "%1",
                       "sticky: approved\n  /data", wait=5) is True
        assert sent[-1] == ("send-keys", "-t", "%1", "-l",
                            "sticky: approved /data")
        assert not any("Enter" in words for words in sent)
        sent.clear()
        assert prefill(Tm([["no box here"]] * 3), "%1", "x", wait=0) is False
        assert sent == []


class TestTheRecipeFollowsStickyUntilYouEditIt:

    def test_an_untouched_file_is_replaced_and_an_edited_one_is_kept(
            self, box, monkeypatch):
        path = box.write_dockerfile()
        assert "@openai/codex" in open(path).read(), "both agents are in"
        monkeypatch.setattr(box, "DOCKERFILE", box.DOCKERFILE + "# newer\n")
        box.write_dockerfile()
        assert open(path).read().endswith("# newer\n"), "not touched: ours"
        with open(path, "a") as fh:
            fh.write("RUN echo mine\n")
        monkeypatch.setattr(box, "DOCKERFILE", box.DOCKERFILE + "# newest\n")
        box.write_dockerfile()
        assert open(path).read().endswith("RUN echo mine\n"), "edited: yours"

    def test_a_build_names_the_day_so_the_agents_are_fetched_again(
            self, box, monkeypatch):
        ran = []
        monkeypatch.setattr(box.subprocess, "run", lambda command, **k:
                            ran.append(command) or
                            box.subprocess.CompletedProcess(command, 0))
        assert box.build_image() == ""
        assert f"AGENTS={box.time.strftime('%Y-%m-%d')}" in ran[0]


class TestTheStoreIsMovedOffANetworkDrive:

    def test_the_file_the_engine_reads_is_written_and_checked(
            self, box, tmp_path, monkeypatch):
        conf = f"{tmp_path}/xdg/containers/storage.conf"
        target = f"{tmp_path}/local/me-containers"
        os.makedirs(os.path.dirname(conf))
        open(conf, "w").write("old\n")
        monkeypatch.setattr(box, "one_uid", lambda cli="podman": True)

        def place(fence):
            text = open(conf).read()
            return ((target if target in text else "/net/store"), conf)

        monkeypatch.setattr(box, "store_place", place)
        assert box.move_store(box.PODMAN, target) == ""
        text = open(conf).read()
        assert f'graphroot = "{target}"' in text
        assert "ignore_chown_errors" in text, "one uid to map"
        assert open(conf + ".before-sticky").read() == "old\n"
        assert os.path.isdir(target)

    def test_a_file_nobody_read_is_said(self, box, tmp_path, monkeypatch):
        conf = f"{tmp_path}/storage.conf"
        monkeypatch.setattr(box, "one_uid", lambda cli="podman": False)
        monkeypatch.setattr(box, "store_place",
                            lambda fence: ("/net/store", conf))
        assert "system reset" in box.move_store(box.PODMAN,
                                                f"{tmp_path}/t")


class TestAContainerGetsItsToolsFromOutsideItsHome:
    """The agent arranges its home, so the host writes nothing of its own
    there: the script and the note are mounted read-only from a directory no
    fence can write."""

    def test_the_script_and_the_note_are_read_only_mounts(self, box, sticky):
        args = box.tool_args(box.DOCKER, "claude")
        tools = box.tools_dir()
        assert f"{tools}/sticky-request:/usr/local/bin/sticky-request:ro" \
            in args
        assert f"{tools}/brief.md:/etc/claude-code/CLAUDE.md:ro" in args
        assert os.access(f"{tools}/sticky-request", os.X_OK)
        note = open(f"{tools}/brief.md").read()
        assert "    sticky-request /path" in note and "~/bin" not in note
        assert not tools.startswith(box.agent_home("claude"))

    def test_codex_reads_its_note_over_the_file_in_its_home(self, box):
        args = box.tool_args(box.PODMAN, "codex")
        assert any(arg.endswith(":/home/agent/.codex/AGENTS.md:ro")
                   for arg in args)

    def test_a_container_line_carries_them_and_its_home_is_left_alone(
            self, box, sticky, tmp_path):
        line = box.refence("claude", box.DOCKER, str(tmp_path), sticky.CLAUDE)
        assert "/usr/local/bin/sticky-request:ro" in line
        box.make_home(line)
        home = box.home_of(line)
        assert os.path.isdir(home)
        assert not os.path.exists(os.path.join(home, "bin")), \
            "nothing of sticky's is written into it"

    def test_a_namespace_gets_them_read_only_too(self, box, sticky,
                                                 tmp_path):
        """Not written into the agent's home by the host: bound over it,
        from inside, by bubblewrap."""
        args = box.tool_args(box.BWRAP, "claude")
        tools = box.tools_dir()
        assert args[:3] == ["--ro-bind", tools, "/sticky"]
        assert args[3:] == ["--ro-bind", f"{tools}/brief-bwrap.md",
                            os.path.join(box.real_home(),
                                         ".claude/CLAUDE.md")]
        assert "/sticky/sticky-request /path" in open(
            f"{tools}/brief-bwrap.md").read()
        line = box.refence("claude", box.BWRAP, str(tmp_path), sticky.CLAUDE)
        box.make_home(line)
        home = box.home_of(line)
        assert os.path.isdir(os.path.join(home, ".claude"))
        assert not os.path.exists(os.path.join(home, "bin")), \
            "and nothing of sticky's is written into it"


class TestTheNetworkIsFencedToo:
    """Opt-in: no network in the container, one socket to a gate on the
    host, and a list the same screen changes."""

    def test_it_is_on_until_told_otherwise(self, box, sticky, tmp_path):
        os.remove(box.net_file())
        assert box.net_on() is True and box.net_setting() == ""
        box.set_net(False)
        assert box.net_on() is False
        line = box.refence("claude", box.DOCKER, str(tmp_path), sticky.CLAUDE)
        assert "--network" not in line and box.net_of(line) == ""

    def test_quitting_stops_the_gates(self, box, sticky, tmp_path):
        box.set_net(True)
        line = box.refence("claude", box.DOCKER, str(tmp_path), sticky.CLAUDE)
        sock = box.net_files(box.net_of(line))[2]
        assert box.ensure_gate(line) == ""
        assert box.stop_gates() == 1
        for _ in range(50):
            if not box.gate_alive(sock):
                break
            time.sleep(0.1)
        assert not box.gate_alive(sock)

    def test_a_fenced_line_has_no_network_and_one_way_out(self, box, sticky,
                                                          tmp_path):
        box.set_net(True)
        line = box.refence("claude", box.DOCKER, str(tmp_path), sticky.CLAUDE)
        key = box.net_key(str(tmp_path), "claude")
        assert box.net_of(line) == key
        assert "--network none" in line
        assert "--entrypoint /usr/local/bin/sticky-enter" in line
        assert f"{box.net_files(key)[2]}:/run/sticky-net.sock" in line
        assert "HTTPS_PROXY=http://127.0.0.1:3128" in line
        assert box.inner_command(line) == "claude", "the agent's own words"
        assert len(box.net_files(key)[2]) < 100, "a socket path is short"

    def test_a_namespace_is_fenced_the_same_way(self, box, sticky, tmp_path):
        """No network of its own, the same socket, the forwarder first -
        and the marker still the last word before the agent's."""
        box.set_net(True)
        line = box.refence("claude --x", box.BWRAP, str(tmp_path),
                           sticky.CLAUDE)
        words = shlex.split(line)
        key = box.net_key(str(tmp_path), "claude")
        assert "--share-net" not in words and "--unshare-all" in words
        at = words.index("--bind", words.index("--chdir"))
        assert words[at + 1:at + 3] == [box.net_files(key)[2],
                                        "/sticky-net.sock"]
        assert words[words.index("--") + 1:] == [
            "/sticky/sticky-enter-bwrap", "/usr/bin/env",
            "STICKY_SANDBOX=bwrap", "claude", "--x"]
        assert box.inner_command(line) == "claude --x"
        assert box.net_of(line) == key
        assert "GIT_CONFIG_SYSTEM /sticky/gitconfig" in line
        assert "HTTPS_PROXY http://127.0.0.1:3128" in line
        script = open(f"{box.tools_dir()}/sticky-enter-bwrap").read()
        assert "/sticky/sticky-netfwd /sticky-net.sock 3128" in script
        box.set_net(False)
        open_line = box.refence("claude", box.BWRAP, str(tmp_path),
                                sticky.CLAUDE)
        assert "--share-net" in open_line and "sticky-enter" not in open_line

    def test_each_agent_starts_with_its_own_service_and_no_other(
            self, box, sticky, tmp_path):
        box.set_net(True)
        hosts = {}
        for agent in (sticky.CLAUDE, sticky.CODEX):
            box.refence(agent.command, box.DOCKER, str(tmp_path), agent)
            allow = box.net_files(box.net_key(str(tmp_path), agent.name))[0]
            hosts[agent.name] = box.netgate.load_allowlist(allow)["hosts"]
        assert "api.anthropic.com" in hosts["claude"]
        assert "api.openai.com" in hosts["codex"]
        assert not set(hosts["claude"]) & set(hosts["codex"])
        assert box.AGENT_HOSTS.get("generic") is None, \
            "and a local model starts with nothing"

    def test_a_request_names_hosts_and_repositories(self, box, tmp_path):
        home, project = tmp_path / "claude", tmp_path / "proj"
        home.mkdir(), project.mkdir()
        box.tool_args(box.DOCKER, "claude")
        done = subprocess.run(
            ["sh", os.path.join(box.tools_dir(), "sticky-request"),
             "--net", "PyPI.org",
             "--repo", "github.com/Owner/Name.git", "--repo-write",
             "https://gitlab.com/g/p", "--net", "not a host",
             "--why", "to", "install"],
            cwd=project, env={**os.environ, "HOME": str(home)},
            capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        [request] = box.requests_for(str(home), str(project))
        assert request["items"] == [] and request["why"] == "to install"
        assert request["net"] == [("host", "pypi.org", False),
                                  ("repo", "github.com/owner/name", False),
                                  ("repo", "gitlab.com/g/p", True)]

    def test_hosts_and_repositories_are_rows_of_the_same_list(self, box,
                                                              sticky):
        cmds = sticky.commands
        key = "k" * 16
        allow, denied, _ = box.net_files(key)
        os.makedirs(os.path.dirname(allow))
        box.netgate.save_allowlist(allow, {"hosts": ["api.anthropic.com"],
                                           "repos": []})
        box.netgate.DeniedLog(denied).record("host", "evil.example")
        items = box.net_items(key, [("host", "pypi.org", False),
                                    ("repo", "github.com/o/n", True),
                                    ("host", "api.anthropic.com", False)])
        assert [(i["group"], i["label"], i["mode"], i["on"]) for i in items] \
            == [("network: allowed now", "api.anthropic.com", "connect", True),
                ("network: asked for", "pypi.org", "connect", True),
                ("network: asked for", "github.com/o/n", "fetch+push", True),
                ("network: tried and refused", "evil.example", "connect",
                 False)]
        done = cmds.apply_items("/p", items, {2, 3}, read_only=True, net=key)
        now = box.netgate.load_allowlist(allow)
        assert now["hosts"] == ["pypi.org"], "unticked is withdrawn"
        assert now["repos"] == [{"host": "github.com", "path": "o/n",
                                 "write": False}], "read-only is fetch"
        assert done["net_withdrawn"] == ["api.anthropic.com"]
        assert not done["granted"] and not done["withdrawn"], \
            "nothing a restart is needed for"
        text = cmds.outcome_text(done, False)
        assert "pypi.org (connect)" in text and "Nothing was restarted" in text

    def test_a_held_push_is_a_row_and_a_tick_lets_it_by(self, box, sticky,
                                                        tmp_path):
        cmds = sticky.commands
        key = "p" * 16
        allow, denied, _ = box.net_files(key)
        os.makedirs(os.path.dirname(allow))
        box.netgate.add_repo(allow, "github.com", "o/n", True)
        box.netgate.DeniedLog(denied).record(
            "ref", "github.com/o/n:refs/heads/main", True,
            reason="not-approved", action="update")
        assert box.net_target("pushref", "github.com/O/N:refs/tags/*") == \
            ("ref", "github.com/o/n:refs/tags/*", True)
        assert box.net_target("pushall", "github.com/o/n") == \
            ("all", "github.com/o/n", True)
        assert box.net_target("pushref", "github.com/o/n") is None
        items = box.net_items(key, [("all", "github.com/o/n", True)])
        assert [(i["group"], i["kind"], i["label"], i["on"])
                for i in items] == [
            ("network: allowed now", "repo", "github.com/o/n", True),
            ("network: asked for", "all", "github.com/o/n", True),
            ("network: tried and refused", "ref",
             "github.com/o/n:refs/heads/main", False)]
        assert "would update it" in items[2]["note"]
        done = cmds.apply_items("/p", items, {1, 3}, net=key)
        [repo] = box.netgate.load_allowlist(allow)["repos"]
        assert repo.get("refs") == ["refs/heads/main"] and not repo.get("all")
        assert done["net"] == ["github.com/o/n:refs/heads/main (push ref)"]
        assert done["refused"] == ["github.com/o/n"], "push-all was unticked"
        again = box.net_items(key)
        assert [(i["kind"], i["held"]) for i in again] == [
            ("repo", True), ("ref", True)], "and it is not listed as refused"
        cmds.apply_items("/p", again, {1}, net=key)
        assert not box.netgate.load_allowlist(allow)["repos"][0].get("refs")

    def test_a_gate_is_started_for_a_line_that_needs_one(self, box, sticky,
                                                         tmp_path):
        box.set_net(True)
        line = box.refence("claude", box.DOCKER, str(tmp_path), sticky.CLAUDE)
        sock = box.net_files(box.net_of(line))[2]
        try:
            assert box.ensure_gate(line) == ""
            assert box.gate_alive(sock)
            assert box.ensure_gate(line) == "", "and once is enough"
            probe = box.socket.socket(box.socket.AF_UNIX)
            probe.connect(sock)
            probe.sendall(b"CONNECT example.invalid:443 HTTP/1.1\r\n\r\n")
            assert b" 403 " in probe.recv(200)
            probe.close()
        finally:
            subprocess.run(["pkill", "-f", sock], check=False)
            for _ in range(30):
                if not box.gate_alive(sock):
                    break
                time.sleep(0.1)
            if os.path.exists(sock):
                os.remove(sock)


class TestAFencedTabWearsALock:

    def test_the_tab_list_shows_it_after_the_number(self, sticky):
        from sticky_chat import config
        text = open(config.__file__, encoding="utf-8").read()
        assert text.count("#I#{?@sticky_fenced,\U0001f512,}:") == 2

    def test_the_window_is_told_when_its_agent_is_fenced(self, sticky, box,
                                                         tmp_path):
        said = []

        class Tm:
            def set_option(self, pane, name, value):
                said.append((name, value))

            def ok(self, *words):
                said.append(words[-2:])

        line = box.refence("claude", box.DOCKER, str(tmp_path), sticky.CLAUDE)
        sticky.commands.mark_fenced(Tm(), "%1", line)
        sticky.commands.mark_fenced(Tm(), "%1", "claude")
        assert said == [("@sticky_home", box.agent_home("claude")),
                        ("@sticky_fenced", "1"), ("@sticky_home", ""),
                        ("@sticky_fenced", "")]


class TestTheGpuUnderWindows:
    """EXPERIMENTAL, and nothing here has seen a card: WSL2 was not in
    reach, so what is held is the decision - which route a machine that
    looks like this takes, and the words that route puts on the line. That
    the words end in a working `nvidia-smi` is what the documentation says
    and nothing here checks."""

    @pytest.fixture(autouse=True)
    def nothing_remembered(self, box, monkeypatch):
        monkeypatch.setattr(box, "_GPU_TOOLKIT", {})
        monkeypatch.delenv(box.WSL_GPU_ENV, raising=False)

    @pytest.fixture
    def wsl(self, box, monkeypatch):
        """A WSL2 with an NVIDIA card and no toolkit for either engine."""
        monkeypatch.setattr(box, "gpu_devices", lambda: [])
        monkeypatch.setattr(box, "on_wsl", lambda: True)
        monkeypatch.setattr(box, "wsl_gpu", lambda: True)
        monkeypatch.setattr(box, "cdi_names_gpu", lambda: False)
        monkeypatch.setattr(box, "docker_takes_gpus", lambda cli: False)
        monkeypatch.setattr(box.os.path, "isfile",
                            lambda path: path.endswith("/nvidia-smi"))

    # ------------------------------------------------------- detection

    def test_wsl_is_an_interop_entry_or_microsofts_kernel(self, box,
                                                          tmp_path):
        release, interop = tmp_path / "osrelease", tmp_path / "WSLInterop"
        none = (str(tmp_path / "absent"),)
        release.write_text("6.8.0-45-generic\n")
        assert not box.on_wsl(str(release), none, "linux")
        release.write_text("5.15.153.1-microsoft-standard-WSL2\n")
        assert box.on_wsl(str(release), none, "linux")
        assert not box.on_wsl(str(release), none, "darwin"), \
            "whatever the files say"
        interop.write_text("enabled\n")
        assert box.on_wsl(str(tmp_path / "absent"), (str(interop),), "linux")
        assert not box.on_wsl(str(tmp_path / "absent"), none, "linux")

    def test_the_card_is_a_device_and_nvidias_libraries(self, box, tmp_path):
        lib = tmp_path / "wsl"
        (lib / "lib").mkdir(parents=True)
        assert not box.wsl_gpu(str(tmp_path / "dxg"), str(lib))
        plain = tmp_path / "dxg"
        plain.write_text("")
        (lib / "lib" / "libnvidia-ml.so.1").write_text("")
        assert not box.wsl_gpu(str(plain), str(lib)), "a file is no device"
        assert box.wsl_gpu(os.devnull, str(lib))
        (lib / "lib" / "libnvidia-ml.so.1").unlink()
        assert not box.wsl_gpu(os.devnull, str(lib)), \
            "/dev/dxg is there for any vendor's card"

    def test_a_cdi_spec_has_to_name_nvidias_cards(self, box, tmp_path):
        etc, run = tmp_path / "etc-cdi", tmp_path / "run-cdi"
        dirs = (str(etc), str(run))
        assert not box.cdi_names_gpu(dirs), "no directories at all"
        etc.mkdir()
        (etc / "other.yaml").write_text("kind: vendor.example/net\n")
        (etc / "notes.txt").write_text("kind: nvidia.com/gpu\n")
        assert not box.cdi_names_gpu(dirs)
        run.mkdir()
        (run / "nvidia.yaml").write_text(
            "cdiVersion: 0.5.0\nkind: nvidia.com/gpu\ndevices:\n"
            "- name: all\n")
        assert box.cdi_names_gpu(dirs)

    def test_docker_is_asked_what_runtimes_it_has(self, box):
        def answering(text, code=0):
            def run(words, **how):
                assert words[:2] == ["docker", "info"]
                assert how["timeout"] <= 5, "somebody is waiting for a tab"
                return subprocess.CompletedProcess(words, code, text, "")
            return run

        plain = 'Ubuntu 24.04.1 LTS\n{"io.containerd.runc.v2":{},"runc":{}}'
        assert not box.docker_takes_gpus("docker", answering(plain))
        assert box.docker_takes_gpus("docker", answering(
            'Ubuntu 24.04.1 LTS\n{"nvidia":{"path":"nvidia-container-'
            'runtime"},"runc":{"path":"runc"}}'))
        assert box.docker_takes_gpus("docker", answering(
            'Docker Desktop\n{"runc":{"path":"runc"}}'))
        assert not box.docker_takes_gpus("docker", answering(
            'Docker Desktop\n', code=1)), "an error is not an answer"

    def test_no_answer_is_a_no_and_never_an_exception(self, box):
        def hangs(words, **how):
            raise subprocess.TimeoutExpired(words, how["timeout"])

        def missing(words, **how):
            raise FileNotFoundError(words[0])

        assert not box.docker_takes_gpus("docker", hangs)
        assert not box.docker_takes_gpus("docker", missing)

    def test_docker_is_asked_once(self, box, wsl, monkeypatch):
        asked = []
        monkeypatch.setattr(box, "docker_takes_gpus",
                            lambda cli: asked.append(cli) or True)
        assert box.gpu_args(box.DOCKER) == box.gpu_args(box.DOCKER)
        assert asked == ["docker"]

    # ---------------------------------------------------------- routes

    def test_a_docker_with_the_toolkit_is_asked_for_all_gpus(self, box, wsl,
                                                             monkeypatch):
        monkeypatch.setattr(box, "docker_takes_gpus", lambda cli: True)
        assert box.gpu_route(box.DOCKER) == "toolkit"
        assert box.gpu_args(box.DOCKER) == ["--gpus", "all"]
        assert box.gpu_route(box.PODMAN) == "manual", \
            "docker's runtime says nothing about podman"

    def test_a_podman_with_a_cdi_spec_is_given_the_cdi_device(self, box, wsl,
                                                              monkeypatch):
        monkeypatch.setattr(box, "cdi_names_gpu", lambda: True)
        assert box.gpu_route(box.PODMAN) == "cdi"
        assert box.gpu_args(box.PODMAN) == ["--device", "nvidia.com/gpu=all"]
        assert box.gpu_route(box.DOCKER) == "manual", \
            "and a spec for podman nothing about docker"

    def test_no_toolkit_is_the_device_and_the_libraries_by_hand(self, box,
                                                                wsl):
        words = ["--device", "/dev/dxg",
                 "-v", "/usr/lib/wsl:/usr/lib/wsl:ro",
                 "-e", "LD_LIBRARY_PATH=/usr/lib/wsl/lib",
                 "-v", "/usr/lib/wsl/lib/nvidia-smi:/usr/bin/nvidia-smi:ro"]
        assert box.gpu_route(box.DOCKER) == "manual"
        assert box.gpu_args(box.DOCKER) == words
        assert box.gpu_args(box.PODMAN) == words

    def test_a_docker_that_does_not_answer_falls_back(self, box,
                                                      monkeypatch):
        """Through the real question this time, with the engine hanging."""
        monkeypatch.setattr(box, "gpu_devices", lambda: [])
        monkeypatch.setattr(box, "on_wsl", lambda: True)
        monkeypatch.setattr(box, "wsl_gpu", lambda: True)

        def hangs(words, **how):
            raise subprocess.TimeoutExpired(words, how["timeout"])

        monkeypatch.setattr(box.subprocess, "run", hangs)
        assert box.gpu_args(box.DOCKER)[:2] == ["--device", "/dev/dxg"]

    def test_a_namespace_needs_only_the_device(self, box, wsl):
        """Its /usr and /etc are the host's, libraries and loader entry."""
        assert box.gpu_args(box.BWRAP) == ["--dev-bind", "/dev/dxg",
                                           "/dev/dxg"]

    def test_a_tabs_line_carries_it_and_still_reads_back(self, box, sticky,
                                                         wsl, monkeypatch):
        line = box.refence("claude --resume abc", box.PODMAN, "/p",
                           sticky.CLAUDE)
        assert "--device /dev/dxg" in line
        assert "LD_LIBRARY_PATH=/usr/lib/wsl/lib" in line
        assert box.fenced_by(line) == "podman"
        assert box.inner_command(line) == "claude --resume abc"
        monkeypatch.setattr(box, "docker_takes_gpus", lambda cli: True)
        line = box.refence("claude --resume abc", box.DOCKER, "/p",
                           sticky.CLAUDE)
        assert "--gpus all" in line
        assert box.inner_command(line) == "claude --resume abc"

    # ------------------------------------------------ and where it is not

    def test_linux_with_device_files_is_what_it_always_was(self, box, wsl,
                                                           monkeypatch):
        """/dev/nvidia* wins, and the toolkit is not so much as asked."""
        lib = "/usr/lib/x86_64-linux-gnu"
        monkeypatch.setattr(box, "gpu_devices", lambda: ["/dev/nvidia0"])
        monkeypatch.setattr(box, "gpu_libraries", lambda: [
            (f"{lib}/libcuda.so.595.71.05", f"{lib}/libcuda.so.1")])
        monkeypatch.setattr(box.shutil, "which", lambda name: None)
        monkeypatch.setattr(box.os.path, "realpath", lambda path: path)

        def never(*args):
            raise AssertionError("asked about a toolkit")

        monkeypatch.setattr(box, "docker_takes_gpus", never)
        monkeypatch.setattr(box, "cdi_names_gpu", never)
        assert box.gpu_args(box.DOCKER) == [
            "--device", "/dev/nvidia0",
            "-v", f"{lib}/libcuda.so.595.71.05:{lib}/libcuda.so.1:ro",
            "-v", f"{lib}/libcuda.so.595.71.05:{lib}/libcuda.so:ro",
            "-e", f"TRITON_LIBCUDA_PATH={lib}"]
        assert box.gpu_args(box.BWRAP) == ["--dev-bind", "/dev/nvidia0",
                                           "/dev/nvidia0"]
        assert box.gpu_route(box.DOCKER) == "devices"
        assert box.gpu_note(box.DOCKER) == (
            "GPU access: 1 NVIDIA device files and the host's driver "
            "libraries are passed in"), "the sentence it always printed"

    def test_a_mac_gets_nothing(self, box, monkeypatch):
        """Really asked, with only the platform faked: no engine is run."""
        monkeypatch.setattr(box.sys, "platform", "darwin")

        def never(*args, **how):
            raise AssertionError("an engine was asked")

        monkeypatch.setattr(box.subprocess, "run", never)
        for fence in (box.DOCKER, box.PODMAN, box.BWRAP, box.OFF):
            assert box.gpu_args(fence) == []
            assert box.gpu_route(fence) == ""
            assert box.gpu_note(fence) == ""

    def test_nothing_detected_is_nothing_passed(self, box, wsl, monkeypatch):
        monkeypatch.setattr(box, "docker_takes_gpus", lambda cli: True)
        assert box.gpu_args(box.OFF) == [], "no fence, no words"
        monkeypatch.setattr(box, "wsl_gpu", lambda: False)
        assert box.gpu_args(box.DOCKER) == [], "WSL with no NVIDIA card"
        monkeypatch.setattr(box, "wsl_gpu", lambda: True)
        monkeypatch.setattr(box, "on_wsl", lambda: False)
        assert box.gpu_args(box.DOCKER) == [], "a Linux with no card"

    def test_it_can_be_turned_off_or_kept_to_the_manual_route(self, box, wsl,
                                                              monkeypatch):
        monkeypatch.setattr(box, "docker_takes_gpus", lambda cli: True)
        monkeypatch.setenv(box.WSL_GPU_ENV, "manual")
        assert box.gpu_route(box.DOCKER) == "manual"
        monkeypatch.setenv(box.WSL_GPU_ENV, "off")
        for fence in (box.DOCKER, box.PODMAN, box.BWRAP):
            assert box.gpu_args(fence) == []
            assert box.gpu_note(fence) == ""

    def test_the_status_line_names_the_route_and_says_experimental(
            self, box, wsl, monkeypatch):
        note = box.gpu_note(box.PODMAN)
        assert "EXPERIMENTAL" in note and "by hand" in note
        assert "/dev/dxg" in note
        monkeypatch.setattr(box, "cdi_names_gpu", lambda: True)
        note = box.gpu_note(box.PODMAN)
        assert "EXPERIMENTAL" in note and "nvidia.com/gpu=all" in note
        monkeypatch.setattr(box, "docker_takes_gpus", lambda cli: True)
        note = box.gpu_note(box.DOCKER)
        assert "EXPERIMENTAL" in note and "--gpus all" in note
        assert "EXPERIMENTAL" in box.gpu_note(box.BWRAP)
        assert box.gpu_note(box.OFF) == ""


class TestTheJobsOfATab:
    """`C-g j`, and the question a restart asks first."""

    def engine(self, tmp_path, monkeypatch):
        """A stand-in engine: two containers, one of them this pane's."""
        script = tmp_path / "bin" / "docker"
        script.parent.mkdir()
        script.write_text(
            "#!/bin/sh\n"
            'case "$1 $2" in\n'
            '  "ps -q") echo aaa; echo bbb;;\n'
            '  "inspect --format") case "$4" in\n'
            '      aaa) echo TERM=x; echo TMUX_PANE=%7; '
            'echo "mount /proj";;\n'
            '      bbb) echo TMUX_PANE=%9; echo "mount /proj";;\n'
            "    esac;;\n"
            '  "top bbb") echo "PID ELAPSED COMMAND"; '
            'echo "1 01:00:00 /sbin/docker-init -- sticky-enter claude"; '
            'echo "7 01:00:00 claude --resume x"; '
            'echo "40 00:59:10 python train.py --epochs 90"; '
            'echo "41 00:00:00 ps -eo pid,etime,args";;\n'
            "esac\n")
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{script.parent}:{os.environ['PATH']}")

    def test_a_container_is_found_by_the_pane_it_was_given(
            self, box, tmp_path, monkeypatch):
        self.engine(tmp_path, monkeypatch)
        assert box.box_of("docker", "%9") == "bbb"
        assert box.box_of("docker", "%7") == "aaa"
        assert box.box_of("docker", "%1") == ""
        # Two with the project and no pane of their own would be a guess.
        assert box.box_of("docker", "%1", "/proj") == ""

    def test_what_runs_in_it_is_listed_without_the_plumbing(
            self, box, tmp_path, monkeypatch):
        self.engine(tmp_path, monkeypatch)
        assert box.box_jobs("docker", "bbb") == [
            ("7", "01:00:00", "claude --resume x"),
            ("40", "00:59:10", "python train.py --epochs 90")]

    def test_the_pane_goes_in_with_the_container(self, sticky, box, tmp_path):
        line = box.refence("claude", box.DOCKER, str(tmp_path), sticky.CLAUDE)
        assert " -e TMUX_PANE " in line

    def test_only_what_would_be_lost_is_asked_about(self, sticky):
        jobs = [{"pid": "7", "age": "", "command": "claude --resume x",
                 "fate": "the agent"},
                {"pid": "8", "age": "", "command": "caffeinate -i -t 300",
                 "fate": "stops"},
                {"pid": "40", "age": "", "command": "python train.py",
                 "fate": "stops"}]
        assert [j["pid"] for j in sticky.commands.at_stake(jobs)] == ["40"]

    def test_the_way_in_says_what_the_box_may_reach(
            self, sticky, box, tmp_path, monkeypatch):
        project = str(tmp_path / "proj")
        os.makedirs(project)
        seen = str(tmp_path / "data")
        os.makedirs(seen)
        box.grant(project, seen)
        monkeypatch.setattr(box, "net_on", lambda: True)
        monkeypatch.setattr(box, "gpu_note", lambda fence: "")
        rows = box.reach(box.DOCKER, project, "claude")
        assert ("folders", project, "read and write") in rows
        assert ("folders", seen, "read only") in rows
        hosts = [what for head, what, how in rows if how == "connect"]
        assert hosts == list(box.AGENT_HOSTS["claude"])
        assert ("network", "everything else", "refused") in rows
        # Asking is not starting: the list is shown, and not written.
        assert not os.path.exists(
            box.net_files(box.net_key(project, "claude"))[0])
        # With the network fence off, that is said and no host is listed.
        monkeypatch.setattr(box, "net_on", lambda: False)
        rows = box.reach(box.DOCKER, project, "claude")
        assert [what for head, what, _ in rows if head == "network"] == [
            "everything"]

    def test_the_list_of_what_is_reached_leaves_nothing_out(
            self, sticky, box, tmp_path, monkeypatch):
        import json
        project = str(tmp_path / "proj")
        os.makedirs(project)
        monkeypatch.setattr(box, "net_on", lambda: True)
        monkeypatch.setattr(box, "gpu_note", lambda fence: "")
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                     "ANTHROPIC_AUTH_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.invalid")

        def under(fence, head):
            return [(what, how) for h, what, how in
                    box.reach(fence, project, "claude") if h == head]

        # A container is given what is named on its command line.
        assert under(box.DOCKER, "passed in") == [
            ("ANTHROPIC_BASE_URL", "from your environment")]
        assert " -e ANTHROPIC_BASE_URL " in box.refence(
            "claude", box.DOCKER, project, sticky.CLAUDE)
        # A namespace inherits all of it, and that is what is said.
        assert under(box.BWRAP, "passed in") == [
            ("the tab's whole environment",
             "every variable in it, keys and tokens too")]
        # A repository is shown with what its entry really permits.
        allow = box.net_files(box.net_key(project, "claude"))[0]
        os.makedirs(os.path.dirname(allow), exist_ok=True)
        with open(allow, "w", encoding="utf-8") as fh:
            json.dump({"hosts": [], "repos": [
                {"host": "github.com", "path": "a/plain", "write": True},
                {"host": "github.com", "path": "a/strong", "write": True,
                 "refs": ["refs/heads/main"], "all": True}]}, fh)
        network = under(box.DOCKER, "network")
        assert ("github.com/a/plain", "git fetch and push") in network
        assert ("github.com/a/strong:refs/heads/main",
                "git push ref (any change to it)") in network
        assert ("github.com/a/strong",
                "git push any (force, delete, tags: everything)") in network
        assert len([1 for what, _ in network if "a/plain" in what]) == 1
        # The same words the review has for those rows.
        notes = {item["kind"]: f"git {item['mode']} {item['note']}"
                 for item in box.net_items(box.net_key(project, "claude"))}
        assert (notes["ref"], notes["all"]) == (
            "git push ref (any change to it)",
            "git push any (force, delete, tags: everything)")
        # What is kept out is said apart from a grant, which may be one
        # of the things named there.
        assert ("the rest of your home, other projects, network drives",
                "") in under(box.DOCKER, "not")
        box.grant(project, str(tmp_path))
        assert ("the rest of your home, other projects, network drives - "
                "apart from what is granted above",
                "") in under(box.DOCKER, "not")

    def test_what_the_box_may_reach_is_printed_under_its_headings(
            self, sticky, box, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(box, "net_on", lambda: True)
        monkeypatch.setattr(box, "gpu_note", lambda fence: "")
        sticky.commands.print_reach(box.PODMAN, str(tmp_path), "claude")
        text = capsys.readouterr().out
        assert "In the podman box this tab can reach" in text
        assert "api.anthropic.com, claude.ai" in text
        assert "and cannot reach" in text
        assert text.index("folders") < text.index("network") \
            < text.index("and cannot reach")
        # A GPU that is passed in is said with what can be reached, not
        # under what cannot.
        monkeypatch.setattr(box, "gpu_note", lambda fence: "GPU access: 5")
        sticky.commands.print_reach(box.PODMAN, str(tmp_path), "claude")
        text = capsys.readouterr().out
        assert text.index("GPU access: 5") < text.index("and cannot reach") \
            < text.index("your git login")

    def test_the_line_commits_end_with_is_yours_to_word(
            self, sticky, box, tmp_path):
        import json
        home = box.agent_home("claude")
        os.makedirs(os.path.join(home, ".claude"))
        path = os.path.join(home, ".claude", "settings.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"theme": "dark", "attribution": {"pr": "x"}}, fh)
        said = box.set_attribution("Supported-by:  Claude (Anthropic)")
        assert said == "Supported-by: Claude (Anthropic)"
        with open(path, encoding="utf-8") as fh:
            held = json.load(fh)
        # The one key, and nothing else of the agent's own file.
        assert held == {"theme": "dark", "attribution": {
            "pr": "x", "commit": "Supported-by: Claude (Anthropic)"}}
        assert box.set_attribution("off") == "no line"
        with open(path, encoding="utf-8") as fh:
            assert json.load(fh)["attribution"]["commit"] == ""
        assert box.set_attribution("default") == "Claude Code's own line"
        with open(path, encoding="utf-8") as fh:
            assert json.load(fh) == {"theme": "dark",
                                     "attribution": {"pr": "x"}}
        # A home made later is told when its tab starts; another agent's
        # home is not Claude Code's to configure.
        box.set_attribution("Supported-by: Claude")
        os.unlink(path)
        box.sign_home(home)
        with open(path, encoding="utf-8") as fh:
            assert json.load(fh) == {
                "attribution": {"commit": "Supported-by: Claude"}}
        other = box.agent_home("codex")
        os.makedirs(other)
        box.sign_home(other)
        assert not os.path.exists(os.path.join(other, ".claude"))

    def test_a_package_is_asked_for_by_name_and_only_by_name(
            self, sticky, box, tmp_path):
        home, project = str(tmp_path / "home"), str(tmp_path / "proj")
        os.makedirs(os.path.join(home, box.REQUESTS))
        os.makedirs(project)
        with open(os.path.join(home, box.REQUESTS, "1-1"), "w",
                  encoding="utf-8") as fh:
            fh.write(f"{project}\nto build it\npkg\tcmake\n"
                     "pkg\tlibssl-dev\npkg\tcurl; rm -rf /\n"
                     "pkg\t--allow-unauthenticated\npkg\tcmake\n")
        (request,) = box.requests_for(home, project)
        assert request["pkgs"] == ["cmake", "libssl-dev"]
        assert "--pkg) shift" in box.REQUEST_SCRIPT
        assert "--pkg cmake" in box.brief("sticky-request")

    def test_what_was_approved_is_what_the_build_is_given(
            self, sticky, box, tmp_path, monkeypatch):
        box.set_packages(["cmake", "bad name", "cmake", "libssl-dev"])
        assert box.packages() == ["cmake", "libssl-dev"]
        rows = box.package_items(["cmake", "ninja-build"])
        assert [(r["group"], r["label"], r["held"]) for r in rows] == [
            ("shared environment image: installed on request", "cmake", True),
            ("shared environment image: installed on request", "libssl-dev",
             True),
            ("shared environment image: asked for", "ninja-build", False),
            ("shared environment image", "build the shared environment image again", False)]
        # Always offered, and ticked only when it is asked for or owed.
        assert rows[-1]["on"] is False and rows[-1]["asked"] is False
        ran = []
        monkeypatch.setattr(box, "host_base", lambda: "")
        monkeypatch.setattr(
            box.subprocess, "run", lambda command, **kw: ran.append(command)
            or argparse.Namespace(returncode=0, stderr=""))
        assert box.build_image(cli="podman") == ""
        assert "PACKAGES=cmake libssl-dev" in ran[0]
        assert "gcc libc6-dev python3-dev" in box.DOCKERFILE
        # A recipe you made your own before there was a list is not built
        # without them and not edited: it is said.
        with open(box.dockerfile_path(), "w", encoding="utf-8") as fh:
            fh.write("FROM debian\n")
        problem = box.build_image(cli="podman")
        assert "cmake libssl-dev" in problem and "ARG PACKAGES" in problem
        assert len(ran) == 1

    def test_the_build_alone_can_be_asked_for(self, sticky, box, tmp_path):
        home, project = str(tmp_path / "home"), str(tmp_path / "proj")
        os.makedirs(os.path.join(home, box.REQUESTS))
        os.makedirs(project)
        with open(os.path.join(home, box.REQUESTS, "1-1"), "w",
                  encoding="utf-8") as fh:
            fh.write(f"{project}\nfor the compiler\nrebuild\timage\n")
        (request,) = box.requests_for(home, project)
        assert request["rebuild"] and not request["pkgs"]
        (row,) = box.package_items([], True)
        assert row["kind"] == "rebuild" and not row["held"]
        done = sticky.commands.apply_items("/proj", [row], {1})
        assert done["rebuild"] and not done["packages"]
        assert "built again" in sticky.commands.outcome_text(done, True)
        done = sticky.commands.apply_items("/proj", [row], set())
        assert not done["rebuild"] and done["refused"]

    def test_a_rootless_build_keeps_its_scratch_beside_the_store(
            self, sticky, box, tmp_path, monkeypatch):
        store = str(tmp_path / "me-containers")
        monkeypatch.setattr(box.sys, "platform", "linux")
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.setattr(box, "store_place", lambda fence: (store, ""))
        monkeypatch.setattr(box, "filesystem_of", lambda path: "ext4")
        assert box.real_build_scratch(box.PODMAN) == store + "-tmp"
        assert os.path.isdir(store + "-tmp")
        seen = {}
        monkeypatch.setattr(box, "build_scratch", box.real_build_scratch)
        monkeypatch.setattr(box, "host_base", lambda: "")
        monkeypatch.setattr(
            box.subprocess, "run", lambda command, **kw: seen.update(kw)
            or argparse.Namespace(returncode=0, stderr=""))
        assert box.build_image(cli="podman") == ""
        assert seen["env"]["TMPDIR"] == store + "-tmp"
        assert not os.path.exists(store + "-tmp")     # cleared afterwards
        # Not for docker, whose daemon has its own; not onto a network
        # drive; and not over a TMPDIR you set yourself.
        assert box.real_build_scratch(box.DOCKER) == ""
        monkeypatch.setattr(box, "filesystem_of", lambda path: "ceph")
        assert box.real_build_scratch(box.PODMAN) == ""
        monkeypatch.setattr(box, "filesystem_of", lambda path: "ext4")
        monkeypatch.setenv("TMPDIR", "/somewhere")
        assert box.real_build_scratch(box.PODMAN) == ""

    def test_other_disks_are_found_and_not_listed(
            self, sticky, box, tmp_path, monkeypatch):
        import pwd
        me = pwd.getpwuid(os.getuid()).pw_name
        big, small, net = (tmp_path / n for n in ("big", "small", "net"))
        for folder in (big / me, small, net):
            folder.mkdir(parents=True)
        table = tmp_path / "mounts"
        table.write_text(f"/dev/a {big} ext4 rw 0 0\n/dev/b {small} xfs rw "
                         f"0 0\nsrv:/x {net} nfs4 rw 0 0\ntmpfs /run tmpfs "
                         f"rw 0 0\n")
        kinds = {str(big): "ext4", str(small): "xfs", str(net): "nfs4"}
        monkeypatch.setattr(box, "STORE_HOMES", ())
        monkeypatch.setattr(box, "filesystem_of", lambda path: next(
            (kind for at, kind in kinds.items() if box.under(path, at)), ""))
        disks = {str(big): 1, str(small): 2, str(net): 3}
        monkeypatch.setattr(box, "disk_of", lambda path: next(
            dev for at, dev in disks.items() if box.under(str(path), at)))
        free = {str(big): 600, str(small): 2, str(net): 900}
        monkeypatch.setattr(box.shutil, "disk_usage", lambda path: next(
            argparse.Namespace(free=gb * 1024 ** 3)
            for at, gb in free.items() if box.under(str(path), at)))
        # Your own directory on the roomy disk; not the full one, and not
        # the network drive however much room it has.
        assert box.store_candidates(str(table)) == [
            (str(big / me / "containers"), 600 * 1024 ** 3)]

    def test_a_replaced_image_is_removed_and_only_that_one(
            self, sticky, box, tmp_path, monkeypatch):
        ran = []

        def run(command, **kw):
            ran.append(command)
            busy = command[-1] == "in-use"
            return argparse.Namespace(
                returncode=1 if busy else 0, stdout="",
                stderr="image is in use by a container" if busy else "")

        monkeypatch.setattr(box.subprocess, "run", run)
        box.real_sweep_images("podman", "old-one")
        box.real_sweep_images("podman", "in-use")
        box.real_sweep_images("docker")
        assert [c for c in ran if c[0] == "docker"] == []
        assert ["podman", "rmi", "old-one"] in ran
        assert not any("prune" in c for c in ran)
        # The one a running tab holds is kept on the list for next time.
        with open(box.stale_file(), encoding="utf-8") as fh:
            assert fh.read() == "podman in-use\n"

    def test_a_full_disk_is_said_before_the_build_and_offers_others(
            self, sticky, box, tmp_path, monkeypatch):
        commands = sticky.commands
        monkeypatch.setattr(commands.sys, "platform", "linux")
        old = str(tmp_path / "old")
        os.makedirs(old)
        monkeypatch.setattr(commands, "store_room",
                            lambda fence: (old, 2 * 1024 ** 3))
        monkeypatch.setattr(commands, "store_candidates", lambda: [
            ("/big/me/containers", 600 * 1024 ** 3)])
        monkeypatch.setattr(commands, "filesystem_of", lambda path: "ext4")
        monkeypatch.setattr(commands, "_same_disk", lambda path, disk: False)
        monkeypatch.setattr(box, "store_candidates", lambda: [
            ("/big/me/containers", 600 * 1024 ** 3)])
        monkeypatch.setattr(box, "_same_disk", lambda path, disk: False)
        said = commands.make_room(box.PODMAN, can_ask=False)
        assert "2.0 GB free" in said
        assert "/big/me/containers (600 GB free)" in said
        # A path of your own is taken when a build could use it.
        monkeypatch.setattr(commands, "filesystem_of", lambda path: "nfs4")
        assert "network filesystem" in commands.store_unfit("/net/x")
        monkeypatch.setattr(commands, "filesystem_of", lambda path: "ext4")
        monkeypatch.setattr(commands.shutil, "disk_usage",
                            lambda path: argparse.Namespace(free=10 ** 9))
        assert "too little" in commands.store_unfit(str(tmp_path / "new"))
        monkeypatch.setattr(commands.shutil, "disk_usage",
                            lambda path: argparse.Namespace(free=10 ** 12))
        assert commands.store_unfit(str(tmp_path / "new" / "deeper")) == ""
        # With room, nothing is said and nothing is asked.
        monkeypatch.setattr(commands, "store_room",
                            lambda fence: (old, 50 * 1024 ** 3))
        assert commands.make_room(box.PODMAN, can_ask=False) == ""
        assert commands.make_room(box.DOCKER, can_ask=False) == ""
        assert commands.make_room(box.PODMAN, first=True) == ""  # no tty

    def test_where_the_images_go_is_asked_before_the_first_build(
            self, sticky, box, tmp_path, monkeypatch, capsys):
        commands = sticky.commands
        old = str(tmp_path / "old")
        os.makedirs(old)
        moved = []
        monkeypatch.setattr(commands.sys, "platform", "linux")
        monkeypatch.setattr(commands.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(commands, "store_room",
                            lambda fence: (old, 50 * 1024 ** 3))
        monkeypatch.setattr(commands, "store_candidates", lambda: [
            ("/big/me/containers", 600 * 1024 ** 3)])
        monkeypatch.setattr(commands, "filesystem_of", lambda path: "ext4")
        monkeypatch.setattr(commands, "_same_disk", lambda path, disk: False)
        monkeypatch.setattr(commands, "move_store", lambda fence, target:
                            moved.append(target) or "")
        asked = []

        def answer(reply):
            monkeypatch.setattr(commands, "ask", lambda question, choices:
                                asked.append(choices) or reply)

        # With room where they are, keeping them there is the first
        # answer, and nothing moves.
        answer("k")
        assert commands.make_room(box.PODMAN, first=True) == ""
        assert asked == ["k/1/p/n"] and not moved
        said = capsys.readouterr().out
        assert "50 GB free" in said and "/big/me/containers" in said
        answer("1")
        assert commands.make_room(box.PODMAN, first=True) == ""
        assert moved == ["/big/me/containers"]
        # Not before a build that is not the first, and not when the
        # machine has nowhere else to offer.
        asked.clear()
        assert commands.make_room(box.PODMAN) == ""
        monkeypatch.setattr(commands, "store_candidates", lambda: [])
        assert commands.make_room(box.PODMAN, first=True) == ""
        assert not asked

    def test_what_a_build_said_is_kept(self, sticky, box):
        code, tail = box.real_run_logged(
            ["sh", "-c", "echo step 1; echo no space left >&2; exit 3"],
            None, True)
        assert code == 3 and tail[-1] == "no space left"
        with open(box.build_log(), encoding="utf-8") as fh:
            text = fh.read()
        assert "step 1\n" in text and "no space left" in text
        assert text.rstrip().endswith("failed (3)")

    def test_approved_is_not_installed_until_an_image_holds_it(
            self, sticky, box, monkeypatch):
        box.set_packages(["cmake", "gdb"])
        rows = box.package_items([], False, installed=["cmake"])
        assert [(r["group"], r["label"]) for r in rows] == [
            ("shared environment image: installed on request", "cmake"),
            ("shared environment image: approved, not in the image yet", "gdb"),
            ("shared environment image: asked for",
             "build the shared environment image again")]
        assert rows[-1]["on"] is True
        # Where the image cannot say, the list is believed and the build
        # is there to tick, not ticked.
        rows = box.package_items()
        assert [r["group"] for r in rows] == [
            "shared environment image: installed on request"] * 2 + [
                "shared environment image"]
        assert rows[-1]["on"] is False
        # A recipe of sticky's own from before the label is asked of the
        # image all the same, which has no label and so holds nothing.
        monkeypatch.setattr(
            box.subprocess, "run", lambda command, **kw:
            argparse.Namespace(returncode=0, stdout="\n", stderr=""))
        old = box.DOCKERFILE.replace("sticky-chat.packages", "other")
        os.makedirs(box.sandbox_dir(), exist_ok=True)
        with open(box.dockerfile_path(), "w", encoding="utf-8") as fh:
            fh.write(old)
        assert box.installed_packages(cli="podman") is None   # yours
        with open(box.dockerfile_path() + ".written", "w",
                  encoding="utf-8") as fh:
            fh.write(box._digest(old) + "\n")
        assert box.installed_packages(cli="podman") == []
        os.remove(box.dockerfile_path())
        os.remove(box.dockerfile_path() + ".written")
        # And a build that fails leaves the list as it was.
        monkeypatch.setattr(box, "host_base", lambda: "")
        monkeypatch.setattr(
            box.subprocess, "run", lambda command, **kw:
            argparse.Namespace(returncode=1, stderr="no space left"))
        assert "build failed" in box.build_image(
            cli="podman", quiet=True, extra=["cmake", "gdb", "ninja-build"])
        assert box.packages() == ["cmake", "gdb"]

    def test_the_build_can_be_ticked_alone_and_goes_with_a_package(
            self, sticky, box, monkeypatch, capsys):
        cmds = sticky.commands
        box.set_packages(["gdb"])
        items = box.package_items(["cmake"])      # gdb, cmake, build
        assert [i["label"] for i in items][-1] == (
            "build the shared environment image again")

        def answer(*typed):
            typed = list(typed)
            monkeypatch.setattr(cmds, "prompt_line", lambda prompt,
                                initial="": ("save", typed.pop(0)))
            return cmds.checklist("t", "", [dict(i) for i in items])

        # Alone: `b` ticks it, and nothing else changes.
        said, checked = answer("2", "b", "y")
        assert said == "y" and checked == {1, 3}
        done = cmds.apply_items("/proj", items, checked)
        assert done["rebuild"] and not done["packages"]
        # Not ticked and never asked for is not a refusal.
        done = cmds.apply_items("/proj", items, {1})
        assert not done["rebuild"] and done["refused"] == ["cmake"]
        # With a package it is ticked along, cannot be unticked, and is
        # let go when the package is.
        said, checked = answer("b", "y")
        assert checked == {1, 2, 3}
        assert "builds the image anyway" in capsys.readouterr().out
        said, checked = answer("2", "y")
        assert checked == {1}

    def test_what_stops_a_move_is_known_before_it_is_asked(
            self, sticky, box, monkeypatch):
        cmds = sticky.commands
        monkeypatch.setattr(cmds, "unavailable", lambda fence: "")
        monkeypatch.setattr(cmds, "image_built", lambda image, cli: False)
        why, unbuilt = cmds.move_blocked(box.PODMAN, "img", "claude",
                                         "/proj", [])
        assert unbuilt and "is not built for podman yet" in why
        # An engine that is not there is not mended by a build.
        monkeypatch.setattr(cmds, "unavailable", lambda fence: "no podman")
        assert cmds.move_blocked(box.PODMAN, "img", "claude", "/proj",
                                 []) == ("no box for this tab: no podman",
                                         False)
        assert cmds.move_blocked(box.OFF, "img", "claude", "/proj",
                                 []) == ("", False)
        # From a key the refusal is said, not returned: tmux would write
        # "returned 1" over the reason.
        monkeypatch.setattr(cmds, "move_tab", lambda args: 1)
        assert cmds.cmd_refence(argparse.Namespace(client="/dev/pts/0")) == 0
        assert cmds.cmd_refence(argparse.Namespace(client=None)) == 1
        # A fault of our own is kept where it can be read afterwards, and
        # what was said on the message line is kept with it.
        shown = []

        class Fake:
            def __init__(self, socket):
                pass

            def ok(self, *words):
                shown.append(words[-1])

        def broken(args):
            raise KeyError("agent")

        monkeypatch.setattr(cmds, "Tmux", Fake)
        monkeypatch.setattr(cmds, "move_tab", broken)
        assert cmds.cmd_refence(argparse.Namespace(
            client="/dev/pts/0", socket="s")) == 0
        assert "the move failed (KeyError" in shown[0]
        with open(cmds.said_log(), encoding="utf-8") as fh:
            text = fh.read()
        assert "Traceback" in text and "the move failed" in text
        with pytest.raises(KeyError):
            cmds.cmd_refence(argparse.Namespace(client=None, socket="s"))

    def test_one_user_id_is_set_up_for_before_a_build(
            self, sticky, box, tmp_path, monkeypatch, capsys):
        cmds = sticky.commands
        conf = tmp_path / "storage.conf"
        root = str(tmp_path / "store")
        monkeypatch.setattr(box.sys, "platform", "linux")
        monkeypatch.setattr(cmds.sys, "platform", "linux")
        monkeypatch.setattr(box, "one_uid", lambda cli: True)
        monkeypatch.setattr(box, "store_place",
                            lambda fence: (root, str(conf)))
        monkeypatch.setattr(cmds, "store_place",
                            lambda fence: (root, str(conf)))
        monkeypatch.setattr(cmds, "store_on_network", lambda fence: "")
        # One id and a storage file that does not say so: to be mended,
        # and a failed build says how.
        assert box.ids_unset(box.PODMAN)
        assert "sandbox --fix" in box.ids_note(box.PODMAN)
        assert not box.ids_unset(box.DOCKER)
        # Nothing to decide, so nothing is asked: before a build the one
        # line is written, the store stays where it is, and it is said.
        monkeypatch.setattr(cmds, "ask", lambda question, choices: 1 / 0)
        assert cmds.offer_store_fix(box.PODMAN) == ""
        text = conf.read_text()
        assert f'graphroot = "{root}"' in text
        assert 'ignore_chown_errors = "true"' in text
        said = capsys.readouterr().out
        assert "one user id" in said and str(conf) in said
        # A store on a network drive moves the images, and that is asked,
        # in words about what it means; n builds nothing.
        conf.unlink()
        monkeypatch.setattr(cmds, "store_on_network", lambda fence: "ceph")
        monkeypatch.setattr(cmds, "store_target", lambda: root)
        monkeypatch.setattr(cmds, "ask", lambda question, choices: "n")
        assert "left as it is" in cmds.offer_store_fix(box.PODMAN)
        said = " ".join(capsys.readouterr().out.split())
        assert "no more rights than you have now" in said
        assert "network drive (ceph)" in said and not conf.exists()
        monkeypatch.setattr(cmds, "store_on_network", lambda fence: "")
        assert cmds.offer_store_fix(box.PODMAN, asked=True) == ""
        capsys.readouterr()
        assert not box.ids_unset(box.PODMAN)
        assert "nothing to fix" in cmds.offer_store_fix(box.PODMAN,
                                                        asked=True)
        # And it is no reason to call the engine unavailable.
        monkeypatch.setattr(box.shutil, "which", lambda name: "/usr/bin/x")
        monkeypatch.setattr(box, "daemon_running", lambda cli: True)
        conf.write_text("")
        assert box.unavailable(box.PODMAN) == ""

    def test_the_warning_is_shown_only_when_a_tick_would_restart(
            self, sticky, monkeypatch, capsys):
        cmds = sticky.commands
        row = {"group": "g", "mode": "m", "note": "", "write": False,
               "held": False, "missing": False}
        items = [{**row, "kind": "ref", "label": "a ref", "on": True},
                 {**row, "kind": "rebuild", "label": "build", "on": False}]

        def screen(*typed):
            typed = list(typed)
            monkeypatch.setattr(cmds, "prompt_line", lambda prompt,
                                initial="": ("save", typed.pop(0)))
            cmds.checklist("t", "", [dict(i) for i in items],
                           "JOBS ARE STOPPED", calm="NOTHING RESTARTS")
            return capsys.readouterr().out

        # Only the network row ticked: no restart, so no warning.
        out = screen("y")
        assert "NOTHING RESTARTS" in out and "JOBS ARE STOPPED" not in out
        # Ticking the build brings the warning, for that screen.
        out = screen("2", "y").split("\033[2J")[-1]
        assert "JOBS ARE STOPPED" in out and "NOTHING RESTARTS" not in out

    def test_allowing_everything_does_not_build_or_change_image(
            self, sticky, monkeypatch):
        cmds = sticky.commands
        row = {"group": "g", "mode": "m", "note": "", "write": False,
               "held": False, "missing": False, "on": False}
        items = [{**row, "kind": "pkg", "label": "cmake", "on": True},
                 {**row, "kind": "rebuild", "label": "build"},
                 {**row, "kind": "own", "label": "branch"},
                 {**row, "kind": "own", "label": "asked", "asked": True}]

        def answer(*typed):
            typed = list(typed)
            monkeypatch.setattr(cmds, "prompt_line", lambda prompt,
                                initial="": ("save", typed.pop(0)))
            return cmds.checklist("t", "", [dict(i) for i in items])

        # The build goes along with the package; the unasked change of
        # image is not ticked by `a`, and one that was asked for is.
        assert answer("a") == ("a", {1, 2, 4})
        # One ticked by hand stays ticked.
        assert answer("3", "a") == ("a", {1, 2, 3, 4})

    def test_the_notes_say_what_the_network_fence_does(self, box,
                                                       monkeypatch):
        monkeypatch.setattr(box, "net_on", lambda: False)
        assert box.fence_notes() == box.FENCE_NOTES
        monkeypatch.setattr(box, "net_on", lambda: True)
        assert "held to the hosts" in box.fence_notes()[0]
        assert box.fence_notes()[1:] == box.FENCE_NOTES[1:]

    def test_rows_under_one_folder_can_be_granted_as_that_folder(
            self, sticky, monkeypatch, capsys):
        cmds = sticky.commands
        monkeypatch.setattr(cmds.os.path, "expanduser", lambda path:
                            path.replace("~", "/home/me"))

        def row(label, write=False, **more):
            return {"group": "g", "mode": "m", "note": "", "write": write,
                    "held": False, "missing": False, "on": False,
                    "label": label, **more}

        items = [row("/data/sets/lra/a", on=True),
                 row("/data/sets/lra/b", write=True),
                 row("/data/sets/cache"),
                 row("/data/sets/old", held=True, on=True),
                 row("github.com", kind="host")]
        # The folder all of them are in, and not the held or network rows.
        assert cmds.shared_folder(items, {1}) == ("/data/sets", [1, 2, 3])
        # One row is nothing to consolidate; a home, or the top of the
        # disk, is not offered; the folder most rows are in is.
        assert cmds.shared_folder(items[:1], {1}) == ("", [])
        assert cmds.shared_folder(
            [row("/home/me/a"), row("/home/me/b")], set()) == ("", [])
        assert cmds.shared_folder(
            [row("/x/a"), row("/y/b")], set()) == ("", [])
        assert cmds.shared_folder(
            [row("/p/q/a"), row("/p/q/b"), row("/z/w/c")], set()) == (
                "/p/q", [1, 2])

        asked = []

        def widen(path, write):
            asked.append((path, write))
            return [row(path, write=write, on=True)]

        def answer(*typed):
            typed = list(typed)
            monkeypatch.setattr(
                cmds, "prompt_line", lambda prompt, initial="", **kw:
                ("save", typed.pop(0) or initial))
            got = [dict(i) for i in items]
            _, checked = cmds.checklist("t", "", got, widen=widen)
            return got, checked

        # Offered on the screen; taken as suggested, it is one new row,
        # ticked, with write because a row under it wanted write, and the
        # rows it covers are unticked.
        got, checked = answer("c", "", "", "y")
        out = capsys.readouterr().out
        assert "one folder instead of 3 rows: /data/sets" in out
        assert asked == [("/data/sets", True)]
        assert got[-1]["label"] == "/data/sets" and checked == {4, 6}
        # Edited to a subfolder, it covers only what is under that.
        asked.clear()
        got, checked = answer("c", "/data/sets/lra", "n", "y")
        assert asked == [("/data/sets/lra", False)]
        assert checked == {4, 6}
        got, checked = answer("1", "c", "/data/sets/lra", "n", "3", "y")
        assert checked == {3, 4, 6}

    def test_a_build_is_not_closed_by_a_click(self, sticky, monkeypatch):
        cmds = sticky.commands
        set_to = []

        class Fake:
            role = "note"

            def fmt(self, pane, what):
                return self.role

            def ok(self, *words):
                set_to.append(words)

        monkeypatch.setenv("TMUX_PANE", "%9")
        cmds.stay_open(Fake())
        assert set_to == [("set-option", "-p", "-t", "%9", "@sticky_role",
                           "working")]
        # Only a prompt is touched: the agent's own pane keeps its role.
        Fake.role = "agent"
        cmds.stay_open(Fake())
        assert len(set_to) == 1

    def test_ticking_a_package_is_noted_for_the_build(self, sticky, box):
        items = box.package_items(["ninja-build", "cmake"])
        done = sticky.commands.apply_items("/proj", items, {1})
        assert done["packages"] == ["ninja-build"]
        assert done["refused"] == ["cmake"]
        box.set_packages(["gdb"])
        items = box.package_items()
        done = sticky.commands.apply_items("/proj", items, set())
        assert done["packages_removed"] == ["gdb"]
        text = sticky.commands.outcome_text(
            {**done, "packages": ["cmake"]}, True)
        assert "Installed in the image: cmake." in text
        assert "Installed in the shared environment image: cmake." in (
            sticky.commands.outcome_text(
                {**done, "packages": ["cmake"],
                 "which": "shared environment image"}, True))
        assert "Removed from the image: gdb." in text

    def test_the_card_comes_with_what_finds_it(
            self, sticky, box, tmp_path, monkeypatch):
        lib = "/usr/lib/x86_64-linux-gnu"
        monkeypatch.setattr(box, "gpu_devices", lambda: ["/dev/nvidia0"])
        monkeypatch.setattr(box, "gpu_libraries", lambda: [
            (f"{lib}/libcuda.so.595.71", f"{lib}/libcuda.so.1")])
        monkeypatch.setattr(box.shutil, "which", lambda name: None)
        words = box.gpu_args(box.PODMAN)
        assert f"{lib}/libcuda.so.595.71:{lib}/libcuda.so.1:ro" in words
        assert f"{lib}/libcuda.so.595.71:{lib}/libcuda.so:ro" in words
        assert f"TRITON_LIBCUDA_PATH={lib}" in words
        # Room for a data loader's workers with the card, more when said,
        # and the engine's own where there is neither.
        assert box.shm_args(box.PODMAN) == ["--shm-size", "8g"]
        box.set_shm("32G")
        assert box.shm_args(box.PODMAN) == ["--shm-size", "32g"]
        assert box.shm_args(box.BWRAP) == []
        box.set_shm("default")
        monkeypatch.setattr(box, "gpu_devices", lambda: [])
        assert box.shm_args(box.PODMAN) == []

    def test_more_shared_memory_is_asked_for_like_anything_else(
            self, sticky, box, tmp_path):
        home, project = str(tmp_path / "home"), str(tmp_path / "proj")
        os.makedirs(os.path.join(home, box.REQUESTS))
        os.makedirs(project)
        with open(os.path.join(home, box.REQUESTS, "1-1"), "w",
                  encoding="utf-8") as fh:
            fh.write(f"{project}\nworkers die\nshm\t1g --privileged\n"
                     "shm\t32g\n")
        (request,) = box.requests_for(home, project)
        assert request["shm"] == "32g"
        items = box.shm_items("32g")
        done = sticky.commands.apply_items("/proj", items, {1})
        assert done["shm"] == "32g"
        assert "up to 32g" in sticky.commands.outcome_text(done, True)
        box.set_shm("32g")
        (held,) = box.shm_items("32g")
        assert held["held"] and held["group"] == "memory: set now"
        done = sticky.commands.apply_items("/proj", [held], set())
        assert done["shm"] == "default"
        assert "--shm 32g" in box.brief("sticky-request")

    def test_the_keys_ask_first(self):
        from sticky_chat import config
        with open(config.__file__, encoding="utf-8") as fh:
            text = fh.read()
        assert text.count("refence --check --sandbox") == 2
        assert "bind j run-shell -b '@BIN@ jobs --ask" in text


class TestAProjectWithAnImageOfItsOwn:
    """The shared environment image, and a project-specific one beside it.

    Every project runs in the shared image until it branches off. What is
    asserted here is that the two are apart from then on: which image a
    project's tabs run in is one answer asked in one place, a project's
    packages build its own image from its own recipe and leave the shared
    list alone, a shared build leaves the project's alone, and switching
    back is there to be chosen only where there is something to switch
    back from. No engine is run: `subprocess.run` is stood in for, and
    what it was asked is what is read.
    """

    def engine(self, box, monkeypatch, built=("sticky-agent:latest",),
               label="", fails=()):
        """An engine that has the images in `built`, whose label says
        `label`, and for which the words in `fails` do not work. What it
        was asked, in order."""
        ran = []
        have = set(built)

        def run(command, **kw):
            ran.append(command)
            code, out = 0, ""
            if command[1] in fails:
                code = 1
            elif command[1:3] == ["image", "ls"]:
                out = "abc\n" if command[-1] in have else ""
            elif command[1:3] == ["image", "inspect"]:
                code, out = (0, label + "\n") if command[-1] in have \
                    else (1, "")
            elif command[1] in ("tag", "build"):
                have.add(command[3] if command[1] == "tag"
                         else command[command.index("-t") + 1])
            return argparse.Namespace(returncode=code, stdout=out,
                                      stderr="no" if code else "")

        monkeypatch.setattr(box.subprocess, "run", run)
        monkeypatch.setattr(box, "host_base", lambda: "")
        return ran

    def quiet(self, sticky, monkeypatch):
        cmds = sticky.commands
        monkeypatch.setattr(cmds, "offer_store_fix", lambda *a, **k: "")
        monkeypatch.setattr(cmds, "make_room", lambda *a, **k: "")
        monkeypatch.setattr(cmds, "stay_open", lambda tm: None)
        return cmds

    def answer(self, **fields):
        return {"packages": [], "packages_removed": [], "rebuild": False,
                "own": "", **fields}

    def test_a_project_is_on_the_shared_image_until_it_branches(
            self, box, tmp_path):
        project = str(tmp_path / "proj")
        assert box.image_for(project) == box.DEFAULT_IMAGE
        assert not box.branched(project)
        tag = box.project_image(project)
        assert box.is_project_image(tag) and tag != box.DEFAULT_IMAGE
        assert tag == box.project_image(project + "/")      # one per path
        assert tag != box.project_image(str(tmp_path / "other"))
        assert not box.is_project_image(box.DEFAULT_IMAGE)
        assert not box.is_project_image("somebody/else:latest")
        box.use_project_image(project)
        assert box.image_for(project) == tag
        assert box.image_for(str(tmp_path / "other")) == box.DEFAULT_IMAGE
        # Its recipe and its list are in a directory of its own.
        assert box.dockerfile_path(tag).startswith(box.projects_dir())
        assert box.packages_file(tag) != box.packages_file()
        box.use_project_image(project, False)
        assert box.image_for(project) == box.DEFAULT_IMAGE

    def test_branching_off_is_a_second_name_where_that_is_enough(
            self, sticky, box, tmp_path, monkeypatch):
        cmds = self.quiet(sticky, monkeypatch)
        project = str(tmp_path / "proj")
        tag = box.project_image(project)
        box.set_packages(["cmake"])
        ran = self.engine(box, monkeypatch, label="cmake")
        assert cmds.settle_image(project, box.PODMAN,
                                 self.answer(own="project")) == ""
        assert ["podman", "tag", box.DEFAULT_IMAGE, tag] in ran
        assert not [c for c in ran if c[1] == "build"]
        # It starts as what the shared one is: its list and its recipe,
        # copied, and the shared ones still there.
        assert box.image_for(project) == tag
        assert box.packages(tag) == ["cmake"] == box.packages()
        with open(box.dockerfile_path(tag), encoding="utf-8") as fh:
            assert fh.read() == box.DOCKERFILE
        assert box.project_images() == [(project, tag, True)]

    def test_branching_off_builds_where_the_shared_image_cannot_be_taken(
            self, sticky, box, tmp_path, monkeypatch):
        cmds = self.quiet(sticky, monkeypatch)
        project = str(tmp_path / "proj")
        tag = box.project_image(project)
        box.set_packages(["cmake"])
        # The list is ahead of the image: approved, and not in it.
        ran = self.engine(box, monkeypatch, label="")
        assert cmds.settle_image(project, box.PODMAN,
                                 self.answer(own="project")) == ""
        assert not [c for c in ran if c[1] == "tag"]
        (build,) = [c for c in ran if c[1] == "build"]
        assert build[build.index("-t") + 1] == tag
        assert build[build.index("-f") + 1] == box.dockerfile_path(tag)
        assert "PACKAGES=cmake" in build
        assert box.image_for(project) == tag
        # No shared image at all is the same answer, for another project.
        other = str(tmp_path / "other")
        ran = self.engine(box, monkeypatch, built=())
        assert cmds.settle_image(other, box.PODMAN,
                                 self.answer(own="project")) == ""
        assert [c[1] for c in ran if c[1] in ("tag", "build")] == ["build"]
        # And a package in the same answer is a build with it, in the
        # project's image alone.
        third = str(tmp_path / "third")
        ran = self.engine(box, monkeypatch, label="cmake")
        assert cmds.settle_image(third, box.PODMAN, self.answer(
            own="project", packages=["gdb"])) == ""
        (build,) = [c for c in ran if c[1] == "build"]
        assert "PACKAGES=cmake gdb" in build
        assert box.packages(box.project_image(third)) == ["cmake", "gdb"]
        assert box.packages() == ["cmake"]

    def test_nothing_is_written_down_when_the_image_was_not_made(
            self, sticky, box, tmp_path, monkeypatch):
        cmds = self.quiet(sticky, monkeypatch)
        project = str(tmp_path / "proj")
        tag = box.project_image(project)
        self.engine(box, monkeypatch, built=(), fails=("build",))
        problem = cmds.settle_image(project, box.PODMAN,
                                    self.answer(own="project"))
        assert "build failed" in problem
        assert f"--build podman --sandbox-image {tag}" in problem
        assert box.image_for(project) == box.DEFAULT_IMAGE
        assert not os.path.exists(box.packages_file(tag))
        assert box.project_images() == []
        # A name that would not go on is a build, not a refusal.
        ran = self.engine(box, monkeypatch, fails=("tag",))
        assert cmds.settle_image(project, box.PODMAN,
                                 self.answer(own="project")) == ""
        assert [c[1] for c in ran if c[1] in ("tag", "build")] == [
            "tag", "build"]

    def test_a_branched_project_builds_only_its_own_image(
            self, sticky, box, tmp_path, monkeypatch):
        cmds = self.quiet(sticky, monkeypatch)
        project = str(tmp_path / "proj")
        tag = box.project_image(project)
        box.set_packages(["cmake"])
        self.engine(box, monkeypatch, label="cmake")
        cmds.settle_image(project, box.PODMAN, self.answer(own="project"))
        # The project's recipe is its own from here on.
        with open(box.dockerfile_path(tag), "a", encoding="utf-8") as fh:
            fh.write("# mine\n")
        ran = self.engine(box, monkeypatch, built=(box.DEFAULT_IMAGE, tag),
                          label="cmake")
        assert cmds.settle_image(project, box.PODMAN, self.answer(
            packages=["gdb"], packages_removed=["cmake"])) == ""
        (build,) = [c for c in ran if c[1] == "build"]
        assert build[build.index("-t") + 1] == tag
        assert build[build.index("-f") + 1] == box.dockerfile_path(tag)
        assert "PACKAGES=gdb" in build
        assert box.packages(tag) == ["gdb"]
        assert box.packages() == ["cmake"], "the shared list is as it was"
        with open(box.dockerfile_path(), encoding="utf-8") as fh:
            assert "# mine" not in fh.read()
        # The rows of the review are the project's, and say so.
        rows = box.package_items([], False, ["gdb"], tag)
        assert [(r["group"], r["label"]) for r in rows] == [
            ("project-specific environment image: installed on request",
             "gdb"),
            ("project-specific environment image",
             "build the project-specific environment image again")]
        # A build that fails leaves the project's list as it was.
        self.engine(box, monkeypatch, built=(tag,), fails=("build",))
        assert cmds.settle_image(project, box.PODMAN,
                                 self.answer(packages=["ninja-build"]))
        assert box.packages(tag) == ["gdb"]

    def test_a_shared_build_leaves_the_project_alone(
            self, sticky, box, tmp_path, monkeypatch):
        cmds = self.quiet(sticky, monkeypatch)
        project, other = str(tmp_path / "proj"), str(tmp_path / "other")
        tag = box.project_image(project)
        self.engine(box, monkeypatch)
        cmds.settle_image(project, box.PODMAN, self.answer(own="project"))
        with open(box.dockerfile_path(tag), "a", encoding="utf-8") as fh:
            fh.write("# mine\n")
        ran = self.engine(box, monkeypatch, built=(box.DEFAULT_IMAGE, tag))
        assert cmds.settle_image(other, box.PODMAN,
                                 self.answer(packages=["cmake"])) == ""
        (build,) = [c for c in ran if c[1] == "build"]
        assert build[build.index("-t") + 1] == box.DEFAULT_IMAGE
        assert build[build.index("-f") + 1] == box.dockerfile_path()
        assert box.packages() == ["cmake"] and box.packages(tag) == []
        with open(box.dockerfile_path(tag), encoding="utf-8") as fh:
            assert fh.read().endswith("# mine\n")
        assert box.image_for(project) == tag
        assert box.image_for(other) == box.DEFAULT_IMAGE

    def test_an_image_a_name_is_still_on_is_not_swept(
            self, sticky, box, tmp_path, monkeypatch):
        """The image a build replaced is deleted by its id - and an id
        with one name left on it is deleted name and all. The name may be
        a project's, put there by branching off."""
        swept = []
        ids = iter(["old", "new", "old", "new"])
        monkeypatch.setattr(box, "image_id", lambda image, cli: next(ids))
        monkeypatch.setattr(box, "sweep_images",
                            lambda cli, also="": swept.append(also))
        named = ['["localhost/sticky-agent-0123456789ab:latest"]', "[]"]
        monkeypatch.setattr(box, "host_base", lambda: "")
        monkeypatch.setattr(
            box.subprocess, "run", lambda command, **kw:
            argparse.Namespace(returncode=0, stderr="", stdout=named.pop(0)
                               if "inspect" in command else ""))
        assert box.build_image(cli="podman") == ""
        assert "old" not in swept
        assert box.build_image(cli="podman") == ""
        assert "old" in swept

    def test_switching_back_is_offered_only_to_a_branched_project(
            self, sticky, box, tmp_path, monkeypatch, capsys):
        cmds = self.quiet(sticky, monkeypatch)
        project = str(tmp_path / "proj")
        tag = box.project_image(project)

        def shown(items):
            monkeypatch.setattr(cmds, "prompt_line", lambda prompt,
                                initial="": ("save", "n"))
            cmds.checklist("t", "", [dict(i) for i in items])
            return capsys.readouterr().out

        (row,) = box.own_items(project)
        assert row["to"] == "project" and not row["on"]
        assert row["label"] == ("give this project a project-specific "
                                "environment image")
        assert "shared environment image" in row["note"]
        said = shown([row])
        assert "  o  tick or untick: a project-specific environment " \
               "image for this project (row 1)" in said
        assert "back to the shared" not in said
        assert "  s  " not in said
        # Asked for by the agent, it is ticked and among what was asked.
        (asked,) = box.own_items(project, True)
        assert asked["on"] and asked["group"].endswith("asked for")
        done = cmds.apply_items(project, [asked], set())
        assert not done["own"] and done["refused"] == [asked["label"]]
        done = cmds.apply_items(project, [row], {1})
        assert done["own"] == "project"
        self.engine(box, monkeypatch)
        assert cmds.settle_image(project, box.PODMAN, done) == ""
        # Branched: the one row is the way back, under its own letter.
        (row,) = box.own_items(project, True)
        assert row["to"] == "shared" and not row["on"]
        assert row["label"] == "back to the shared environment image"
        said = shown([row])
        assert "  s  tick or untick: back to the shared environment " \
               "image (row 1)" in said
        assert "  o  " not in said
        # By its letter or by its number.
        for typed in ("s", "1"):
            answers = [typed, "y"]
            monkeypatch.setattr(cmds, "prompt_line", lambda prompt,
                                initial="", answers=answers:
                                ("save", answers.pop(0)))
            assert cmds.checklist("t", "", [dict(row)]) == ("y", {1})
        capsys.readouterr()
        # Back: the shared image, and the project's own kept as it was.
        box.set_packages(["gdb"], tag)
        items = [*box.package_items(["cmake"], False, ["gdb"], tag), row]
        done = cmds.apply_items(project, items, {2, 4})
        assert done["own"] == "shared"
        assert not done["packages"] and done["refused"] == ["cmake"]
        ran = self.engine(box, monkeypatch, built=(box.DEFAULT_IMAGE, tag))
        assert cmds.settle_image(project, box.PODMAN, done) == ""
        assert not [c for c in ran if c[1] in ("build", "rmi", "tag")]
        assert box.image_for(project) == box.DEFAULT_IMAGE
        assert box.packages(tag) == ["gdb"] and box.packages() == []
        assert box.project_images() == [(project, tag, False)]
        text = cmds.outcome_text(done, True)
        assert "back on the shared environment image" in text
        # Branching again is the one it had, with nothing built or named.
        (row,) = box.own_items(project)
        assert "the one it had before" in row["note"]
        ran = self.engine(box, monkeypatch, built=(box.DEFAULT_IMAGE, tag))
        assert cmds.settle_image(project, box.PODMAN,
                                 self.answer(own="project")) == ""
        assert not [c for c in ran if c[1] in ("build", "tag")]
        assert box.image_for(project) == tag
        assert box.packages(tag) == ["gdb"]

    def test_the_review_names_the_image_the_ticks_would_build(
            self, sticky, box, tmp_path, monkeypatch, capsys):
        cmds = sticky.commands
        project = str(tmp_path / "proj")
        tag = box.project_image(project)
        box.set_packages(["cmake"])

        def rows(image, asked=()):
            return [*box.package_items(asked, False, None, image),
                    *box.own_items(project)]

        def says(items, *ticked):
            return cmds.image_words(project, box.image_for(project), items,
                                    set(ticked))

        # cmake held (1), gdb asked for (2), the build (3), branch (4).
        items = rows(box.DEFAULT_IMAGE, ["gdb"])
        assert says(items, 1) == ""
        said = says(items, 1, 2, 3)
        assert "rebuilds the shared environment image" in said
        assert "every fenced tab" in said
        assert items[2]["label"] == "build the shared environment image again"
        # A build for its own sake and a held package unticked are builds.
        assert "rebuilds the shared" in says(items, 1, 3)
        assert "rebuilds the shared" in says(items)
        # Beside the row that branches off, it is the project's image.
        said = says(items, 1, 2, 3, 4)
        assert "builds a project-specific environment image for this " \
               "project alone" in said
        assert "shared environment image is not rebuilt" in said
        assert "every fenced tab" not in said
        assert items[2]["label"] == ("build the project-specific "
                                     "environment image")
        assert "under a second name" in says(items, 1, 4)
        # One it had before comes back with its own list, which is said.
        box.set_packages(["ninja-build"], tag)
        (row,) = box.own_items(project)
        assert "the package list it had then" in row["note"]
        said = says(items, 1, 4)
        assert "the package list it had then (ninja-build)" in said
        assert "not the shared list shown here" in said
        assert "changes that list" not in said
        assert "changes that list" in says(items, 1, 2, 3, 4)
        # Branched: the way back builds nothing, and the screen says so.
        box.use_project_image(project)
        items = rows(tag, ["gdb"])
        assert "which only this project's tabs run in" in says(items, 1, 2, 3)
        said = says(items, 1, 2, 3, 4)
        assert said.startswith("Switching back to the shared environment "
                               "image builds nothing: the package and "
                               "build rows ticked here are not applied.")
        typed = ["4", "b", "y"]
        monkeypatch.setattr(cmds, "prompt_line", lambda prompt,
                            initial="": ("save", typed.pop(0)))
        answer, checked = cmds.checklist(
            "t", "", items, "JOBS ARE STOPPED", now=lambda rows, ticks:
            cmds.image_words(project, tag, rows, ticks))
        first, second, third = capsys.readouterr().out.split("\033[2J")[1:]
        assert "rebuilds the project-specific" in " ".join(first.split())
        assert "builds nothing" in " ".join(second.split())
        assert "a package change builds the image anyway" not in third
        assert "nothing is built on the way back to the shared " \
               "environment image" in third
        # The build that went along with the package is let go again.
        assert (answer, checked) == ("y", {1, 2, 4})

    def test_the_agent_can_ask_for_one(self, sticky, box, tmp_path):
        home, project = str(tmp_path / "home"), str(tmp_path / "proj")
        os.makedirs(os.path.join(home, box.REQUESTS))
        os.makedirs(project)
        with open(os.path.join(home, box.REQUESTS, "1-1"), "w",
                  encoding="utf-8") as fh:
            fh.write(f"{project}\nnot to rebuild the others\n"
                     "own\timage\n")
        with open(os.path.join(home, box.REQUESTS, "1-2"), "w",
                  encoding="utf-8") as fh:
            fh.write(f"{project}\nto build it\npkg\tcmake\n")
        first, second = box.requests_for(home, project)
        assert first["own"] and not first["pkgs"] and not first["rebuild"]
        assert not second["own"] and second["pkgs"] == ["cmake"]
        assert '--own-image) list="${list}own\timage' in box.REQUEST_SCRIPT
        assert "[--own-image]" in box.REQUEST_SCRIPT
        note = box.brief("sticky-request")
        assert "--own-image" in note
        assert "shared environment image" in note
        assert "project-specific environment image" in note
        text = sticky.commands.outcome_text(
            {**self.answer(own="project"), "granted": [], "withdrawn": [],
             "refused": []}, True)
        assert "now has a project-specific environment image" in text

    def test_every_way_into_a_box_picks_the_projects_image(
            self, sticky, box, tmp_path, monkeypatch):
        cmds = sticky.commands
        project = str(tmp_path / "proj")
        os.makedirs(project)
        tag = box.project_image(project)
        box.use_project_image(project)
        monkeypatch.setattr(cmds, "unavailable", lambda fence: "")
        monkeypatch.setattr(cmds, "unreachable", lambda *a, **k: "")
        monkeypatch.setattr(cmds, "image_built", lambda *a, **k: True)

        def args(**fields):
            return argparse.Namespace(**{
                "sandbox": "podman", "agent_cmd": None, "sandbox_image": "",
                "sandbox_arg": [], **fields})

        def image_of(line):
            return shlex.split(box.split_command(line)[0])[-1]

        # A new tab for the project, and one for another project.
        line = cmds.fence_tab("claude", project, sticky.CLAUDE, args())
        assert image_of(line) == tag
        other = cmds.fence_tab("claude", str(tmp_path / "other"),
                               sticky.CLAUDE, args())
        assert image_of(other) == box.DEFAULT_IMAGE
        # An image named on the command line still wins.
        named = cmds.fence_tab("claude", project, sticky.CLAUDE,
                               args(sandbox_image="mine:1"))
        assert image_of(named) == "mine:1"
        # What is shown before a tab moves in says which image it is.
        rows = box.reach(box.PODMAN, project, "claude")
        assert ("image", "the project-specific environment image",
                f"{tag}, this project's own") in rows
        assert not [row for row in box.reach(
            box.PODMAN, str(tmp_path / "other"), "claude")
            if row[0] == "image"]
        # A tab that is put back follows its project - onto an image
        # that is there, and never off one that was named.
        monkeypatch.setattr(box, "image_built", lambda image, cli: True)
        assert image_of(box.follow_project(other, project)) == tag
        assert box.follow_project(named, project) == named
        assert box.follow_project("claude", project) == "claude"
        box.use_project_image(project, False)
        assert image_of(box.follow_project(line, project)) == (
            box.DEFAULT_IMAGE)
        assert box.inner_command(box.follow_project(line, project)) == (
            box.inner_command(line))
        monkeypatch.setattr(box, "image_built", lambda image, cli: False)
        assert box.follow_project(line, project) == line
        # And what would stop a move names the build of that image.
        monkeypatch.setattr(cmds, "image_built", lambda *a, **k: False)
        why, unbuilt = cmds.move_blocked(box.PODMAN, tag, "claude",
                                         project, [])
        assert unbuilt
        assert f"sandbox --build podman --sandbox-image {tag}" in why

    def test_a_project_image_is_built_when_a_tab_first_needs_it(
            self, sticky, box, tmp_path, monkeypatch, capsys):
        cmds = sticky.commands
        project = str(tmp_path / "proj")
        tag = box.project_image(project)
        ran = self.engine(box, monkeypatch, built=())
        monkeypatch.setattr(cmds, "unavailable", lambda fence: "")
        monkeypatch.setattr(cmds, "unreachable", lambda *a, **k: "")
        args = argparse.Namespace(sandbox="docker", agent_cmd=None,
                                  sandbox_image=tag, sandbox_arg=[])
        # Not from the shared recipe under the project's name.
        with pytest.raises(SystemExit):
            cmds.fence_tab("claude", project, sticky.CLAUDE, args)
        assert f"no such image: {tag}" in capsys.readouterr().err
        assert not [c for c in ran if c[1] == "build"]
        assert box.branch_recipe(project) == ""
        box.set_packages(["gdb"], tag)
        line = cmds.fence_tab("claude", project, sticky.CLAUDE, args)
        assert box.fenced_by(line) == "docker"
        (build,) = [c for c in ran if c[1] == "build"]
        assert build[build.index("-f") + 1] == box.dockerfile_path(tag)
        assert "PACKAGES=gdb" in build


class TestEveryBuildAsksTheSameThingsFirst:
    """One way to a build, whoever is about to build.

    There were four - a tab that is the first to need the image, `sandbox
    --build`, the prompt `C-g B` opens and an answered request - and they
    had drifted: the first of them never asked where the images go, so a
    first build from `sticky-chat start` filled whichever disk the engine
    picked, and each of the others had its own idea of which build is the
    first. What is asserted is the order, what "first" means, and that a no
    on the way is a no to the build at every one of them.
    """

    def args(self, **fields):
        return argparse.Namespace(**{"sandbox": "", "agent_cmd": None,
                                     "sandbox_image": "", "sandbox_arg": [],
                                     **fields})

    def machine(self, sticky, monkeypatch, built=()):
        """A Linux machine with a rootless podman that works, which has
        built the images in `built`. What was built since, in order."""
        cmds = sticky.commands
        builds = []
        monkeypatch.setattr(cmds.sys, "platform", "linux")
        monkeypatch.setattr(cmds, "unavailable", lambda fence: "")
        monkeypatch.setattr(cmds, "unreachable", lambda *a, **k: "")
        monkeypatch.setattr(cmds, "image_built",
                            lambda image, cli: image in built)
        monkeypatch.setattr(cmds, "build_image",
                            lambda image, cli, quiet=False, extra=None:
                            builds.append((image, cli, quiet, extra)) or "")
        monkeypatch.setattr(cmds, "stay_open", lambda tm: None)
        monkeypatch.setattr(cmds, "store_on_network", lambda fence: "")
        monkeypatch.setattr(cmds, "ids_unset", lambda fence: False)
        monkeypatch.setattr(cmds, "store_room", lambda fence: ("", None))
        return builds

    def on_a_network_drive(self, sticky, monkeypatch, tmp_path):
        """A store no build can use, and a question about moving it."""
        cmds = sticky.commands
        monkeypatch.setattr(cmds, "store_on_network", lambda fence: "ceph")
        monkeypatch.setattr(cmds, "store_target",
                            lambda: str(tmp_path / "store"))
        monkeypatch.setattr(cmds, "store_place", lambda fence: (
            str(tmp_path / "home"), str(tmp_path / "storage.conf")))
        monkeypatch.setattr(cmds, "move_store", lambda *a, **k: 1 / 0)

    def with_room_to_choose(self, sticky, monkeypatch, tmp_path):
        """A store with room, and another disk it could go to instead."""
        cmds = sticky.commands
        old = str(tmp_path / "old")
        os.makedirs(old, exist_ok=True)
        monkeypatch.setattr(cmds, "store_room",
                            lambda fence: (old, 50 * 1024 ** 3))
        monkeypatch.setattr(cmds, "store_candidates", lambda: [
            ("/big/me/containers", 600 * 1024 ** 3)])
        monkeypatch.setattr(cmds, "filesystem_of", lambda path: "ext4")
        monkeypatch.setattr(cmds, "_same_disk", lambda path, disk: False)

    def test_the_store_then_the_room_then_the_word_then_the_build(
            self, sticky, box, monkeypatch, capsys):
        cmds = sticky.commands
        builds = self.machine(sticky, monkeypatch)
        order = []
        monkeypatch.setattr(cmds, "stay_open",
                            lambda tm: order.append(("open", tm)))
        monkeypatch.setattr(cmds, "offer_store_fix",
                            lambda fence: order.append("store") or "")
        monkeypatch.setattr(cmds, "make_room",
                            lambda fence, can_ask, first:
                            order.append(("room", can_ask, first)) or "")
        assert cmds.build_when_ready(box.PODMAN, "img", extra=["gdb"],
                                     tm="tm", saying="building") == ""
        assert order == [("open", "tm"), "store", ("room", True, True)]
        assert builds == [("img", "podman", False, ["gdb"])]
        assert capsys.readouterr().out == "building\n"
        # Where nothing can be asked nothing is written either, and the
        # room is still looked at: a full disk is said without a tty too.
        order.clear()
        assert cmds.build_when_ready(box.PODMAN, "img", can_ask=False,
                                     quiet=True) == ""
        assert order == [("open", None), ("room", False, True)]
        assert builds[-1] == ("img", "podman", True, None)
        # What stands in the way before the build is said as that, and
        # nothing is announced or built.
        del builds[:]
        monkeypatch.setattr(cmds, "make_room",
                            lambda fence, can_ask, first: "no room")
        problem = cmds.build_when_ready(box.PODMAN, "img", saying="building")
        assert problem == "no room" and isinstance(problem, cmds.NotBuilt)
        assert not builds and "building" not in capsys.readouterr().out
        # A build that fails is not that.
        monkeypatch.setattr(cmds, "make_room", lambda *a, **k: "")
        monkeypatch.setattr(cmds, "build_image", lambda *a, **k: "it broke")
        problem = cmds.build_when_ready(box.PODMAN, "img")
        assert problem == "it broke"
        assert not isinstance(problem, cmds.NotBuilt)

    def test_the_first_build_is_the_one_with_no_image_of_ours_before_it(
            self, sticky, box, monkeypatch):
        cmds = sticky.commands
        firsts = []
        monkeypatch.setattr(cmds, "make_room",
                            lambda fence, can_ask, first:
                            firsts.append(first) or "")
        for built in ((), (box.DEFAULT_IMAGE,), ("sticky-proj:1",),
                      (box.DEFAULT_IMAGE, "sticky-proj:1")):
            self.machine(sticky, monkeypatch, built=built)
            assert cmds.build_when_ready(box.PODMAN, "sticky-proj:1") == ""
        assert firsts == [True, False, False, False]

    def test_n_to_the_store_question_builds_nothing_anywhere(
            self, sticky, box, tmp_path, monkeypatch, capsys):
        cmds = sticky.commands
        builds = self.machine(sticky, monkeypatch)
        self.on_a_network_drive(sticky, monkeypatch, tmp_path)
        asked = []

        def answer(question, choices):
            asked.append(question)
            return "y" if "Build it now?" in question else "n"

        monkeypatch.setattr(cmds, "ask", answer)
        # The function itself.
        problem = cmds.build_when_ready(box.PODMAN, box.DEFAULT_IMAGE)
        assert "left as it is" in problem
        assert isinstance(problem, cmds.NotBuilt)
        # `sandbox --build`.
        with pytest.raises(SystemExit):
            cmds.cmd_sandbox(argparse.Namespace(
                set=None, build="podman", sandbox_image=None))
        assert "left as it is" in capsys.readouterr().err
        # A tab whose fence is the answer on record opens without it, and
        # says so; one that named the fence does not open.
        box.remember("podman")
        assert cmds.fence_tab("claude", "/p", sticky.CLAUDE,
                              self.args()) == "claude"
        said = capsys.readouterr().err
        assert "left as it is" in said and "not fenced" in said
        with pytest.raises(SystemExit):
            cmds.fence_tab("claude", "/p", sticky.CLAUDE,
                           self.args(sandbox="podman"))
        assert "left as it is" in capsys.readouterr().err
        # An answered request, which says it and writes nothing down.
        monkeypatch.setattr(cmds, "packages", lambda *a: [])
        said = cmds.settle_image("/p", box.PODMAN, {
            "packages": [], "packages_removed": [], "rebuild": True,
            "own": ""})
        assert "left as it is" in said
        # And the prompt `C-g B` opens, after a y to "build it now?".

        class Fake:
            socket = "s"

            def __init__(self, socket):
                pass

            def pane_exists(self, pane):
                return True

        typed = []
        monkeypatch.setattr(cmds, "Tmux", Fake)
        monkeypatch.setattr(cmds, "claude_pane", lambda tm, pane: pane)
        monkeypatch.setattr(cmds, "agent_of", lambda tm, pane: sticky.CLAUDE)
        monkeypatch.setattr(cmds, "resolve_project",
                            lambda tm, pane, project: "/p")
        monkeypatch.setattr(cmds, "launched_as",
                            lambda tm, pane, agent: "claude")
        monkeypatch.setattr(cmds, "tab_jobs", lambda tm, pane: ([], ""))
        monkeypatch.setattr(cmds, "move_blocked",
                            lambda *a: ("not built yet", True))
        monkeypatch.setattr(cmds, "prompt_line", lambda prompt, text, **k:
                            typed.append(prompt) or ("save", "y"))
        capsys.readouterr()
        assert cmds.move_tab(argparse.Namespace(
            socket="s", pane="%1", client="", project=None,
            sandbox="podman", confirm=True)) == 0
        said = " ".join(capsys.readouterr().out.split())
        assert "cannot move in" in said and "left as it is" in said
        assert "build it now?" in typed[0] and "Enter closes" in typed[-1]
        assert not builds
        assert len([q for q in asked if "set podman up" in q]) == 6

    def test_a_first_tab_is_asked_where_the_images_go_at_a_terminal_only(
            self, sticky, box, tmp_path, monkeypatch, capsys):
        """The build `sticky-chat start` comes to was the one that never
        asked, and it is as likely as any to be the first on a machine."""
        cmds = sticky.commands
        builds = self.machine(sticky, monkeypatch)
        self.with_room_to_choose(sticky, monkeypatch, tmp_path)
        asked = []
        monkeypatch.setattr(cmds, "ask", lambda question, choices:
                            asked.append(choices) or choices[0])
        monkeypatch.setattr(cmds.sys.stdin, "isatty", lambda: True)
        box.remember("podman")
        line = cmds.fence_tab("claude", "/p", sticky.CLAUDE, self.args())
        assert asked == ["y/n", "k/1/p/n"]
        assert box.fenced_by(line) == "podman"
        assert [b[:2] for b in builds] == [(box.DEFAULT_IMAGE, "podman")]
        said = capsys.readouterr().out
        assert said.index("where to keep the images") < said.index(
            f"sticky: building {box.DEFAULT_IMAGE} for podman")
        # n there is n to the build, and the tab opens without its fence.
        monkeypatch.setattr(cmds, "ask", lambda question, choices:
                            "y" if choices == "y/n" else "n")
        assert cmds.fence_tab("claude", "/p", sticky.CLAUDE,
                              self.args()) == "claude"
        assert "nothing was built, so this tab is not fenced" in (
            capsys.readouterr().err)
        assert len(builds) == 1
        # With no terminal a script is not left waiting at a question: a
        # fence on record builds nothing, and one that was named builds
        # without a word asked.
        monkeypatch.setattr(cmds.sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(cmds, "ask", lambda question, choices: "")
        assert cmds.fence_tab("claude", "/p", sticky.CLAUDE,
                              self.args()) == "claude"
        assert len(builds) == 1
        monkeypatch.setattr(cmds, "ask",
                            lambda *a: pytest.fail("asked with no tty"))
        line = cmds.fence_tab("claude", "/p", sticky.CLAUDE,
                              self.args(sandbox="podman"))
        assert box.fenced_by(line) == "podman" and len(builds) == 2
        assert "where to keep" not in capsys.readouterr().out
        # A disk too full to build on is still said to it, and stops it.
        monkeypatch.setattr(cmds, "store_room", lambda fence: (
            str(tmp_path / "old"), 2 * 1024 ** 3))
        monkeypatch.setattr(box, "store_candidates", lambda: [
            ("/big/me/containers", 600 * 1024 ** 3)])
        monkeypatch.setattr(box, "_same_disk", lambda path, disk: False)
        with pytest.raises(SystemExit):
            cmds.fence_tab("claude", "/p", sticky.CLAUDE,
                           self.args(sandbox="podman"))
        assert "2.0 GB free" in capsys.readouterr().err
        assert len(builds) == 2
