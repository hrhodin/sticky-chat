"""The command line: what is ours, what belongs to the agent."""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .agents import agent_choices, known_name
from .commands import (
    ask,
    cmd_add,
    cmd_attach,
    cmd_auto,
    cmd_clear,
    cmd_click,
    cmd_commit,
    cmd_fit,
    cmd_fork,
    cmd_grant,
    cmd_jobs,
    cmd_kill,
    cmd_list,
    cmd_log,
    cmd_marks,
    cmd_note,
    cmd_place,
    cmd_quit,
    cmd_refence,
    cmd_reload,
    cmd_rename,
    cmd_reopen,
    cmd_restore,
    cmd_resume,
    cmd_rm,
    cmd_sandbox,
    cmd_start,
    cmd_sweep,
    cmd_trace,
    cmd_uncommit,
    run_summary,
)
from .config import DEFAULT_SIDEBAR_WIDTH, default_virtual_rows
from .sandbox import DEFAULT_IMAGE, fence_choices
from .sidebar import AUTO_STEP, cmd_sidebar
from .store import last_run
from .tmux import Tmux, old_tmux
from .util import die

# --------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sticky-chat", description=__doc__,
                                     allow_abbrev=False)
    parser.add_argument("--socket", dest="top_socket",
                        help="tmux socket name or path")
    parser.add_argument("--version", action="version",
                        version=f"sticky-chat {__version__}")
    sub = parser.add_subparsers(dest="command")

    def common(p):
        p.add_argument("--pane")
        p.add_argument("--project")
        p.add_argument("--socket")
        p.add_argument("--store", help="note directory, for a forked tab")
        return p

    for name, help_text in (("start", "open an agent + sidebar window"),
                            ("new", "add another window for another project")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("dir", nargs="?")
        p.add_argument("--sidebar-width", type=int,
                       default=DEFAULT_SIDEBAR_WIDTH)
        p.add_argument("--virtual-rows", type=int,
                       default=default_virtual_rows(),
                       help="give the agent a window this many rows tall, "
                            "taller than the terminal; off unless you ask")
        p.add_argument("--no-virtual-rows", dest="virtual_rows",
                       action="store_const", const=0,
                       default=default_virtual_rows(),
                       help="give the agent a window the size of the "
                            "terminal")
        p.add_argument("--agent", help="which agent profile to start on: "
                                       f"{agent_choices()}; asked on a "
                                       "terminal when it is not given")
        p.add_argument("--agent-cmd", metavar="CMD",
                       help="the command to run, instead of the profile's")
        p.add_argument("--sandbox", metavar="HOW",
                       help="how much of the disk the agent may reach: "
                            f"{fence_choices()}; the prompt asks, and "
                            "remembers what you said")
        p.add_argument("--sandbox-image", metavar="IMAGE",
                       help=f"the container image to run in "
                            f"(default {DEFAULT_IMAGE})")
        p.add_argument("--sandbox-arg", metavar="ARG", action="append",
                       help="an extra argument for the fence, repeatable: "
                            "another mount, another variable")
        p.add_argument("--allow-read", metavar="PATH", action="append",
                       help="let a fenced agent read this too, repeatable; "
                            "remembered for the project")
        p.add_argument("--allow-write", metavar="PATH", action="append",
                       help="let a fenced agent read and write this too, "
                            "repeatable; remembered for the project")
        p.add_argument("--detach", action="store_true")
        p.add_argument("--local", action="store_true",
                       help="keep notes in <dir>/.sticky instead of ~/.sticky")
        p.add_argument("--socket")
        p.add_argument("--client", help="client to switch to the new window")
        p.add_argument("--store", help="note directory, for a forked tab")
        p.add_argument("--ask", action="store_true",
                       help="ask for the project in a prompt, Tab completes")
        p.add_argument("--ask-here", action="store_true",
                       help="ask on this terminal: what the prompt runs")
        p.add_argument("--no-ask", action="store_true",
                       help="do not ask which agent or fence; take the "
                            "defaults, which is what a script wants")
        p.add_argument("--menus", action="store_true",
                       help="let the agent open multiple-choice question "
                            "menus")
        p.add_argument("--sticky-dir",
                       help="project directory, when the positional one is "
                            "not usable")
        p.add_argument("--from", dest="source_pane",
                       help="pane whose agent arguments the new tab copies")
        p.set_defaults(func=cmd_start)

    p = common(sub.add_parser(
        "fork", help="branch the conversation into a new tab with the notes"))
    p.add_argument("--client")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_fork)

    p = common(sub.add_parser("click", help="handle a sidebar click (internal)"))
    p.add_argument("--y", type=int, default=-1)
    p.add_argument("--x", type=int, default=0)
    p.add_argument("--client")
    p.add_argument("--edit", action="store_true",
                   help="a double click: open the note for editing")
    p.add_argument("--id", help="act on this note rather than a screen row")
    p.set_defaults(func=cmd_click)

    p = sub.add_parser(
        "quit", help="close every window and stop the agents")
    p.add_argument("--yes", action="store_true", help="do not ask first")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--socket")
    p.set_defaults(func=cmd_quit)

    p = sub.add_parser("resume", help="reopen the tabs you had open before")
    p.add_argument("--all", action="store_true",
                   help="go through every remembered tab, not just the last "
                        "set that was open")
    # What resume does anyway, and nothing reads it: taken without a word
    # so that a login item or an alias written when it was a choice still
    # runs.
    p.add_argument("--last", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--yes", "-y", action="store_true",
                   help="do not ask: for a login item")
    p.add_argument("--detach", action="store_true")
    p.add_argument("--client")
    p.add_argument("--socket")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser(
        "reopen", help="pick one remembered tab and open it again")
    p.add_argument("--ask", action="store_true",
                   help="pick in a floating pane: what the key binding does")
    p.add_argument("--detach", action="store_true")
    p.add_argument("--client")
    p.add_argument("--socket")
    p.add_argument("--from", dest="source_pane",
                   help="pane the picker opens beside")
    p.set_defaults(func=cmd_reopen)

    p = sub.add_parser(
        "marks", help="light up the annotated lines while scrolled back")
    p.add_argument("--pane")
    p.add_argument("--project")
    p.add_argument("--store")
    p.add_argument("--socket")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_marks)

    p = sub.add_parser(
        "trace", help="put one line in the log (internal)")
    p.add_argument("label")
    p.add_argument("--socket")
    p.set_defaults(func=cmd_trace)

    p = sub.add_parser(
        "log", help="record what the sidebars decide, and why")
    p.add_argument("path", nargs="?", help="file to append to")
    p.add_argument("--off", action="store_true", help="stop recording")
    p.add_argument("--socket")
    p.set_defaults(func=cmd_log)

    p = sub.add_parser(
        "reload", help="re-apply the config and restart the sidebars")
    p.add_argument("--socket")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_reload)

    p = common(sub.add_parser("restore", help="reopen a closed sidebar"))
    p.add_argument("--sidebar-width", type=int, default=DEFAULT_SIDEBAR_WIDTH)
    p.add_argument("--quiet", action="store_true",
                   help="say nothing: key bindings show stdout in the pane")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser(
        "sweep", help="close sidebars whose agent has ended (internal)")
    p.add_argument("--socket")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_sweep)

    p = sub.add_parser("fit", help="restore the sidebar width (internal)")
    p.add_argument("--socket")
    p.add_argument("--wake", help="only wake the sidebars of this window")
    p.set_defaults(func=cmd_fit)

    p = sub.add_parser("attach", help="re-attach to the sticky session")
    p.add_argument("--socket")
    p.set_defaults(func=cmd_attach)

    p = common(sub.add_parser("add", help="record a selection (stdin) as a note"))
    p.add_argument("--client")
    p.add_argument("--text")
    p.add_argument("--note")
    p.add_argument("--sy", type=int, default=0)
    p.add_argument("--sx", type=int, default=0)
    p.add_argument("--ey", type=int, default=0)
    p.add_argument("--ex", type=int, default=0)
    p.add_argument("--hsize", type=int,
                   help="pane history size when the selection was made")
    p.add_argument("--auto", action="store_true",
                   help="skip the note when the selection is your own input")
    p.add_argument("--scroll", type=int,
                   help="how far the pane was scrolled back at the time")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("note", help="prompt for a note's text")
    p.add_argument("id")
    p.add_argument("--edit", action="store_true",
                   help="start from the note's current text")
    p.add_argument("--store", help="note directory, for a forked tab")
    p.add_argument("--project")
    p.add_argument("--socket")
    p.add_argument("--pane", help="the agent pane the note belongs to")
    p.set_defaults(func=cmd_note)

    p = common(sub.add_parser("list", help="show notes"))
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_list)

    p = common(sub.add_parser("commit", help="render pending notes and paste"))
    p.add_argument("--no-paste", action="store_true")
    p.add_argument("--send", action="store_true",
                   help="press Enter too, instead of leaving it to you")
    p.add_argument("--quiet", action="store_true",
                   help="say nothing: key bindings show stdout in the pane")
    p.add_argument("--at", metavar="WHEN",
                   help="send later instead of now: `4h`, `90m`, `8pm`, "
                        "`00:32` or `2026-09-16 00:32`. `cancel` calls it "
                        "off")
    p.add_argument("--ask-at", action="store_true",
                   help="ask when in a floating pane, filled in with the "
                        "reset time the agent printed: what `t` in the "
                        "sidebar does")
    p.add_argument("--ask-at-here", action="store_true",
                   help="ask on this terminal: what that prompt runs")
    p.add_argument("--to-tab", type=int, metavar="N",
                   help="paste into tab N's agent instead of this tab's - "
                        "the numbers tmux shows in the status line")
    p.set_defaults(func=cmd_commit)

    p = common(sub.add_parser(
        "uncommit",
        help="mark sent notes pending again; nothing is taken back from "
             "the agent"))
    p.add_argument("id", nargs="*", help="note ids (default: the last send)")
    p.add_argument("--all", action="store_true")
    p.add_argument("--quiet", action="store_true",
                   help="say nothing: key bindings show stdout in the pane")
    p.set_defaults(func=cmd_uncommit)

    p = common(sub.add_parser("place", help="placement pass as JSON"))
    p.set_defaults(func=cmd_place)

    p = common(sub.add_parser("sidebar", help="the sidebar pane program"))
    p.set_defaults(func=cmd_sidebar)

    p = common(sub.add_parser("rm", help="delete a note"))
    p.add_argument("id")
    p.set_defaults(func=cmd_rm)

    p = common(sub.add_parser(
        "kill", help="stop what the tab is running, not the tab"))
    p.add_argument("--list", action="store_true",
                   help="say what would be stopped, and stop nothing")
    p.add_argument("--yes", action="store_true", help="do not ask first")
    p.add_argument("--client")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_kill)

    p = common(sub.add_parser(
        "jobs", help="list what the tab is running, and what a restart "
                     "would stop"))
    p.add_argument("--ask", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--wait", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--client")
    p.set_defaults(func=cmd_jobs)

    p = common(sub.add_parser(
        "auto", help="say `continue` when the agent stops on its own"))
    p.add_argument("--add", type=int, nargs="?", const=AUTO_STEP,
                   metavar="N", help=f"this many more times (default "
                                     f"{AUTO_STEP}), on top of what is armed")
    p.add_argument("--forever", action="store_true",
                   help="until you say otherwise; again to stop")
    p.add_argument("--off", action="store_true", help="stop carrying on")
    p.add_argument("--client")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_auto)

    p = sub.add_parser("rename", help="name a tab, kept for when it reopens")
    p.add_argument("--window", required=True, help="the tab, as @id")
    p.add_argument("--ask", action="store_true",
                   help="put up a prompt for the name")
    p.add_argument("--settled", action="store_true",
                   help="only if the tab has been active for a moment")
    p.add_argument("--client")
    p.add_argument("--socket")
    p.set_defaults(func=cmd_rename)

    p = common(sub.add_parser(
        "refence", help="move a running tab into a box, or out of one"))
    p.add_argument("--sandbox", metavar="HOW", required=True,
                   help=f"which fence to move it behind: {fence_choices()}; "
                        "or `default`, the one new tabs open in")
    p.add_argument("--sandbox-image", metavar="IMAGE",
                   help=f"the container image to run in "
                        f"(default {DEFAULT_IMAGE})")
    p.add_argument("--sandbox-arg", metavar="ARG", action="append",
                   help="an extra argument for the fence, repeatable")
    p.add_argument("--anyway", action="store_true",
                   help="move it even if the conversation cannot be carried "
                        "over, which starts a fresh one")
    p.add_argument("--say", help=argparse.SUPPRESS)
    p.add_argument("--did", help=argparse.SUPPRESS)
    p.add_argument("--check", action="store_true",
                   help="ask first if the tab is running jobs the restart "
                        "would stop")
    p.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--again", action="store_true",
                   help="restart it behind the fence it is already in, to "
                        "pick up what the project has been granted since")
    p.add_argument("--client")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_refence)

    p = common(sub.add_parser(
        "grant", help="let a project's fenced agent reach another folder"))
    p.add_argument("path", nargs="?",
                   help="the folder or file; none lists what is granted")
    p.add_argument("--write", action="store_true",
                   help="writable; read-only unless you say so")
    p.add_argument("--revoke", action="store_true",
                   help="take it back off the list")
    p.add_argument("--ask", action="store_true",
                   help="answer what the agent has asked for, or ask for a "
                        "path; what C-g G runs")
    p.add_argument("--links", action="store_true",
                   help="also grant the places that links inside the path "
                        "lead to")
    p.add_argument("--approve", metavar="y|a|r|n",
                   help="answer what the agent asked for without the "
                        "prompt: yes, all (links too), read-only, no")
    p.add_argument("--review", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--client")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_grant)

    p = sub.add_parser(
        "sandbox", help="what fences an agent tab, and build what it needs")
    # The engine is optional because on a machine with one of them it is not
    # a question, and it exists because docker and podman keep separate image
    # stores: the same tag built for one is not there for the other, so
    # `--build` has to be able to say which store it is filling.
    p.add_argument("--build", metavar="HOW", nargs="?", const="",
                   help="build the container image tabs run in, for the "
                        "engine named or the one new tabs open in")
    p.add_argument("--net", metavar="on|off",
                   help="whether new container tabs reach the network only "
                        "through an allowlist you approve (default on)")
    p.add_argument("--shm", metavar="SIZE",
                   help="how large /dev/shm is in container tabs (512m, "
                        "32g); `default` is 8g with a GPU and the engine's "
                        "own 64 MB without")
    p.add_argument("--attribution", metavar="TEXT",
                   help="the line fenced Claude tabs end commit messages "
                        "with, in place of Co-Authored-By (which lists "
                        "Claude as a co-author): your wording, `off` for "
                        "none, `default` for Claude Code's own")
    p.add_argument("--fix", metavar="DIR", nargs="?", const=True,
                   help="move a rootless engine's image store off a "
                        "network filesystem, where builds fail; with a "
                        "directory, move it there - for a store on a disk "
                        "that is full")
    p.add_argument("--set", metavar="HOW",
                   help=f"what new tabs default to: {fence_choices()}")
    p.add_argument("--sandbox-image", metavar="IMAGE",
                   help=f"act on this image instead of {DEFAULT_IMAGE}")
    p.set_defaults(func=cmd_sandbox)

    p = common(sub.add_parser("clear", help="delete notes"))
    p.add_argument("--committed", action="store_true")
    p.set_defaults(func=cmd_clear)
    # Everything sticky owns; anything else on the command line is the agent's.
    parser.sticky_commands = frozenset(sub.choices)
    return parser


# Our own flags, and how many values each takes, so they can be lifted out of
# a command line that is otherwise passed straight to the agent.
OUR_FLAGS = {"--sidebar-width": 1, "--agent-cmd": 1,
             "--agent": 1, "--socket": 1, "--sandbox": 1,
             "--sandbox-image": 1, "--sandbox-arg": 1,
             "--allow-read": 1, "--allow-write": 1,
             "--sticky-dir": 1, "--local": 0, "--detach": 0, "--menus": 0,
             "--virtual-rows": 1, "--no-virtual-rows": 0, "--no-ask": 0}


# Options that may appear before a subcommand.
GLOBAL_FLAGS = {"--socket": 1}


def split_our_flags(argv: list[str]) -> tuple[list[str], list[str]]:
    """Separate sticky's own flags from everything meant for the agent."""
    ours: list[str] = []
    theirs: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        name = token.split("=", 1)[0]
        arity = OUR_FLAGS.get(name)
        if arity is None:
            theirs.append(token)
            index += 1
            continue
        if "=" in token or arity == 0:
            ours.append(token)
            index += 1
            continue
        ours.extend(argv[index:index + 1 + arity])
        index += 1 + arity
    return ours, theirs


# What a person runs to begin, as against what a key binding runs from
# inside: those are the starts worth stopping to warn at.
STARTS = (cmd_start, cmd_attach, cmd_resume)


def tmux_too_old(socket: str | None) -> bool:
    """Warn about a tmux too old for sticky, every time. True to stop.

    Every time, because nothing gets better until a newer tmux is
    installed, and what an old one does otherwise is fail later and say
    less: `C-g c` and a drag over the agent both come to `returned 1`. Only
    at a terminal, where it is a person starting up - a key binding's
    run-shell has none, and is told at the prompt that did not open. The
    warning is held until Enter, because attaching repaints the screen
    over anything printed before it.
    """
    if not sys.stderr.isatty():
        return False
    problem = old_tmux(socket)
    if not problem:
        return False
    print(f"sticky: {problem}", file=sys.stderr)
    return ask("sticky: go on anyway?", "y/n") in ("n", "q")


def guarded(func, args) -> int:
    """Run a subcommand, and say what went wrong rather than traceback.

    Every way into a subcommand goes through here, because the two that did
    not - the shortcuts a bare `sticky-chat` takes when a server is already
    up or when the last tabs are worth offering - reached `cmd_resume` and
    `cmd_attach` outside the handler, so a tmux that refused to start came
    back as a RuntimeError traceback through four frames of ours. The thing
    that was wrong was in its last line either way; what the traceback added
    was noise.
    """
    try:
        return func(args)
    except RuntimeError as exc:
        die(str(exc))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    passthrough: list[str] = []
    if "--" in argv[1:]:
        cut = argv.index("--", 1)
        passthrough = argv[cut + 1:]
        argv = argv[:cut]
    rest = argv[1:]
    parser = build_parser()

    # A subcommand may follow global options, as in "--socket foo list".
    cursor = 0
    while cursor < len(rest):
        name = rest[cursor].split("=", 1)[0]
        if name not in GLOBAL_FLAGS:
            break
        cursor += 1 if "=" in rest[cursor] else 1 + GLOBAL_FLAGS[name]

    # Ours, not the agent's: without this, "sticky-chat --help" would be
    # read as "start the agent and pass it --help", and open a window to
    # say so.
    if any(token in ("-h", "--help") for token in rest[:cursor + 1]):
        parser.print_help()
        return 0
    if "--version" in rest[:cursor + 1]:
        print(f"sticky-chat {__version__}")
        return 0

    # `sticky codex .` - the agent first, which is how the line reads out
    # loud. The path is looked at before the name: a directory really called
    # `codex` is something the user can see in front of them, and an agent
    # name is a word we happen to know, so the directory wins and the line
    # goes on meaning what a bare `sticky-chat codex` has always meant.
    if (cursor < len(rest) and known_name(rest[cursor])
            and not os.path.exists(rest[cursor])):
        rest = [*rest[:cursor], "start", "--agent", *rest[cursor:]]

    if cursor < len(rest) and rest[cursor] in parser.sticky_commands:
        if rest[cursor] in ("start", "new"):
            args, unknown = parser.parse_known_args(rest)
            args.claude_args = unknown + passthrough
        else:
            args = parser.parse_args(rest)
            args.claude_args = passthrough
    elif cursor >= len(rest) and not passthrough:
        # Nothing but global options: join what is already running, or start
        # here if nothing is.
        args = parser.parse_args(["start", *rest])
        args.claude_args = []
        socket = args.socket or args.top_socket
        if tmux_too_old(socket):
            return 1
        if Tmux(socket).server_running():
            return guarded(cmd_attach, argparse.Namespace(socket=socket))
        # Named, not counted: what makes this worth a yes is seeing that
        # it is this morning's desk rather than every tab since August.
        run = last_run()
        if run and sys.stdin.isatty():
            answer = ask(f"sticky: nothing running. {run_summary(run)}. "
                         f"Reopen them?", "y/n")
            if answer == "y":
                return guarded(cmd_resume, argparse.Namespace(
                    socket=socket, all=False, yes=True,
                    detach=False, client=None))
    else:
        # No subcommand: this is an agent in the current directory, and
        # every argument that is not ours belongs to it.
        ours, theirs = split_our_flags(rest)
        args = parser.parse_args(["start", *ours])
        args.claude_args = theirs + passthrough

    if getattr(args, "socket", None) is None:
        args.socket = args.top_socket
    if getattr(args, "sticky_dir", None):
        args.dir = args.sticky_dir
    if (args.func in STARTS and not getattr(args, "ask", False)
            and not getattr(args, "ask_here", False)
            and tmux_too_old(args.socket)):
        return 1
    return guarded(args.func, args)
